from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from tools.select_test_suites import SuiteSelection, select_suites

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "pytest-unit-tests.yml"


def _load_workflow() -> dict:
    assert WORKFLOW_PATH.exists(), f"Missing workflow: {WORKFLOW_PATH}"
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def _workflow_triggers(workflow: dict) -> dict:
    return workflow.get("on", workflow.get(True))


def test_integration_row_diagnostics_are_redacted_before_upload() -> None:
    # Uploaded row diagnostics are readable by anyone who can read the run, so
    # each row's collector passes them through the secret redactor first.
    workflow = _load_workflow()
    for owner in ("integration-hermetic-shards", "integration-ci"):
        steps = {step["name"]: step for step in workflow["jobs"][owner]["steps"]}
        collect = steps["Collect row-owned integration report and diagnostics"]
        assert "tools/ci/redact_diagnostics.py" in collect["run"], owner


def _run_integration_collect(
    tmp_path: Path, suite: str, result: str = "failure"
) -> Path:
    import os
    import subprocess
    import shutil

    if shutil.which("timeout") is None:
        pytest.skip("the Linux CI diagnostics collector requires GNU timeout")
    steps = {
        step["name"]: step
        for step in _load_workflow()["jobs"]["integration-ci"]["steps"]
    }
    run = steps["Collect row-owned integration report and diagnostics"]["run"]
    out = tmp_path / "upload"
    script = run.replace("out=/tmp/pytest-integration-ci", f"out={out}")
    assert script != run
    script = script.replace("${{ matrix.suite }}", suite)
    script = re.sub(r"\$\{\{\s*github\.[^}]+\}\}", "test", script)
    (tmp_path / "tools" / "ci").mkdir(parents=True)
    (tmp_path / "tools" / "ci" / "redact_diagnostics.py").symlink_to(
        REPO_ROOT / "tools" / "ci" / "redact_diagnostics.py"
    )
    proc = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        check=False,
        text=True,
        capture_output=True,
        timeout=60,
        env={**os.environ, "JOURNEY_RESULT": result},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return out


def test_controller_host_collects_journal_transition_evidence(tmp_path) -> None:
    secret = "ghp_" + "a" * 36
    journal = tmp_path / "var" / "artifacts" / "journal-transition" / "proj"
    journal.mkdir(parents=True)
    (journal / "phase-1-crash.json").write_text(f'{{"stderr": "{secret}"}}')
    (journal / "logs.txt").write_text("writer exited 71\n")
    journey = tmp_path / "var" / "artifacts" / "first-run-3938" / "controller"
    journey.mkdir(parents=True)
    (journey / "journey.log").write_text("controller step failed\n")

    out = _run_integration_collect(tmp_path, "controller-host")

    collected = out / "journal-transition" / "proj"
    assert (collected / "logs.txt").read_text() == "writer exited 71\n"
    assert secret not in (collected / "phase-1-crash.json").read_text()
    assert not (out / "first-run-3938").exists()


def test_successful_journey_retains_timings_without_copying_saved_inputs(tmp_path):
    journey = tmp_path / "var/artifacts/first-run-3938/fresh"
    (journey / "state").mkdir(parents=True)
    (journey / "compose-startup-candidate-1.log").write_text("started\n")
    (journey / "resource-footprint-candidate.log").write_text("bounded footprint\n")
    (journey / "host-network-reach.json").write_text('{"observations": []}')
    (journey / "state/credentials.json").write_text('{"private": "saved input"}')
    out = _run_integration_collect(tmp_path, "fresh-journey", result="success")
    saved = out / "first-run-3938/fresh"
    assert (saved / "compose-startup-candidate-1.log").read_text() == "started\n"
    assert (saved / "resource-footprint-candidate.log").is_file()
    assert (saved / "host-network-reach.json").is_file()
    assert not (saved / "state").exists()


def test_journal_transition_evidence_stays_with_controller_host(tmp_path) -> None:
    controller_root = tmp_path / "controller"
    (controller_root / "var" / "artifacts" / "first-run-3938").mkdir(parents=True)
    controller = _run_integration_collect(controller_root, "controller-host")
    assert "missing var/artifacts/journal-transition" in (
        controller / "collection-status.txt"
    ).read_text()

    # Only the row that runs the journal transition test owns its evidence.
    browser_root = tmp_path / "browser"
    (browser_root / "var/artifacts/journal-transition/proj").mkdir(parents=True)
    journey = browser_root / "var/artifacts/first-run-3938/controller"
    journey.mkdir(parents=True)
    (journey / "journey.log").write_text("controller step failed\n")
    browser = _run_integration_collect(browser_root, "controller-journey")
    assert (browser / "first-run-3938/controller/journey.log").is_file()
    assert not (browser / "journal-transition").exists()
    assert "journal-transition" not in (browser / "collection-status.txt").read_text()


def test_required_check_always_reports_and_aggregates_every_required_owner() -> None:
    # Branch protection requires `ci-required` as the single context for the
    # selected suites (docs/Development/BackendTestSelection.md). GitHub counts
    # a skipped required job as passing, so the aggregator must always run, and
    # a required owner missing from its needs can fail without blocking merge.
    job = _load_workflow()["jobs"]["ci-required"]

    assert job["if"] == "always()"
    for dependency in (
        "select-test-suites",
        "preflight-policy",
        "backend-matrix",
        "unit-slow",
        "integration-ci",
        "integration-hermetic",
        "omnigent-exact-artifact",
        "omnigent-host-recovery",
        "omnigent-deterministic-conformance",
        "frontend-static",
        "frontend-browser",
        "run-generated-contracts",
    ):
        assert dependency in job["needs"]


def test_conformance_reads_host_recovery_evidence_under_its_own_attempt() -> None:
    # A failed-job rerun keeps a successful recovery job and its attempt-1
    # artifact. download-artifact extracts a lone pattern match straight into
    # `path`, which hid that attempt from the conformance runner, so it assumed
    # the rerun's attempt and rejected the retained receipt. Download the exact
    # artifact into a directory named for it, whatever attempt produced it.
    jobs = _load_workflow()["jobs"]
    recovery = jobs["omnigent-host-recovery"]
    uploaded = next(
        step["with"]["name"]
        for step in recovery["steps"]
        if step.get("uses", "").startswith("actions/upload-artifact@")
        and step["with"]["path"].endswith("/credential-free-recovery")
    )
    download = next(
        step
        for step in jobs["omnigent-deterministic-conformance"]["steps"]
        if step["name"] == "Download exact host owner receipts"
    )

    assert recovery["outputs"]["attempt"] == "${{ github.run_attempt }}"
    assert download["with"]["name"] == uploaded.replace(
        "github.run_attempt", "needs.omnigent-host-recovery.outputs.attempt"
    )
    assert "pattern" not in download["with"]
    assert download["with"]["path"] == (
        f"artifacts/owner-receipts/host-recovery/{download['with']['name']}"
    )
    assert download["if"] == "needs.omnigent-host-recovery.result == 'success'"


def test_shared_changed_file_helper_covers_supported_events() -> None:
    helper = REPO_ROOT / "tools" / "ci" / "compute_changed_files.sh"
    assert helper.exists()

    text = helper.read_text(encoding="utf-8")
    assert "ensure_commit_available" in text
    assert "pull_request" in text
    assert "merge_group" in text
    assert "push" in text
    assert "resolution=unknown" in text
    assert "resolution=known" in text


def test_step_timeout_wrapper_fails_fast_on_a_hung_process() -> None:
    """Disposable probe: the ``timeout`` mechanism used for the reliability
    step ceiling terminates a non-returning process quickly with
    a non-success exit instead of waiting out a production budget."""
    import shutil
    import subprocess
    import time

    if shutil.which("timeout") is None:
        pytest.skip("coreutils timeout is unavailable")
    start = time.monotonic()
    proc = subprocess.run(
        ["timeout", "2s", "sleep", "300"],
        capture_output=True,
        timeout=30,
    )
    elapsed = time.monotonic() - start
    assert proc.returncode == 124
    assert elapsed < 10


def test_pytest_timeout_fails_a_hanging_test_fast(tmp_path) -> None:
    """Disposable probe (MoonLadderStudios/MoonMind#4365 R11): the per-test
    ``--timeout`` bound used on reliability shards fails a hanging test
    with non-success instead of holding the shard."""
    import subprocess
    import sys
    import time

    probe = tmp_path / "test_hang_probe_4365.py"
    probe.write_text(
        "import time\n\ndef test_hang_forever():\n    time.sleep(300)\n",
        encoding="utf-8",
    )
    start = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", str(probe), "--timeout", "2", "-q"],
        capture_output=True,
        text=True,
        timeout=90,
    )
    elapsed = time.monotonic() - start
    combined = (proc.stdout or "") + (proc.stderr or "")
    if "unrecognized arguments: --timeout" in combined:
        pytest.skip("pytest-timeout plugin is unavailable")
    assert proc.returncode != 0
    assert elapsed < 60


def test_timeout_bounds_a_hanging_teardown_phase() -> None:
    """Disposable probe (MoonLadderStudios/MoonMind#4365 R11): a teardown
    phase that never returns (EXIT trap sleeping) is terminated by the
    ``timeout`` step wrapper with a non-success exit instead of hanging
    the shard's bounded diagnostics/cleanup."""
    import shutil
    import subprocess
    import time

    if shutil.which("timeout") is None or shutil.which("bash") is None:
        pytest.skip("coreutils timeout or bash is unavailable")
    start = time.monotonic()
    proc = subprocess.run(
        ["timeout", "5s", "bash", "-c", "cleanup(){ sleep 300; }; trap cleanup EXIT; sleep 1"],
        capture_output=True,
        timeout=60,
    )
    elapsed = time.monotonic() - start
    assert proc.returncode == 124
    assert elapsed < 30


def test_reliability_fixtures_reuse_registry_layers_without_shared_state() -> None:
    """MoonLadderStudios/MoonMind#4376: no redundant cache subsystem.

    The reliability Compose file builds no images (dependency layers are
    registry layers reused natively by ``docker compose up``) and mounts no
    mutable release state -- only the read-only Temporal dynamic config.
    """
    compose_path = REPO_ROOT / "tests" / "integration" / "reliability" / "compose.yaml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    assert set(compose["services"]) >= {"postgres", "temporal", "minio"}
    for name, service in compose["services"].items():
        assert "build" not in service, f"{name} must not build a local image"
        assert "image" in service, f"{name} must come from a registry layer"
        for volume in service.get("volumes", []):
            assert ":ro" in str(volume), f"{name} must not share mutable state: {volume}"


def _run_required_gate(tmp_path, *, outputs=None, results=None, inputs=None):
    import os
    import subprocess

    selected = select_suites(["README.md"], event_name="pull_request").as_outputs()
    selected.setdefault("backend_matrix", '{"include":[]}')
    selected.setdefault("integration_matrix", '{"suite":[]}')
    selected.setdefault("generated_contracts", "false")
    selected.update(outputs or {})
    needs = {
        name: {
            "result": (
                "success"
                if name in {"select-test-suites", "preflight-policy"}
                else "skipped"
            )
        }
        for name in _load_workflow()["jobs"]["ci-required"]["needs"]
    }
    needs["select-test-suites"]["outputs"] = selected
    for name, result in (results or {}).items():
        needs.setdefault(name, {})["result"] = result
    steps = _load_workflow()["jobs"]["ci-required"]["steps"]
    script = "\n".join(step.get("run", "") for step in steps)

    def resolve(match):
        path = match.group(1).strip().split(".")
        value = {"needs": needs, "inputs": inputs or {"verification_phase": "full"}}
        for key in path:
            value = value.get(key, "")
        return str(value)

    script = re.sub(r"\$\{\{\s*((?:needs|inputs)\.[^}]+)\}\}", resolve, script)
    return subprocess.run(
        ["bash", "-c", script],
        check=False,
        text=True,
        capture_output=True,
        env={
            **os.environ,
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
            "NEEDS_JSON": json.dumps(needs),
        },
    )


@pytest.mark.parametrize("bad_selection", ["", "TRUE", "garbage"])
def test_required_gate_rejects_invalid_selection(tmp_path, bad_selection):
    result = _run_required_gate(tmp_path, outputs={"unit_fast": bad_selection})
    assert result.returncode != 0, result.stdout


@pytest.mark.parametrize(
    "matrix", ["", "null", '{"include":[]}', '{"include":[{"suite":"unit-fast"}]}']
)
def test_required_gate_rejects_missing_selected_matrix_row(tmp_path, matrix):
    result = _run_required_gate(
        tmp_path,
        outputs={"unit_fast": "true", "backend_matrix": matrix},
        results={"backend-matrix": "success"},
    )
    assert result.returncode != 0, result.stdout


def test_required_gate_requires_both_installed_controller_rows(tmp_path):
    outputs = SuiteSelection(
        integration_controller_journey=True, integration_ci=True,
    ).as_outputs()
    assert json.loads(outputs["installed_matrix"]) == {
        "suite": ["controller-journey", "controller-host"]
    }
    for missing in ("controller-host", "controller-journey"):
        remaining = ["controller-journey", "controller-host"]
        remaining.remove(missing)
        result = _run_required_gate(
            tmp_path,
            outputs={**outputs, "installed_matrix": json.dumps({"suite": remaining})},
            results={"integration-ci": "success", "prepare-app-image": "success"},
        )
        assert "installed matrix" in result.stdout and result.returncode != 0


@pytest.mark.parametrize("result", ["failure", "cancelled", "timed_out", "skipped", ""])
def test_required_gate_rejects_missing_or_failed_selected_result(tmp_path, result):
    proc = _run_required_gate(
        tmp_path,
        outputs={
            "unit_fast": "true",
            "backend_matrix": '{"include":[{"suite":"unit-fast","job_minutes":26}]}',
        },
        results={"backend-matrix": result},
    )
    assert proc.returncode != 0, proc.stdout


def test_required_gate_accepts_only_intentional_skips(tmp_path):
    assert _run_required_gate(tmp_path).returncode == 0
    assert (
        _run_required_gate(
            tmp_path, results={"select-test-suites": "failure"}
        ).returncode
        != 0
    )


@pytest.mark.parametrize("job_minutes, accepted", [(20, True), (15, False)])
def test_required_gate_validates_temporal_completion_budget(tmp_path, job_minutes, accepted):
    result = _run_required_gate(
        tmp_path,
        outputs={
            "temporal_boundary": "true",
            "backend_matrix": json.dumps(
                {"include": [{"suite": "temporal-boundary", "job_minutes": job_minutes}]}
            ),
        },
        results={"backend-matrix": "success"},
    )
    assert (result.returncode == 0) == accepted, result.stdout + result.stderr


@pytest.mark.parametrize(
    "paths",
    [
        [],
        ["api_service/api/routers/automation.py"],
        ["tests/integration/host_update/test_journal_transition.py"],
    ],
)
def test_required_gate_accepts_complete_selected_results(tmp_path, paths):
    outputs = select_suites(paths, event_name="pull_request").as_outputs()
    results = {
        "backend-matrix": (
            "success" if json.loads(outputs["backend_matrix"])["include"] else "skipped"
        ),
        **{
            job: "success" if outputs[key] == "true" else "skipped"
            for job, key in (
                ("unit-slow", "unit_slow"),
                ("integration-hermetic", "integration_hermetic"),
                ("omnigent-host-recovery", "host_recovery"),
                ("omnigent-exact-artifact", "exact_artifact"),
                ("omnigent-deterministic-conformance", "omnigent_conformance"),
                ("frontend-static", "frontend_static"),
                ("frontend-browser", "frontend_browser_chromium"),
            )
        },
    }
    installed = any(
        outputs[key] == "true"
        for key in (
            "integration_fresh_journey",
            "integration_upgrade_journey",
            "integration_controller_journey",
        )
    )
    results["integration-ci"] = "success" if installed else "skipped"
    results["prepare-app-image"] = (
        "success"
        if installed or "true" in (outputs["exact_artifact"], outputs["host_recovery"])
        else "skipped"
    )
    proc = _run_required_gate(tmp_path, outputs=outputs, results=results)
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.parametrize(
    ("phase", "owners"),
    [
        (
            "artifact",
            {
                "omnigent-exact-artifact": "exact_artifact",
                "integration-ci": "integration_fresh_journey",
            },
        ),
        ("recovery", {"omnigent-host-recovery": "host_recovery"}),
    ],
)
def test_required_gate_qualifies_a_supplied_image_without_a_pass_through(
    tmp_path, phase, owners
):
    from tools.select_test_suites import for_phase

    outputs = for_phase(select_suites([]), phase).as_outputs()
    inputs = {
        "verification_phase": phase,
        "candidate_image": "ghcr.io/o/m@sha256:" + "a" * 64,
    }
    assert all(outputs[key] == "true" for key in owners.values())
    results = {"select-test-suites": "success", "preflight-policy": "skipped"}
    results.update({job: "success" for job in owners})

    def gate(**changes):
        return _run_required_gate(
            tmp_path, outputs=outputs, results={**results, **changes}, inputs=inputs
        )

    proc = gate()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # The supplied manifest is consumed directly; an extra producer run or a
    # missing/failed consumer is still a required failure.
    assert gate(**{"prepare-app-image": "success"}).returncode != 0
    for job in owners:
        for result in ("failure", "skipped", "cancelled"):
            assert gate(**{job: result}).returncode != 0, (job, result)


@pytest.mark.parametrize(
    "bad_matrix",
    [
        '{"suite":[]}',
        '{"suite":["hermetic","hermetic"]}',
        '{"suite":["unknown"]}',
        "garbage",
    ],
)
def test_required_gate_rejects_incomplete_or_duplicate_integration_selection(
    tmp_path, bad_matrix
):
    outputs = select_suites(
        ["tests/integration/test_example.py"], event_name="pull_request"
    ).as_outputs()
    outputs["integration_matrix"] = bad_matrix
    proc = _run_required_gate(
        tmp_path,
        outputs=outputs,
        results={"backend-matrix": "success", "integration-ci": "success"},
    )
    assert proc.returncode != 0, proc.stdout


def test_required_gate_rejects_missing_or_duplicate_reliability_partition(tmp_path):
    outputs = select_suites([], event_name="pull_request").as_outputs()
    matrix = json.loads(outputs["backend_matrix"])
    matrix["include"][-1] = matrix["include"][-2]
    outputs["backend_matrix"] = json.dumps(matrix)
    results = {
        job: "success" for job in _load_workflow()["jobs"]["ci-required"]["needs"]
    }
    assert (
        _run_required_gate(tmp_path, outputs=outputs, results=results).returncode != 0
    )


@pytest.mark.parametrize("flag", ["full_backend", "full_frontend"])
def test_required_gate_rejects_empty_full_selection(tmp_path, flag):
    assert _run_required_gate(tmp_path, outputs={flag: "true"}).returncode != 0


FRONTEND_AND_CONTRACT_OWNERS = (
    ("frontend-static", "frontend_static"),
    ("frontend-browser", "frontend_browser_chromium"),
    ("run-generated-contracts", "generated_contracts"),
)


@pytest.mark.parametrize("job, selection", FRONTEND_AND_CONTRACT_OWNERS)
@pytest.mark.parametrize("result", ["failure", "cancelled", "timed_out", "skipped", ""])
def test_required_gate_rejects_failed_selected_frontend_or_contract_owner(
    tmp_path, job, selection, result
):
    proc = _run_required_gate(
        tmp_path, outputs={selection: "true"}, results={job: result}
    )
    assert proc.returncode != 0, proc.stdout
    assert f"{job} was selected but ended with result={result}" in proc.stdout


@pytest.mark.parametrize("job, selection", FRONTEND_AND_CONTRACT_OWNERS)
def test_required_gate_rejects_unselected_or_malformed_frontend_or_contract_owner(
    tmp_path, job, selection
):
    ran_unselected = _run_required_gate(tmp_path, results={job: "success"})
    assert ran_unselected.returncode != 0, ran_unselected.stdout
    for malformed in ("", "TRUE"):
        proc = _run_required_gate(tmp_path, outputs={selection: malformed})
        assert proc.returncode != 0, proc.stdout


def test_required_gate_accepts_selected_frontend_and_contract_owners(tmp_path):
    proc = _run_required_gate(
        tmp_path,
        outputs={
            "frontend_static": "true",
            "frontend_browser_chromium": "true",
            "frontend_browser_firefox": "true",
            "generated_contracts": "true",
        },
        results={job: "success" for job, _ in FRONTEND_AND_CONTRACT_OWNERS},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    summary = (tmp_path / "summary").read_text()
    for job, _ in FRONTEND_AND_CONTRACT_OWNERS:
        assert f"| `{job}` | true | `success` |" in summary


def test_required_gate_rejects_firefox_selection_the_browser_matrix_would_skip(
    tmp_path,
):
    # The browser matrix runs only with Chromium selected, so a Firefox-only
    # selection would otherwise disappear as an intentional skip.
    proc = _run_required_gate(tmp_path, outputs={"frontend_browser_firefox": "true"})
    assert proc.returncode != 0, proc.stdout


def test_hermetic_aggregate_requires_both_successful_owners_and_actual_collection(tmp_path):
    import os
    import subprocess

    aggregate = _load_workflow()["jobs"]["integration-hermetic"]
    steps = {step["name"]: step for step in aggregate["steps"]}
    gate = steps["Require successful physical owners and collection"]
    for shards in ("success", "failure", "cancelled", "skipped", ""):
        for collection in ("success", "failure", "cancelled", "skipped", ""):
            result = subprocess.run(
                ["bash", "-c", gate["run"]], cwd=tmp_path,
                env=dict(os.environ, SHARDS=shards, COLLECTION=collection),
            )
            assert (result.returncode == 0) == (shards == collection == "success")


HEAVY_ADMISSION_OWNERS = (
    "backend-matrix",
    "integration-hermetic-shards",
    "prepare-app-image",
    "integration-ci",
    "prepare-recovery-images",
    "omnigent-host-recovery",
    "omnigent-exact-artifact",
)


def _admitted_job(
    job,
    *,
    preflight="success",
    phase="full",
    selected=True,
    cancelled=False,
    candidate_image="",
    recovery_images="",
    selector="success",
):
    """Evaluate the small Actions expression subset used by these actual jobs."""
    needs = job.get("needs", [])
    needs = [needs] if isinstance(needs, str) else needs
    results = {name: "success" for name in needs}
    results["preflight-policy"] = preflight
    results["select-test-suites"] = selector
    if candidate_image:
        results["prepare-app-image"] = "skipped"
    if recovery_images:
        results["prepare-recovery-images"] = "skipped"
    expression = job.get("if", "true")
    # Actions applies success() unless a status check overrides it.
    if not re.search(r"\b(?:always|cancelled|success|failure)\(\)", expression):
        if cancelled or any(results[name] != "success" for name in needs):
            return False

    def replace(match):
        path = match.group(0)
        if path.startswith("inputs."):
            return repr(
                {
                    "verification_phase": phase,
                    "candidate_image": candidate_image,
                    "recovery_images_artifact": recovery_images,
                }.get(path[7:], "")
            )
        owner, field = path[6:].split(".", 1)
        if field == "result":
            return repr(results.get(owner, ""))
        assert field.startswith("outputs.")
        return repr("true" if selected else "false")

    expression = re.sub(r"(?:needs|inputs)\.[A-Za-z0-9_.-]+", replace, expression)
    expression = expression.replace("cancelled()", repr(cancelled)).replace(
        "always()", "True"
    )
    expression = expression.replace("&&", " and ").replace("||", " or ")
    expression = re.sub(r"!(?!=)", " not ", expression).strip()
    return bool(eval(expression, {"__builtins__": {}}, {}))


@pytest.mark.parametrize("owner", HEAVY_ADMISSION_OWNERS)
@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", ""])
def test_selected_heavy_jobs_cannot_start_after_rejected_selector(owner, result):
    job = _load_workflow()["jobs"][owner]
    assert not _admitted_job(job, selector=result)
    assert _admitted_job(job)


@pytest.mark.parametrize("owner", HEAVY_ADMISSION_OWNERS)
def test_heavy_admission_preserves_selection_and_cancellation(owner):
    job = _load_workflow()["jobs"][owner]
    assert not _admitted_job(job, selected=False)
    assert not _admitted_job(job, cancelled=True)
    assert not _admitted_job(job, selector="failure")


@pytest.mark.parametrize("phase", ["artifact", "recovery"])
@pytest.mark.parametrize(
    "owner",
    [
        "integration-ci",
        "prepare-recovery-images",
        "omnigent-host-recovery",
        "omnigent-exact-artifact",
    ],
)
def test_image_phase_intentional_source_skip_does_not_deadlock(owner, phase):
    job = _load_workflow()["jobs"][owner]
    assert _admitted_job(
        job, preflight="skipped", phase=phase, candidate_image="image@sha256:test"
    )
    for result in ("failure", "cancelled", "skipped", ""):
        assert not _admitted_job(
            job, selector=result, phase=phase, candidate_image="image@sha256:test"
        )


@pytest.mark.parametrize(
    "event",
    ["pull_request", "merge_group", "workflow_dispatch", "schedule", "workflow_call"],
)
def test_fast_policy_admission_has_no_draft_or_event_deferral(event):
    jobs = _load_workflow()["jobs"]
    selected = select_suites(
        [".github/workflows/pytest-unit-tests.yml"], event_name=event
    )
    assert selected.as_outputs()["integration_hermetic"] == "true"
    for owner in HEAVY_ADMISSION_OWNERS:
        assert _admitted_job(jobs[owner])


@pytest.mark.parametrize("preflight", ["failure", "cancelled", "skipped"])
def test_preflight_rejection_never_turns_selected_skipped_work_green(
    tmp_path, preflight
):
    selection = select_suites(
        [".github/workflows/pytest-unit-tests.yml"], event_name="pull_request"
    ).as_outputs()
    selection["generated_contracts"] = "true"
    result = _run_required_gate(
        tmp_path, outputs=selection, results={"preflight-policy": preflight}
    )
    assert result.returncode != 0
    assert "was selected but ended with result=skipped" in result.stdout


FAST_POLICY_STEPS = (
    "Verify workflow terminology guardrails",
    "Audit status token domains",
    "Reject task-specific GitHub workflow names",
)


def test_fast_policy_guards_cannot_swallow_failures():
    # AGENTS.md: required checks are never weakened to hide defects. A policy
    # guard marked continue-on-error would report its violation and still pass.
    steps = _load_workflow()["jobs"]["select-test-suites"]["steps"]
    for name in FAST_POLICY_STEPS:
        step = next(step for step in steps if step.get("name") == name)
        assert not step.get("continue-on-error", False), name


def test_selector_fast_policy_executes_real_rejection_before_admission(tmp_path):
    import shutil
    import subprocess

    steps = _load_workflow()["jobs"]["select-test-suites"]["steps"]
    guard = next(step for step in steps if step.get("name") == FAST_POLICY_STEPS[0])
    for path in (
        "tools/verify_workflow_terminology.py",
        "tests/unit/api/test_executions_temporal.py",
        "tests/unit/api/contract/test_temporal_execution_api.py",
    ):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / path, target)
    clean = subprocess.run(
        ["bash", "-c", guard["run"]], cwd=tmp_path, capture_output=True, text=True
    )
    assert clean.returncode == 0, clean.stdout + clean.stderr
    bad = tmp_path / "tests/unit/invalid_workflow.py"
    bad.write_text("workflow_type = " + repr("MoonMind." + "Run") + "\n")
    rejected = subprocess.run(
        ["bash", "-c", guard["run"]], cwd=tmp_path, capture_output=True, text=True
    )
    assert rejected.returncode != 0
    assert "legacy-user-workflow-type" in rejected.stdout


@pytest.mark.parametrize(
    "phase,admitted",
    [
        ("", True),
        ("full", True),
        ("source", True),
        ("artifact", False),
        ("recovery", False),
    ],
)
def test_selector_fast_policy_preserves_image_phase_exclusions(phase, admitted):
    steps = _load_workflow()["jobs"]["select-test-suites"]["steps"]
    for step in steps:
        if step.get("name") in FAST_POLICY_STEPS:
            assert _admitted_job(step, phase=phase) is admitted


@pytest.mark.parametrize("preflight", ["failure", "cancelled", "skipped", ""])
def test_late_ownership_failure_blocks_merge_after_successful_selected_work(
    tmp_path, preflight
):
    selection = select_suites(
        [".github/workflows/pytest-unit-tests.yml"], event_name="pull_request"
    ).as_outputs()
    selection["generated_contracts"] = "true"
    results = {
        name: "success" for name in _load_workflow()["jobs"]["ci-required"]["needs"]
    }
    results["preflight-policy"] = preflight
    result = _run_required_gate(tmp_path, outputs=selection, results=results)
    assert result.returncode != 0
    assert "preflight-policy is always required but ended with result=" in result.stdout


def test_pull_request_body_edits_cannot_replace_the_required_result():
    types = _workflow_triggers(_load_workflow())["pull_request"]["types"]
    # `edited` also fires for title/body edits, whose skipped jobs would replace
    # the head's real ci-required result (a92912001).
    assert "edited" not in types
