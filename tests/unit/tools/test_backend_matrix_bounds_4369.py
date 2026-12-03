"""MoonLadderStudios/MoonMind#4369: bounded backend-matrix execution.

Small real-subprocess reproductions prove the installed pytest-timeout hook
interrupts a stuck body, async wait, and setup, that teardown still runs after
a failure, that the tee/PIPESTATUS hook preserves the original exit code, that
faulthandler stack dumps precede the terminating per-test timeout, that the
reliability shell deadline interrupts pytest so teardown and JUnit survive and
escalates to a hard kill, and that the evidence summary reports cooperative
deadline stops, hard kills and unrecorded exits distinctly.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import yaml

from tools.ci.write_backend_matrix_summary import build_evidence

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "pytest-unit-tests.yml"
DOCS = REPO_ROOT / "docs" / "Development" / "BackendTestSelection.md"


def _run_pytest(
    probe: Path, *args: str, timeout: int = 60
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            *args,
            str(probe),
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(REPO_ROOT),
    )


def _write(tmp_path: Path, name: str, body: str) -> Path:
    probe = tmp_path / name
    probe.write_text(body, encoding="utf-8")
    return probe


def test_stuck_body_interrupted_by_installed_timeout(tmp_path: Path) -> None:
    probe = _write(
        tmp_path,
        "test_4369_stuck_body.py",
        "import time\n\ndef test_stuck_body():\n    time.sleep(30)\n",
    )
    start = time.monotonic()
    proc = _run_pytest(probe, "--timeout=2", timeout=60)
    elapsed = time.monotonic() - start
    assert proc.returncode != 0
    assert elapsed < 25
    assert (
        "Timeout" in proc.stdout + proc.stderr
        or "timeout" in (proc.stdout + proc.stderr).lower()
    )


def test_stuck_async_wait_interrupted_by_installed_timeout(tmp_path: Path) -> None:
    probe = _write(
        tmp_path,
        "test_4369_stuck_async.py",
        "import asyncio\nimport pytest\n\n"
        "@pytest.mark.asyncio\nasync def test_stuck_async_wait():\n"
        "    await asyncio.sleep(30)\n",
    )
    start = time.monotonic()
    proc = _run_pytest(probe, "--timeout=2", timeout=60)
    elapsed = time.monotonic() - start
    assert proc.returncode != 0
    assert elapsed < 25


def test_stuck_setup_interrupted_by_installed_timeout(tmp_path: Path) -> None:
    probe = _write(
        tmp_path,
        "test_4369_stuck_setup.py",
        "import time\nimport pytest\n\n"
        "@pytest.fixture\ndef hanging_setup():\n    time.sleep(30)\n\n"
        "def test_uses_setup(hanging_setup):\n    pass\n",
    )
    start = time.monotonic()
    proc = _run_pytest(probe, "--timeout=2", timeout=60)
    elapsed = time.monotonic() - start
    assert proc.returncode != 0
    assert elapsed < 25


def test_teardown_runs_after_failure_and_failure_preserved(tmp_path: Path) -> None:
    probe_dir = tmp_path / "probe"
    probe_dir.mkdir()
    probe = _write(
        tmp_path,
        "test_4369_teardown.py",
        "import os\nfrom pathlib import Path\nimport pytest\n\n"
        "@pytest.fixture\ndef teardown_marker():\n"
        "    yield\n"
        '    (Path(os.environ["PROBE_DIR_4369"]) / "teardown_ran.txt").write_text("tore down\\n")\n'
        "def test_fails_but_tears_down(teardown_marker):\n"
        "    assert False, 'original failure'\n",
    )
    env = dict(os.environ, PROBE_DIR_4369=str(probe_dir))
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(probe)],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(REPO_ROOT),
        env=env,
    )
    assert proc.returncode != 0
    assert (probe_dir / "teardown_ran.txt").exists()
    assert "original failure" in proc.stdout + proc.stderr


def test_exit_code_preserved_through_tee_hook(tmp_path: Path) -> None:
    probe = _write(
        tmp_path,
        "test_4369_exit_code.py",
        "def test_always_fails():\n    assert False, 'boom'\n",
    )
    log = tmp_path / "probe.log"
    proc = subprocess.run(
        [
            "bash",
            "-c",
            "set -euo pipefail\nset +e\n"
            f"{sys.executable} -m pytest -q -p no:cacheprovider --timeout=2 "
            f"{probe} 2>&1 | tee {log}\n"
            "status=${PIPESTATUS[0]}\n"
            "exit $status",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(REPO_ROOT),
    )
    assert proc.returncode != 0
    assert "boom" in log.read_text() or "failed" in log.read_text().lower()


def test_maxfail_stops_owning_invocation_promptly(tmp_path: Path) -> None:
    probe = _write(
        tmp_path,
        "test_4369_maxfail.py",
        "import time\n\ndef test_a_fails_fast():\n    assert False, 'first'\n\n"
        "def test_b_would_be_slow():\n    time.sleep(20)\n    assert False, 'second'\n",
    )
    start = time.monotonic()
    proc = _run_pytest(probe, "--timeout=25", "--maxfail=1", timeout=60)
    elapsed = time.monotonic() - start
    assert proc.returncode != 0
    assert elapsed < 20
    assert "stopping after 1 failure" in (proc.stdout + proc.stderr).lower()


FAST_RUN_STEPS = (
    "Run selected unit suite",
    "Run API/component suite",
    "Run Temporal boundary suite",
)


def _workflow_steps() -> dict:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return {step["name"]: step for step in workflow["jobs"]["backend-matrix"]["steps"]}


def test_backend_test_steps_cannot_swallow_failures() -> None:
    # AGENTS.md: required checks are never weakened to hide defects. A rerun
    # plugin or continue-on-error turns a failing test step green.
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "--reruns" not in text
    steps = _workflow_steps()
    for name in (*FAST_RUN_STEPS, "Run hermetic reliability shard"):
        assert steps[name].get("continue-on-error") is None, name


def _probe_stuck_test(tmp_path: Path, name: str) -> Path:
    return _write(
        tmp_path,
        name,
        "import time\n\ndef stuck_in_helper():\n    time.sleep(30)\n\n"
        "def test_stuck():\n    stuck_in_helper()\n",
    )


def test_stack_dump_precedes_timeout_in_serial_invocation(tmp_path: Path) -> None:
    probe = _probe_stuck_test(tmp_path, "test_4369_dump_serial.py")
    start = time.monotonic()
    proc = _run_pytest(probe, "-o", "faulthandler_timeout=1", "--timeout=4", timeout=60)
    elapsed = time.monotonic() - start
    output = proc.stdout + proc.stderr
    assert proc.returncode != 0
    assert elapsed < 25
    # faulthandler's stderr dump names the stuck frame; pytest-timeout then
    # terminates the test at its own later deadline.
    assert "Timeout (0:00:01)!" in proc.stderr
    dump = proc.stderr[proc.stderr.index("Timeout (0:00:01)!") :]
    assert "stuck_in_helper" in dump
    assert "Failed: Timeout" in output


def test_stack_dump_precedes_timeout_under_xdist(tmp_path: Path) -> None:
    probe = _probe_stuck_test(tmp_path, "test_4369_dump_xdist.py")
    start = time.monotonic()
    proc = _run_pytest(
        probe, "-n", "2", "-o", "faulthandler_timeout=1", "--timeout=4", timeout=90
    )
    elapsed = time.monotonic() - start
    output = proc.stdout + proc.stderr
    assert proc.returncode != 0
    assert elapsed < 60
    # Worker stderr reaches the combined log that the workflow tees.
    assert "Timeout (0:00:01)!" in output
    assert "stuck_in_helper" in output


def _reliability_deadline_options() -> tuple[str, str]:
    run = _workflow_steps()["Run hermetic reliability shard"]["run"]
    invocation = re.search(
        r'tools/gnu_timeout\.sh ([^\n]*?)"\$\{step_budget\}s" python tools/ci/write_backend_matrix_summary.py run --expected-python 3.12 --',
        run,
    )
    assert (
        invocation is not None
    ), "reliability pytest must run under the shell deadline"
    options = invocation.group(1)
    signal_match = re.search(r"--signal=(\w+)", options)
    kill_match = re.search(r"--kill-after=(\d+)s", options)
    assert signal_match is not None, options
    assert kill_match is not None, options
    return signal_match.group(1), kill_match.group(1)


def _run_under_deadline(
    command: list[str],
    *,
    signal_name: str,
    kill_after: str,
    budget: str,
    log: Path,
    env=None,
) -> subprocess.CompletedProcess[str]:
    """Run ``command`` the way the reliability step does: deadline, tee, PIPESTATUS."""
    quoted = " ".join(shlex.quote(part) for part in command)
    script = (
        "set -euo pipefail\nset +e\n"
        f"tools/gnu_timeout.sh --signal={signal_name} --kill-after={kill_after} {budget} {quoted} "
        f"2>&1 | tee {shlex.quote(str(log))}\n"
        "status=${PIPESTATUS[0]}\n"
        "exit $status\n"
    )
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(REPO_ROOT),
        env=env,
    )


def test_reliability_deadline_hard_kills_a_process_ignoring_interrupts(
    tmp_path: Path,
) -> None:
    signal_name, _ = _reliability_deadline_options()
    start = time.monotonic()
    proc = _run_under_deadline(
        [
            sys.executable,
            "-c",
            "import signal, time\n"
            "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "time.sleep(30)\n",
        ],
        signal_name=signal_name,
        kill_after="1s",
        budget="1s",
        log=tmp_path / "ignored.log",
    )
    elapsed = time.monotonic() - start
    assert proc.returncode == 137
    assert elapsed < 10


def test_reliability_deadline_interrupt_keeps_junit_teardown_and_stack(
    tmp_path: Path,
) -> None:
    signal_name, _ = _reliability_deadline_options()
    probe_dir = tmp_path / "probe"
    probe_dir.mkdir()
    probe = _write(
        tmp_path,
        "test_4369_deadline.py",
        "import os, time\nfrom pathlib import Path\nimport pytest\n\n"
        "@pytest.fixture\ndef owned_stack():\n"
        "    yield\n"
        '    (Path(os.environ["PROBE_DIR_4369"]) / "teardown_ran.txt").write_text("down\\n")\n\n'
        "def stuck_in_journey():\n    time.sleep(30)\n\n"
        "def test_stuck_journey(owned_stack):\n    stuck_in_journey()\n",
    )
    junit = tmp_path / "junit.xml"
    log = tmp_path / "deadline.log"
    # This probe needs only pytest's built-in JUnit and interrupt handling.
    # Loading unrelated plugins can consume the deadline before the stuck test.
    env = dict(
        os.environ,
        PROBE_DIR_4369=str(probe_dir),
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
    )
    start = time.monotonic()
    proc = _run_under_deadline(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "--tb=short",
            "-o",
            "faulthandler_timeout=1",
            f"--junitxml={junit}",
            str(probe),
        ],
        signal_name=signal_name,
        kill_after="10s",
        budget="3s",
        log=log,
        env=env,
    )
    elapsed = time.monotonic() - start
    output = log.read_text(encoding="utf-8")
    # Cooperative deadline: pytest exits inside the grace period, so the
    # shell sees 124 (not a 137 hard kill) and the run is unsuccessful.
    assert proc.returncode == 124
    assert elapsed < 12
    assert junit.exists()
    assert (probe_dir / "teardown_ran.txt").exists()
    # Match the workflow's pre-deadline dump: GNU timeout can deliver SIGINT
    # to both pytest and its process group, interrupting pytest again while
    # it formats the first KeyboardInterrupt. The earlier dump must retain
    # the actual stuck frame even when that exception report is interrupted.
    assert "KeyboardInterrupt" in output
    dump_start = output.index("Timeout (0:00:01)!")
    interrupt_start = output.index("KeyboardInterrupt")
    assert dump_start < interrupt_start
    dump = output[dump_start:interrupt_start]
    assert re.search(r'test_4369_deadline\.py", line 11 in stuck_in_journey', dump)


def _summary_for_status(tmp_path: Path, status: str | None, outcome: str) -> str:
    import argparse

    tmp_path.mkdir(parents=True, exist_ok=True)
    log = tmp_path / "pytest.log"
    log.write_text(
        "tests/integration/reliability/test_x.py::test_journey\n", encoding="utf-8"
    )
    status_file = tmp_path / "status.txt"
    if status is not None:
        status_file.write_text(f"{status}\n", encoding="utf-8")
    args = argparse.Namespace(
        suite="reliability-shard-1",
        shard="1",
        junit=str(tmp_path / "missing-junit.xml"),
        log=str(log),
        slowest=str(tmp_path / "slowest.txt"),
        durations_snapshot=str(tmp_path / "durations.json"),
        summary=str(tmp_path / "summary.md"),
        revision="abc123",
        run_id="1",
        attempt="1",
        selected="true",
        test_outcome=outcome,
        test_seconds_file="",
        test_status_file=str(status_file),
        effective_command="python -m pytest tests/integration/reliability",
        pytest_timeout="150s",
        step_budget="600s",
        collection_status="",
    )
    markdown, _ = build_evidence(args)
    return markdown


def test_summary_distinguishes_cooperative_deadline_hard_kill_and_unavailable(
    tmp_path: Path,
) -> None:
    cooperative = _summary_for_status(tmp_path / "a", "124", "failure")
    hard_kill = _summary_for_status(tmp_path / "b", "137", "failure")
    unrecorded = _summary_for_status(tmp_path / "c", None, "failure")
    ordinary = _summary_for_status(tmp_path / "d", "1", "failure")

    def termination(markdown: str) -> str:
        line = next(
            line for line in markdown.splitlines() if line.startswith("- Termination:")
        )
        return line.lower()

    assert "cooperative" in termination(cooperative)
    assert "hard kill" in termination(hard_kill)
    assert "unavailable" in termination(unrecorded)
    assert "exit status 1" in termination(ordinary)
    labels = {termination(m) for m in (cooperative, hard_kill, unrecorded, ordinary)}
    assert len(labels) == 4
    # None of them is reported as a pass or as zero tests.
    for markdown in (cooperative, hard_kill, unrecorded, ordinary):
        assert "Outcome: `passed" not in markdown
        assert "tests=`0`" not in markdown
