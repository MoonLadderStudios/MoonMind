"""Run the real journey shell against disposable external counterparts."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "tools/first_run_journey_3938.sh"
CREDENTIAL_KEYS = (
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENROUTER_API_KEY",
    "OPENCODE_API_KEY",
    "GITHUB_PAT",
    "GH_TOKEN",
    "GITHUB_TOKEN",
)
SECRETS = (
    "sk-startup_test_secret",
    "ghp_startup_test_secret",
    "github_pat_startup_test_secret",
    "key=startup_test_secret",
)

DOCKER_COUNTERPART = r"""
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
if args == ["compose", "version"]:
    print("Docker Compose test counterpart")
    raise SystemExit(0)
config = json.loads(Path(os.environ["STARTUP_TEST_CONFIG"]).read_text())
calls = Path(os.environ["STARTUP_TEST_DOCKER_CALLS"])
image = os.environ.get("MOONMIND_IMAGE", "")
phase = "source" if image == "test-source" else "candidate"
footprint = config.get("footprint", {}).get(phase, {})
if args[:1] != ["compose"]:
    with calls.with_suffix(".host.jsonl").open("a") as output:
        output.write(json.dumps(args) + "\n")
    if args[:1] == ["port"]:
        print("127.0.0.1:17321")
    elif args[:2] == ["image", "inspect"]:
        print("sha256:" + "a" * 64)
    elif args[:2] == ["volume", "ls"]:
        history = calls.with_suffix(".host.jsonl").read_text().splitlines()
        removed = {name for line in history for name in json.loads(line)[2:]
                   if json.loads(line)[:2] == ["volume", "rm"]}
        kept = config.get("leftover_volumes", [])
        print("\n".join(name for name in kept
                        if name not in removed or config.get("volumes_in_use")))
    else:
        print(footprint.get(args[0], ""))
    raise SystemExit(footprint.get("host_status", 0))
previous = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
directory = Path(args[args.index("--project-directory") + 1])
command = args[args.index("--project-directory") + 2:]
startup = command[:1] == ["up"] and "600" in command
attempt = 1 + sum(item["startup"] and item["phase"] == phase for item in previous)
statuses = config.get(phase + "_statuses", [0])
status = statuses[min(attempt - 1, len(statuses) - 1)] if startup else 0
entry = {
    "command": command, "project": args[args.index("--project-name") + 1],
    "directory": str(directory), "phase": phase, "startup": startup,
    "attempt": attempt, "status": status,
    "env_exists": (Path(os.environ["STARTUP_TEST_REPO"]) / ".env").exists(),
    "credentials": [key for key in config["credential_keys"] if key in os.environ],
    "workspace_volume": os.environ.get("MOONMIND_AGENT_WORKSPACES_VOLUME_NAME"),
    "environment": {key: value for key, value in os.environ.items() if key.endswith("_VOLUME_NAME")},
    "control_network": os.environ.get("MOONMIND_CONTROL_PLANE_NETWORK"),
    "overrides": [json.loads(Path(args[index + 1]).read_text())
                  for index, item in enumerate(args[:-1])
                  if item == "-f" and args[index + 1].endswith(".json")],
}
phase_file = Path(os.environ["FIRST_RUN_3938_LOG_DIR"]) / "fresh/state/measurement-phase"
entry["measurement_phase"] = (
    next(reversed(json.loads(phase_file.read_text())), None) if phase_file.exists() else None
)
with calls.open("a") as output:
    output.write(json.dumps(entry) + "\n")
if startup:
    for index in range(config.get("lines", 80)):
        print(f"startup-line-{index:05d} sk-startup_test_secret ghp_startup_test_secret github_pat_startup_test_secret key=startup_test_secret",
              file=sys.stderr if index % 2 else sys.stdout, flush=True)
        if index == 0 and config.get("separate_receipts"):
            log = Path(os.environ["FIRST_RUN_3938_LOG_DIR"]) / "fresh/compose-startup-candidate-1.log"
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if log.is_file() and "startup-line-00000" in log.read_text():
                    entry["early_receipt_observed"] = True
                    break
                time.sleep(0.01)
            calls.write_text("".join(json.dumps(item) + "\n" for item in [*previous, entry]))
            time.sleep(0.04)
    if config.get("summary_failure"):
        log = Path(os.environ["FIRST_RUN_3938_LOG_DIR"]) / "upgrade" / f"compose-startup-source-{attempt}.log"
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if log.is_file() and log.stat().st_size:
                log.rename(log.with_suffix(".recorded"))
                log.symlink_to("/dev/full")
                break
            time.sleep(0.01)
    raise SystemExit(status)
if "config" in command[:3]:
    model_phase = (directory / "fixture-release").read_text().strip()
    print(json.dumps(config.get("compose_models", {}).get(model_phase, config.get("compose_config", {"services": {"minio": {"image": "test-minio"}, "api": {}, "temporal-worker-core": {}}}))))
elif command[:1] == ["top"]:
    print(footprint.get("top", ""))
    if footprint.get("top_stderr"):
        print(footprint["top_stderr"], file=sys.stderr)
    raise SystemExit(footprint.get("top_status", 0))
elif command[:1] == ["logs"]:
    print("cleanup sk-startup_test_secret ghp_startup_test_secret github_pat_startup_test_secret key=startup_test_secret")
elif command[:6] == ["exec", "-T", "api", "python", "-", "--project"]:
    print(json.dumps({"status": "completed", "artifactBytes": 42, "memoryDecisions": 0}))
else:
    print("external Docker observation")
time.sleep(config.get("cleanup_sleep", 0) if command[:1] in (["logs"], ["ps"], ["down"]) else 0)
"""

API_COUNTERPART = r"""
import json, os, sys
from pathlib import Path

call = Path(os.environ["STARTUP_TEST_API_CALLS"])
with call.open("a") as output:
    output.write(json.dumps(sys.argv[1:]) + "\n")
state = Path(sys.argv[sys.argv.index("--state-file") + 1])
state.parent.mkdir(parents=True, exist_ok=True)
run = {"workflowId": "mm:scheduled", "temporalRunId": "first-run"}
state.write_text(json.dumps({"ownedWork": {"runs": [run]}}))
"""


def _executable(path: Path, source: str) -> None:
    path.write_text(f"#!{sys.executable}\n" + source)
    path.chmod(0o755)


@dataclass
class Journey:
    repo: Path
    logs: Path
    config: Path
    docker_calls: Path
    api_calls: Path
    env: dict[str, str]
    source_revision: str

    def run(
        self,
        *,
        upgrade: bool = False,
        controller: bool = False,
        two_owners: bool = False,
        **config: object,
    ) -> subprocess.CompletedProcess:
        self.config.write_text(
            json.dumps({"credential_keys": CREDENTIAL_KEYS, **config})
        )
        return subprocess.run(
            [
                "bash",
                str(self.repo / "tools/first_run_journey_3938.sh"),
                *(
                    ["--upgrade"]
                    if upgrade
                    else (
                        ["--controller"]
                        if controller
                        else ["--two-owners"] if two_owners else []
                    )
                ),
            ],
            cwd=self.repo,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def calls(self) -> list[dict]:
        return [json.loads(line) for line in self.docker_calls.read_text().splitlines()]

    def startups(self) -> list[dict]:
        return [call for call in self.calls() if call["startup"]]

    def assert_cleaned(self) -> None:
        calls = self.calls()
        assert sum(call["command"][:1] == ["down"] for call in calls) == 1
        assert all(call["project"] == "moonmind-test-startup-unit" for call in calls)
        assert all(not call["env_exists"] and not call["credentials"] for call in calls)
        assert (self.repo / ".env").read_text() == "CALLER_ENV=must-survive\n"
        for call in calls:
            if call["directory"] != str(self.repo):
                assert not Path(call["directory"]).exists()


@pytest.fixture
def journey(tmp_path: Path) -> Journey:
    repo = tmp_path / "checkout"
    tools = repo / "tools"
    tools.mkdir(parents=True)
    (tools / SCRIPT.name).write_text(SCRIPT.read_text())
    (tools / "worker_runtime_measurements.py").write_text(
        (SCRIPT.parent / "worker_runtime_measurements.py").read_text()
    )
    (tools / "worker_runtime_activity_probe.py").write_text(
        (SCRIPT.parent / "worker_runtime_activity_probe.py").read_text()
    )
    (tools / "host_network_reach.py").write_text(
        (SCRIPT.parent / "host_network_reach.py").read_text()
    )
    (tools / "single_user_journey_checks.py").write_text(API_COUNTERPART)
    (tools / "single_user_journey_cutover.py").write_text(
        f"import sys\nsys.path.insert(0, {str(SCRIPT.parents[1])!r})\n"
        + r"""
import asyncio, hashlib, json, os
from pathlib import Path
from deploy.controller.record import OperationStore
from moonmind.workflows.skills.deployment_release import run_controller_omnigent_step

args = sys.argv[1:]
config = json.loads(Path(os.environ['STARTUP_TEST_CONFIG']).read_text())
calls = Path(os.environ['STARTUP_TEST_API_CALLS']).read_text()
repo = Path(args[args.index('--repo') + 1])
files = [args[index + 1] for index, item in enumerate(args) if item == '-f']
target = {'project': args[args.index('--project') + 1],
          'projectDir': str(repo), 'composeFiles': files}
state = repo / 'deploy/state'
os.environ['MOONMIND_DEPLOYMENT_LOCAL_PROJECT_DIR'] = str(repo)
os.environ['MOONMIND_DEPLOYMENT_DESIRED_STATE_ENV_FILE'] = str(state / '.env.deploy')
os.environ['MOONMIND_DEPLOYMENT_LOCK_DIR'] = str(state / 'locks')
# This boundary check exercises the actual path admission and durable helper
# handoff with Omnigent disabled. It does not claim an image installation.
os.environ['OMNIGENT_ENABLED'] = 'false'
operation = OperationStore(state / 'controller').begin(
    stack=target['project'], desired_image=args[args.index('--image') + 1],
    source_revision=args[args.index('--revision') + 1], target=target,
)
payload = {'operationId': operation['operationId'], 'target': operation['target'],
           'moonmindImage': operation['desired']['image'],
           'controllerCapabilities': ['controller-handoff', 'active-journal-transition',
                                      'unversioned-routing-cutover']}
selection = asyncio.run(run_controller_omnigent_step('select', payload))
key = hashlib.sha256(operation['operationId'].encode()).hexdigest()[:32]
directory = state / 'controller-omnigent-jobs' / key
request = json.loads((directory / 'request.json').read_text())
assert json.loads((directory / 'selection.json').read_text()) == selection
assert asyncio.run(run_controller_omnigent_step('select', payload)) == selection
assert asyncio.run(run_controller_omnigent_step(
    'migrate', {**payload, 'selectedRevision': selection.get('revision')}
)) == selection
result = {'passed': not config.get('cutover_failure'), 'args': args,
          'candidate_work_started': 'after-upgrade' in calls,
          'helperRequest': request, 'helperSelection': selection,
          'isolation': json.loads(Path(files[1]).read_text())}
Path(args[args.index('--receipt-file') + 1]).write_text(json.dumps(result))
raise SystemExit(0 if result['passed'] else 1)
"""
    )
    (tools / "single_user_journey_browser.mjs").write_text(
        "// External browser counterpart.\n"
    )
    for helper in ("two_owner_journey_api.py", "two_owner_journey_launches.py"):
        (tools / helper).write_text("# Runs only inside the API container.\n")
    (repo / "docker-compose.yaml").write_text("services: {}\n")
    (repo / "fixture-release").write_text("source\n")
    for command in (
        ["git", "init", "--quiet", str(repo)],
        ["git", "-C", str(repo), "config", "user.name", "Journey fixture"],
        ["git", "-C", str(repo), "config", "user.email", "fixture@example.invalid"],
        ["git", "-C", str(repo), "add", "."],
        ["git", "-C", str(repo), "commit", "--quiet", "-m", "Source fixture"],
    ):
        subprocess.run(command, check=True, capture_output=True)
    source_revision = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        text=True,
    ).strip()
    (repo / "fixture-release").write_text("candidate\n")
    subprocess.run(
        ["git", "-C", str(repo), "commit", "--quiet", "-am", "Candidate fixture"],
        check=True,
        capture_output=True,
    )
    (repo / ".env").write_text("CALLER_ENV=must-survive\n")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    config = tmp_path / "external-config.json"
    docker_calls = tmp_path / "docker-calls.jsonl"
    api_calls = tmp_path / "api-calls.jsonl"
    _executable(binaries / "docker", DOCKER_COUNTERPART)
    _executable(
        binaries / "curl",
        "import json, os\nfrom pathlib import Path\n"
        "config = json.loads(Path(os.environ['STARTUP_TEST_CONFIG']).read_text())\n"
        "print(json.dumps({'status': 'ok', 'db': 'connected', "
        "'migration_required': False, 'setup_required': False, **config.get('health', {})}))\n",
    )
    _executable(binaries / "node", "raise SystemExit(0)\n")
    env = {
        key: os.environ[key] for key in ("PATH", "HOME", "LANG") if key in os.environ
    }
    env.update(
        {
            "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
            "TMPDIR": str(tmp_path),
            "MOONMIND_TEST_COMPOSE_PROJECT_NAME": "moonmind-test-startup-unit",
            "MOONMIND_IMAGE": "test-candidate",
            "FIRST_RUN_3938_UPGRADE_FROM": "test-source",
            "FIRST_RUN_3938_UPGRADE_FROM_REVISION": source_revision,
            "FIRST_RUN_3938_LOG_DIR": str(tmp_path / "logs"),
            "STARTUP_TEST_REPO": str(repo),
            "STARTUP_TEST_CONFIG": str(config),
            "STARTUP_TEST_DOCKER_CALLS": str(docker_calls),
            "STARTUP_TEST_API_CALLS": str(api_calls),
            **{key: "synthetic-inherited-credential" for key in CREDENTIAL_KEYS},
        }
    )
    return Journey(
        repo, tmp_path / "logs", config, docker_calls, api_calls, env, source_revision
    )


def _startup_log(journey: Journey, mode: str, phase: str, attempt: int) -> str:
    path = journey.logs / mode / f"compose-startup-{phase}-{attempt}.log"
    assert path.is_file(), "Compose startup output must be retained as an attempt log"
    return path.read_text()


def _assert_redacted(text: str) -> None:
    assert all(secret not in text for secret in SECRETS)
    assert "***" in text


def test_failed_startup_retains_early_redacted_receipts_and_original_status(
    journey: Journey,
) -> None:
    result = journey.run(candidate_statuses=[7], separate_receipts=True)
    assert result.returncode != 0
    assert len(journey.startups()) == 1
    journey.assert_cleaned()
    output = _startup_log(journey, "fresh", "candidate", 1)
    assert journey.startups()[0].get(
        "early_receipt_observed"
    ), "Receipt must be logged before Compose exits"
    assert "startup-line-00000" in output and "startup-line-00079" in output
    _assert_redacted(output + result.stdout + result.stderr)
    receipts = [
        datetime.fromisoformat(line.split(" ", 1)[0])
        for line in output.splitlines()
        if "startup-line-" in line
    ]
    assert all(receipt.utcoffset().total_seconds() == 0 for receipt in receipts)
    assert (receipts[-1] - receipts[0]).total_seconds() >= 0.03
    assert re.search(
        r"compose-startup phase=candidate attempt=1 elapsed_seconds=\d+ exit_status=7",
        output,
    )
    assert "startup-line-00000" not in result.stdout
    assert "startup-line-00079" in result.stdout


def test_stuck_cleanup_is_bounded_and_keeps_the_original_failure(
    journey: Journey,
) -> None:
    journey.env["MOONMIND_TEST_CLEANUP_TIMEOUT"] = "1"
    started = time.monotonic()

    result = journey.run(candidate_statuses=[7], cleanup_sleep=120)

    assert result.returncode == 1
    assert time.monotonic() - started < 25
    assert "Error: compose up failed" in result.stderr
    journey.assert_cleaned()


@pytest.mark.parametrize("line_count", [40, 5005, 5100])
def test_startup_stream_retention_is_bounded_without_tail_overlap(
    journey: Journey, line_count: int
) -> None:
    result = journey.run(candidate_statuses=[7], lines=line_count)
    assert result.returncode != 0
    output = _startup_log(journey, "fresh", "candidate", 1)
    retained = [int(value) for value in re.findall(r"startup-line-(\d+)", output)]
    expected = list(range(min(line_count, 5000)))
    expected += list(range(max(5000, line_count - 40), line_count))
    assert retained == expected
    assert len(retained) == len(set(retained))
    if line_count > 5040:
        assert f"{line_count - 5040} omitted between first 5000 and final 40" in output
    else:
        assert "startup output truncated" not in output
    _assert_redacted(output + result.stdout + result.stderr)
    journey.assert_cleaned()


def test_upgrade_source_retries_and_controller_failure_keeps_source_evidence(
    journey: Journey,
) -> None:
    result = journey.run(
        upgrade=True, source_statuses=[7, 8, 0], cutover_failure=True, lines=2
    )
    assert result.returncode != 0
    assert [(call["phase"], call["status"]) for call in journey.startups()] == [
        ("source", 7),
        ("source", 8),
        ("source", 0),
    ]
    for attempt, status in ((1, 7), (2, 8), (3, 0)):
        output = _startup_log(journey, "upgrade", "source", attempt)
        assert f"phase=source attempt={attempt}" in output
        assert f"exit_status={status}" in output
    receipt = json.loads(
        (journey.logs / "upgrade/state/routing-cutover.json").read_text()
    )
    assert not receipt["passed"]
    journey.assert_cleaned()


def test_upgrade_source_failure_stops_at_three_attempts(journey: Journey) -> None:
    result = journey.run(upgrade=True, source_statuses=[7], lines=2)
    assert result.returncode != 0
    assert [(call["phase"], call["status"]) for call in journey.startups()] == [
        ("source", 7)
    ] * 3
    assert not journey.api_calls.exists()
    journey.assert_cleaned()


@pytest.mark.parametrize("failure", ["open", "write", "summary"])
def test_logging_failure_never_retries_successful_compose(
    journey: Journey, failure: str
) -> None:
    log = journey.logs / "upgrade/compose-startup-source-1.log"
    log.parent.mkdir(parents=True)
    if failure == "open":
        log.mkdir()
    elif failure == "write":
        log.symlink_to("/dev/full")
    result = journey.run(
        upgrade=True,
        source_statuses=[0],
        candidate_statuses=[0],
        lines=0 if failure == "open" else 1,
        summary_failure=failure == "summary",
    )
    assert result.returncode != 0
    assert [(call["phase"], call["status"]) for call in journey.startups()] == [
        ("source", 0)
    ]
    assert "startup diagnostics" in result.stderr
    assert not journey.api_calls.exists()
    journey.assert_cleaned()


@pytest.mark.parametrize("problem", ["migration_required", "setup_required"])
def test_healthy_compose_does_not_hide_api_readiness_failure(
    journey: Journey, problem: str
) -> None:
    result = journey.run(candidate_statuses=[0], lines=2, health={problem: True})
    assert result.returncode != 0
    assert problem in result.stderr
    assert not journey.api_calls.exists()
    journey.assert_cleaned()


def test_successful_startup_preserves_complete_fresh_journey_and_cleanup(
    journey: Journey,
) -> None:
    result = journey.run(candidate_statuses=[0], lines=2)
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(journey.startups()) == 1
    calls = [json.loads(line)[0] for line in journey.api_calls.read_text().splitlines()]
    assert calls == [
        "controller_conversion",
        "populate",
        "access",
        "vector_free",
        "access",
        "canceled",
        "credential",
        "verify",
        "release",
        "generate",
        "generated_verify",
    ]
    assert any(call["command"] == ["restart", "temporal-worker-core"] for call in journey.calls())
    output = _startup_log(journey, "fresh", "candidate", 1)
    assert "phase=candidate attempt=1" in output and "exit_status=0" in output
    journey.assert_cleaned()


COMPOSE_MODEL = {
    "services": {
        "minio": {"image": "test-minio"},
        "api": {"depends_on": {"init-db": {"condition": "service_completed_successfully"}}},
        "init-db": {"restart": "no"},
        "temporal-worker-workflow": {},
        "temporal-ui": {"profiles": ["temporal-ui"]},
        "omnigent-host-claude": {"profiles": ["omnigent-host-claude"]},
    }
}


def _top(workflow_rows: list[str], top_format: str) -> str:
    if top_format == "table":
        # Current Docker Compose v2 prints one table for every selected service.
        return "\n".join(
            [
                "SERVICE                    #   UID    PID    PPID   C    STIME   TTY   TIME       CMD",
                *(f"temporal-worker-workflow   1   {row}" for row in workflow_rows),
            ]
        )
    return "\n".join(
        [
            "moonmind-test-startup-unit-temporal-worker-workflow-1",
            "UID    PID    PPID   C    STIME   TTY   TIME       CMD",
            *workflow_rows,
        ]
    )


def _footprint(
    workflow_rows: list[str], workflow_mib: int, top_format: str = "table"
) -> dict[str, str]:
    stats = [
        {"ID": "a1", "Name": "api-1", "CPUPerc": "1.0%", "MemUsage": "300MiB / 7.7GiB", "PIDs": "20"},
        {"ID": "w1", "Name": "workflow-1", "CPUPerc": "2.0%", "MemUsage": f"{workflow_mib}MiB / 7.7GiB", "PIDs": "40"},
        {"ID": "h1", "Name": "host-1", "CPUPerc": "0.5%", "MemUsage": "1GiB / 7.7GiB", "PIDs": "5"},
    ]
    return {
        "ps": "a1\tapi\nw1\ttemporal-worker-workflow\nh1\tomnigent-host-claude",
        "stats": "\n".join(json.dumps(row) for row in stats),
        "top": _top(workflow_rows, top_format),
    }


@pytest.mark.parametrize("top_format", ["table", "per-container"])
def test_upgrade_records_before_and_after_resource_footprint(
    journey: Journey, top_format: str
) -> None:
    init = "root 1 0 0 10:00 ? 00:00:00 /sbin/docker-init -- python"
    supervisor = [
        init,
        "app 7 1 1 10:00 ? 00:00:01 python start-workflow-worker-group.py key=startup_test_secret",
        "app 9 7 9 10:00 ? 00:00:05 python -m moonmind.workflows.temporal.worker_runtime",
        "app 10 7 9 10:00 ? 00:00:05 python -m moonmind.workflows.temporal.worker_runtime",
    ]
    single = [init, "app 7 1 9 10:00 ? 00:00:05 python -m moonmind.workflows.temporal.worker_runtime"]
    result = journey.run(
        upgrade=True,
        source_statuses=[0],
        candidate_statuses=[0],
        lines=1,
        compose_config=COMPOSE_MODEL,
        footprint={
            "source": _footprint(supervisor, 600, top_format),
            "candidate": _footprint(single, 250, top_format),
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    source = (journey.logs / "upgrade/resource-footprint-source.log").read_text()
    candidate = (journey.logs / "upgrade/resource-footprint-candidate.log").read_text()
    for text in (source, candidate):
        assert "long-lived: api minio temporal-worker-workflow" in text
        assert "one-shot init: init-db" in text
        assert "optional profiles (not running): temporal-ui[temporal-ui]" in text
        assert "on-demand (profile service running): omnigent-host-claude[omnigent-host-claude]" in text
        assert "temporal-worker-workflow" in text and "docker-init" in text
        assert "startup_test_secret" not in text
    assert (
        "footprint phase=source running_containers=3 memory_mib=1924 "
        "workflow_worker_processes=4 workflow_worker_python_processes=3 "
        "workflow_worker_memory_mib=600"
    ) in source
    assert (
        "footprint phase=candidate running_containers=3 memory_mib=1574 "
        "workflow_worker_processes=2 workflow_worker_python_processes=1 "
        "workflow_worker_memory_mib=250"
    ) in candidate
    host_calls = [
        json.loads(line)
        for line in journey.docker_calls.with_suffix(".host.jsonl").read_text().splitlines()
    ]
    assert all(
        "label=com.docker.compose.project=moonmind-test-startup-unit" in call
        for call in host_calls
        if call[0] == "ps"
    )
    journey.assert_cleaned()


def test_fresh_journey_records_what_a_test_host_can_reach(journey: Journey) -> None:
    result = journey.run(
        footprint={"candidate": {"run": '{"observations": []}', "inspect": "10.9.0.4"}}
    )
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = journey.logs / "fresh/host-network-reach.json"
    assert json.loads(recorded.read_text()) == {"observations": []}

    calls = [
        json.loads(line)
        for line in journey.docker_calls.with_suffix(".host.jsonl").read_text().splitlines()
    ]
    runs = [call for call in calls if call[0] == "run"]
    network = "moonmind-test-startup-unit_omnigent-egress-network"
    assert len(runs) == 2
    assert all(call[call.index("--network") + 1] == network for call in runs)
    peer = runs[0][runs[0].index("--name") + 1]
    assert peer.startswith("moonmind-test-startup-unit-")
    assert f"other-host={peer}:6767" in runs[1]
    # Names that do not resolve prove nothing, so services are dialed by address.
    assert "postgres=10.9.0.4:5432" in runs[1]
    assert ["rm", "-f", peer] in calls
    journey.assert_cleaned()


def test_unavailable_host_network_probe_never_fails_the_journey(journey: Journey) -> None:
    result = journey.run(footprint={"candidate": {"host_status": 1}})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "host network reach unavailable" in result.stderr


def test_unavailable_resource_footprint_never_fails_the_journey(journey: Journey) -> None:
    result = journey.run(
        candidate_statuses=[0],
        lines=1,
        footprint={"candidate": {"host_status": 1, "stats": "not json"}},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    footprint = (journey.logs / "fresh/resource-footprint-candidate.log").read_text()
    assert "footprint phase=candidate unavailable" in footprint
    journey.assert_cleaned()


@pytest.mark.parametrize(
    ("top", "status", "stderr"),
    [
        ("unexpected compose top output", 0, ""),
        ("", 1, "service temporal-worker-workflow is not running"),
    ],
)
def test_unobserved_worker_processes_are_unavailable_not_zero(
    journey: Journey, top: str, status: int, stderr: str
) -> None:
    footprint = _footprint([], 250) | {"top": top, "top_status": status, "top_stderr": stderr}
    result = journey.run(
        candidate_statuses=[0], lines=1, compose_config=COMPOSE_MODEL,
        footprint={"candidate": footprint},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    text = (journey.logs / "fresh/resource-footprint-candidate.log").read_text()
    assert (
        "footprint phase=candidate running_containers=3 memory_mib=1574 "
        "workflow_worker_processes=unavailable workflow_worker_python_processes=unavailable "
        "workflow_worker_memory_mib=250"
    ) in text
    assert f"compose top exit_status={status}" in text
    if stderr:
        assert stderr in text


def test_generated_execution_uses_only_project_owned_storage_and_cleans_before_download(
    journey,
):
    journey.env["MOONMIND_AGENT_WORKSPACES_VOLUME_NAME"] = "caller-workspaces"
    journey.env["MOONMIND_CONTROL_PLANE_NETWORK"] = "caller-control"
    result = journey.run(candidate_statuses=[0], lines=1)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = journey.calls()
    assert all(
        call["workspace_volume"] == "moonmind-test-startup-unit-agent-workspaces"
        for call in calls
    )
    assert all(
        call["control_network"] == "moonmind-test-startup-unit_control-plane-network"
        for call in calls
    )
    assert any(
        "cleanup" in call["command"] and "exec" in call["command"] for call in calls
    )
    phases = [json.loads(line) for line in journey.api_calls.read_text().splitlines()]
    assert phases[-2][0] == "generate"
    assert phases[-1][0] == "generated_verify" and "--cleanup-receipt" in phases[-1]
    assert calls[0]["directory"] != str(journey.repo)
    journey.assert_cleaned()


@pytest.mark.parametrize("topology", ["separate", "combined"])
def test_worker_comparison_runs_same_journey_with_measured_topology(journey, topology):
    from tests.unit.tools.test_worker_runtime_measurements import model

    journey.env.update(
        FIRST_RUN_3938_WORKER_TOPOLOGY=topology,
        FIRST_RUN_3938_MEASUREMENT_INTERVAL="0.01",
        FIRST_RUN_3938_MEASUREMENT_IDLE_SECONDS="0.03",
    )
    result = journey.run(candidate_statuses=[0], lines=1, compose_config=model())
    assert result.returncode == 0, result.stdout + result.stderr
    startup = journey.startups()[0]
    overrides = [
        entry for entry in startup["overrides"] if "PYTHONASYNCIODEBUG" in str(entry)
    ]
    assert len(overrides) == 1
    service = "temporal-worker-core" if topology == "combined" else "temporal-worker-workflow"
    workflow = overrides[0]["services"][service]
    assert workflow["environment"]["PYTHONASYNCIODEBUG"] == "1"
    if topology == "combined":
        environment = {
            **model()["services"]["temporal-worker-core"]["environment"],
            **workflow["environment"],
        }
        assert environment["TEMPORAL_WORKER_FLEET"] == "artifacts"
        assert "integrations" in environment["TEMPORAL_WORKER_FLEETS"]
    report = json.loads(
        (journey.logs / "fresh/worker-runtime-measurements.json").read_text()
    )
    assert report["topology"] == topology
    assert "Unverified" in report["normalUseObservation"]
    assert list(report["phaseStartedAt"]) == [
        "startup",
        "cold_idle",
        "workload",
        "restart",
        "post_restart_workload",
        "warm_idle",
        "stop",
    ]
    restart_calls = [
        call for call in journey.calls() if call["command"][:1] == ["restart"]
    ]
    assert restart_calls and all(
        call["measurement_phase"] == "restart" for call in restart_calls
    )
    restarted_wait = [
        call
        for call in journey.calls()
        if call["command"][:1] == ["up"]
        and "300" in call["command"]
        and call["command"][-1] == service
    ]
    assert restarted_wait and all(
        call["measurement_phase"] == "restart" for call in restarted_wait
    )
    probe_calls = [
        call
        for call in journey.calls()
        if call["command"][:6] == ["exec", "-T", "api", "python", "-", "--project"]
    ]
    assert probe_calls[0]["measurement_phase"] == "post_restart_workload"
    assert not any(
        "secret" in key.lower()
        for worker in report["workers"].values()
        for key in worker
    )
    receipt = json.loads(
        (journey.logs / "fresh/worker-runtime-activity-probe.json").read_text()
    )
    assert receipt["status"] == "completed"
    assert (
        sum(
            call["command"][:6] == ["exec", "-T", "api", "python", "-", "--project"]
            for call in journey.calls()
        )
        == 1
    )
    journey.assert_cleaned()


def test_failed_measurement_stop_marker_does_not_skip_teardown_or_env_restore(journey):
    from tests.unit.tools.test_worker_runtime_measurements import model

    tool = journey.repo / "tools/worker_runtime_measurements.py"
    tool.write_text(
        tool.read_text()
        .replace("default=1200", "default=3")
        .replace(
            'if __name__ == "__main__":\n    main()',
            'if __name__ == "__main__":\n    if sys.argv[-1] == "stop":\n        raise SystemExit(11)\n    main()',
        )
    )
    journey.env.update(
        FIRST_RUN_3938_WORKER_TOPOLOGY="separate",
        FIRST_RUN_3938_MEASUREMENT_INTERVAL="0.01",
        FIRST_RUN_3938_MEASUREMENT_IDLE_SECONDS="0.03",
    )
    result = journey.run(candidate_statuses=[0], lines=1, compose_config=model())
    assert result.returncode == 0, result.stdout + result.stderr
    assert "measurement stop marker unavailable" in result.stderr
    journey.assert_cleaned()


@pytest.mark.parametrize("blocked", ["logs", "state"])
def test_early_log_setup_failure_restores_callers_environment(journey, blocked):
    if blocked == "logs":
        journey.logs.write_text("caller-owned file")
    else:
        (journey.logs / "fresh").mkdir(parents=True)
        (journey.logs / "fresh/state").write_text("caller-owned file")
    result = journey.run()
    assert result.returncode != 0
    assert (journey.repo / ".env").read_text() == "CALLER_ENV=must-survive\n"
    assert "unbound variable" not in result.stderr


def test_upgrade_converges_routing_before_candidate_work(journey: Journey) -> None:
    result = journey.run(upgrade=True, lines=1)
    assert result.returncode == 0, result.stdout + result.stderr
    # The controller installs the candidate; the runner boots only the source.
    assert [call["phase"] for call in journey.startups()] == ["source"]
    receipt = json.loads(
        (journey.logs / "upgrade/state/routing-cutover.json").read_text()
    )
    assert receipt["passed"]
    args = receipt["args"]
    assert args[args.index("--project") + 1] == "moonmind-test-startup-unit"
    assert args[args.index("--image") + 1] == "127.0.0.1:17321/moonmind:journey"
    assert args[args.index("--api-base") + 1] == "http://127.0.0.1:7000"
    files = [args[index + 1] for index, item in enumerate(args) if item == "-f"]
    assert files[0].endswith("/docker-compose.yaml")
    assert files[1].endswith("/isolation.json")
    request = receipt["helperRequest"]
    assert request["target"]["composeFiles"] == files
    assert all(
        Path(path).is_relative_to(request["target"]["projectDir"]) for path in files
    )
    assert receipt["helperSelection"] == {
        "status": "skipped",
        "reason": "omnigent runtime not enabled",
    }
    assert (
        receipt["isolation"]["services"]["api"]["environment"][
            "MOONMIND_CONTROL_PLANE_NETWORK"
        ]
        == "moonmind-test-startup-unit_control-plane-network"
    )
    assert not receipt["candidate_work_started"]
    phases = [json.loads(line) for line in journey.api_calls.read_text().splitlines()]
    names = [call[0] for call in phases]
    assert names.index("conversion") < names.index("controller_conversion")
    assert names.index("controller_conversion") < names.index(
        "populate", names.index("conversion")
    )
    check = phases[names.index("controller_conversion")]
    assert check[check.index("--label") + 1] == "before-upgrade"
    assert check[check.index("--expect") + 1] == "eligible_conversion"
    assert check[check.index("--project") + 1] == "moonmind-test-startup-unit"
    assert check[check.index("--repo") + 1] == files[0].removesuffix(
        "/docker-compose.yaml"
    )
    assert [
        check[index + 1] for index, item in enumerate(check) if item == "--compose-file"
    ] == files
    journey.assert_cleaned()


def test_upgrade_routing_failure_stops_candidate_work(journey: Journey) -> None:
    result = journey.run(upgrade=True, cutover_failure=True, lines=1)
    assert result.returncode != 0
    receipt = json.loads(
        (journey.logs / "upgrade/state/routing-cutover.json").read_text()
    )
    assert not receipt["passed"]
    calls = journey.api_calls.read_text()
    assert "after-upgrade" not in calls
    journey.assert_cleaned()


def test_upgrade_uses_source_preset_contract_only_before_replacement(
    journey: Journey,
) -> None:
    result = journey.run(upgrade=True, lines=1)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [json.loads(line) for line in journey.api_calls.read_text().splitlines()]
    preset_checks = [call for call in calls if call[0] in {"populate", "verify"}]
    assert [(call[0], "--pre-upgrade-release" in call) for call in preset_checks] == [
        ("populate", True),
        ("verify", True),
        ("verify", False),
        ("populate", False),
        ("verify", False),
    ]
    journey.assert_cleaned()


def test_upgrade_isolation_uses_each_releases_actual_workers(journey):
    source = {"services": {
        "api": {}, "minio": {"image": "test-minio"},
        "temporal-worker-workflow": {}, "temporal-worker-artifacts": {},
    }}
    candidate = {"services": {
        "api": {}, "minio": {"image": "test-minio"}, "temporal-worker-core": {},
    }}
    result = journey.run(
        upgrade=True, source_statuses=[0], candidate_statuses=[0], lines=1,
        compose_models={"source": source, "candidate": candidate},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    source_overlays = journey.startups()[0]["overrides"]
    assert any(
        "temporal-worker-artifacts" in overlay.get("services", {})
        for overlay in source_overlays
    )
    receipt = json.loads(
        (journey.logs / "upgrade/state/routing-cutover.json").read_text()
    )
    assert set(receipt["isolation"]["services"]) == {"api", "temporal-worker-core"}
    journey.assert_cleaned()


@pytest.mark.parametrize("mode", ["fresh", "upgrade", "controller", "two-owners"])
def test_only_missing_controller_fixture_disables_integrated_service(journey, mode):
    result = journey.run(
        upgrade=mode == "upgrade",
        controller=mode == "controller",
        two_owners=mode == "two-owners",
        candidate_statuses=[7],
        source_statuses=[7],
        lines=1,
        compose_config={
            "services": {"api": {}, "controller": {}, "minio": {"image": "test-minio"}}
        },
    )
    assert result.returncode != 0  # Stop after observing real startup arguments.
    startups = journey.startups()
    assert startups
    isolation = startups[0]["overrides"][0]["services"]
    # The cutover helper is the controller of the two-owner upgrade, so the old
    # release must not run its own against the same state.
    if mode in {"controller", "two-owners"}:
        assert isolation["controller"]["profiles"] == ["journey-controller-intentionally-absent"]
    else:
        assert "controller" not in isolation
    journey.assert_cleaned()


def _host_calls(journey: Journey) -> list[list[str]]:
    log = journey.docker_calls.with_suffix(".host.jsonl")
    return [json.loads(line) for line in log.read_text().splitlines()]


def _command(call: dict) -> str | None:
    """The command an API container is given, when an override replaces it."""

    for overlay in reversed(call["overrides"]):
        command = overlay.get("services", {}).get("api", {}).get("command")
        if command:
            return " ".join(command)
    return None


def test_two_owner_journey_saves_upgrades_and_only_then_adds_owners(
    journey: Journey,
) -> None:
    result = journey.run(two_owners=True, lines=1)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [json.loads(line) for line in journey.api_calls.read_text().splitlines()]
    phases = [(call[0], call[call.index("--label") + 1]) for call in calls]
    upgraded = phases.index(("controller_conversion", "before-upgrade"))
    assert [name for name, _ in phases[:upgraded]] == [
        "populate",
        "canceled",
        "credential",
        "verify",
        "owned_work",
        "owned_launches",
        "generate",
        "generated_verify",
    ]
    after = phases.index(("populate", "after-upgrade"))
    assert [name for name, _ in phases[upgraded:after]] == [
        "controller_conversion",
        "verify",
        "generated_verify",
        "owned_work_retained",
        "owned_schedule",
        "owned_launches",
        "two_owners",
        "owned_launches",
        "owner_selection_off",
        "release",
    ]
    # The ordinary journey then passes on the same stack.
    assert [name for name, _ in phases[after:]][-2:] == ["generate", "generated_verify"]
    check = calls[upgraded]
    assert check[check.index("--expect") + 1] == "fresh_init"
    # Both releases accept the same requests; nothing is sent in an old shape.
    assert not any("--pre-upgrade-release" in call for call in calls)

    # The runner boots only the old release; the controller installs the new one.
    assert [call["phase"] for call in journey.startups()] == ["source"]
    receipt = json.loads(
        (journey.logs / "two-owners/state/routing-cutover.json").read_text()
    )
    assert receipt["passed"] and not receipt["candidate_work_started"]
    journey.assert_cleaned()


def test_owner_selection_runs_only_while_the_owners_are_checked(
    journey: Journey,
) -> None:
    result = journey.run(two_owners=True, lines=1)
    assert result.returncode == 0, result.stdout + result.stderr
    recreated = [
        call
        for call in journey.calls()
        if call["command"][:1] == ["up"] and call["command"][-1] == "api"
    ]
    launcher = "python /opt/moonmind-journey/two_owner_journey_api.py"
    assert [_command(call) for call in recreated] == [launcher, None]
    (mount,) = [
        volume
        for overlay in recreated[0]["overrides"]
        for volume in overlay.get("services", {}).get("api", {}).get("volumes", [])
    ]
    assert mount["source"] == str(journey.repo / "tools/two_owner_journey_api.py")
    assert mount["read_only"] is True
    for mode in ("upgrade", "controller", "fresh"):
        journey.docker_calls.unlink()
        journey.run(
            **{"upgrade": mode == "upgrade", "controller": mode == "controller"}
        )
        assert "two_owner_journey_api" not in journey.docker_calls.read_text()


def test_scheduled_runs_are_read_from_inside_the_api_container(
    journey: Journey,
) -> None:
    result = journey.run(two_owners=True, lines=1)
    assert result.returncode == 0, result.stdout + result.stderr
    read = ["exec", "-T", "api", "python", "-", "mm:scheduled", "first-run"]
    assert sum(call["command"] == read for call in journey.calls()) == 3
    assert (
        journey.logs / "two-owners/state/before-upgrade-launches.json"
    ).read_text().strip() == "external Docker observation"


def test_two_owner_journey_starts_without_an_earlier_runs_volumes(
    journey: Journey,
) -> None:
    leftovers = [
        "moonmind-test-startup-unit_postgres-data",
        "moonmind-test-startup-unit-secrets",
    ]
    result = journey.run(two_owners=True, lines=1, leftover_volumes=leftovers)
    assert result.returncode == 0, result.stdout + result.stderr
    label = "label=com.docker.compose.project=moonmind-test-startup-unit"
    hosts = _host_calls(journey)
    listings = [call for call in hosts if call[:2] == ["volume", "ls"]]
    # Only this project's own volumes are ever looked at, so only they can go.
    assert listings and all(label in call for call in listings)
    assert [call for call in hosts if call[:2] == ["volume", "rm"]] == [
        ["volume", "rm", *leftovers]
    ]


def test_two_owner_journey_refuses_volumes_it_could_not_remove(
    journey: Journey,
) -> None:
    result = journey.run(
        two_owners=True, leftover_volumes=["in-use"], volumes_in_use=True
    )
    assert result.returncode != 0
    assert "in-use" in result.stderr
    assert not journey.docker_calls.exists() or not journey.startups()


@pytest.mark.parametrize("mode", ["fresh", "upgrade", "controller", "two-owners"])
def test_every_named_volume_belongs_to_the_disposable_project(
    journey: Journey, mode: str
) -> None:
    compose = (SCRIPT.parents[1] / "docker-compose.yaml").read_text()
    named = set(re.findall(r"name: \$\{(\w+_VOLUME_NAME):-", compose))
    assert "MOONMIND_RETRIEVAL_STATE_VOLUME_NAME" in named
    journey.run(
        upgrade=mode == "upgrade",
        controller=mode == "controller",
        two_owners=mode == "two-owners",
        candidate_statuses=[7],
        source_statuses=[7],
        lines=1,
    )
    environment = journey.startups()[0]["environment"]
    assert {
        name
        for name in named
        if not environment.get(name, "").startswith("moonmind-test-startup-unit-")
    } == set()
