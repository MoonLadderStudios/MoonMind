"""The single-user Compose journey cannot report failure as a pass (#4356)."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from tools import single_user_journey_checks as journey

ROOT = Path(__file__).resolve().parents[3]


class _Execution:
    def __init__(self, statuses: list[dict[str, Any]]) -> None:
        self.statuses = statuses
        self.reads = 0
        self.preset: dict[str, Any] = {}
        self.preset_expansion: dict[str, Any] = {}
        self.preset_expansions: list[Any] = []
        self.submissions: list[Any] = []
        self.agent_profiles = [
            [
                {
                    "profileId": "managed-default",
                    "state": "active",
                    "defaultForRuntime": True,
                    "activeVersion": 1,
                    "versions": [{"version": 1, "validationResult": {"ready": True}}],
                }
            ]
        ]
        self.agent_profile_reads = 0
        self.submission_profile_reads: list[int] = []
        self.admission_status = 201
        self.admission_replies: list[tuple[int, dict[str, Any]]] = []

    def next(self) -> dict[str, Any]:
        status = self.statuses[min(self.reads, len(self.statuses) - 1)]
        self.reads += 1
        return {"workflowId": "mm:journey", "runId": "run-1", **status}


@pytest.fixture
def api_server():
    execution = _Execution([])

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def _send(self, status: int, body: Any) -> None:
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            if self.path == "/api/omnigent/agent-profiles":
                index = min(
                    execution.agent_profile_reads, len(execution.agent_profiles) - 1
                )
                execution.agent_profile_reads += 1
                self._send(200, execution.agent_profiles[index])
            elif self.path.startswith("/api/executions/"):
                self._send(200, execution.next())
            elif self.path.startswith("/api/presets/"):
                self._send(200, execution.preset)
            elif self.path == "/api/ui/info":
                self._send(
                    200,
                    {"dashboardConfig": {"system": {"defaultRepository": "o/r"}}},
                )
            else:
                self._send(200, {"sections": ["ok"]})

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path.endswith("/cancel"):
                self._send(202, execution.next())
            elif self.path == "/api/executions":
                execution.submissions.append(json.loads(body))
                execution.submission_profile_reads.append(execution.agent_profile_reads)
                if execution.admission_replies:
                    status, reply = execution.admission_replies.pop(0)
                    self._send(status, reply)
                    return
                if execution.admission_status == 201:
                    self._send(201, {"workflowId": "mm:journey", "runId": "run-1"})
                else:
                    self._send(
                        execution.admission_status, {"detail": "admission refused"}
                    )
            elif self.path.startswith("/api/presets/") and self.path.endswith(":expand"):
                execution.preset_expansions.append(
                    {"path": self.path, "body": json.loads(body)}
                )
                self._send(200, execution.preset_expansion)
            else:
                self._send(201, {})

        def do_PATCH(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self._send(200, {})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", execution
    finally:
        server.shutdown()


def test_execution_failure_before_cancellation_fails_populate(
    api_server, tmp_path, capsys
):
    base, execution = api_server
    execution.statuses = [
        {"status": "queued"},
        {"status": "failed", "closeStatus": "failed", "summary": "no adapter"},
    ]

    code = journey.main(
        [
            "populate",
            "--api-base",
            base,
            "--state-file",
            str(tmp_path / "state.json"),
            "--timeout",
            "20",
        ]
    )

    assert code == 1
    assert "closed before cancellation" in capsys.readouterr().err


def test_populate_submits_the_workflow_create_task_envelope(api_server, tmp_path):
    """MoonLadderStudios/MoonMind#3935: the raw UserWorkflow branch rejects an
    Omnigent default, so the journey submits the envelope that persists the
    execution plan, leaving runtime and profiles to the deployment defaults."""

    base, execution = api_server
    execution.statuses = [
        {"status": "failed", "closeStatus": "failed", "summary": "stop here"},
    ]

    journey.main(
        [
            "populate",
            "--api-base",
            base,
            "--state-file",
            str(tmp_path / "state.json"),
            "--label",
            "fresh",
            "--timeout",
            "20",
        ]
    )

    assert len(execution.submissions) == 2
    first, redelivered = execution.submissions
    assert redelivered == first
    assert first["type"] == "task"
    assert "workflowType" not in first and "initialParameters" not in first
    payload = first["payload"]
    # A clean install has no repository connection to route a repository
    # through, so the candidate journey saves scratch results.
    assert "repository" not in payload
    assert payload["publishMode"] == "none"
    assert payload["task"]["title"] == "single-user journey fresh"
    assert payload["task"]["instructions"]
    assert payload["schedule"]["mode"] == "once"
    assert payload["schedule"]["scheduledFor"]
    assert payload["idempotencyKey"].startswith("single-user-journey-fresh-")
    selections = json.dumps(payload)
    for selection in ("targetRuntime", "agentProfile", "providerProfile"):
        assert selection not in selections


def test_populate_waits_for_default_active_version_readiness(
    api_server, tmp_path, monkeypatch
):
    base, execution = api_server
    ready = execution.agent_profiles[0]
    pending = json.loads(json.dumps(ready))
    # A ready historical version cannot establish the active version's readiness.
    pending[0]["activeVersion"] = 2
    pending[0]["versions"].append({"version": 2, "validationResult": {"ready": False}})
    execution.agent_profiles = [[], pending, ready]
    execution.statuses = [{"status": "failed", "summary": "stop after admission"}]
    monkeypatch.setattr(journey.time, "sleep", lambda _seconds: None)

    code = journey.main(
        [
            "populate",
            "--api-base",
            base,
            "--state-file",
            str(tmp_path / "state.json"),
            "--timeout",
            "20",
        ]
    )

    assert code == 1  # The admitted workflow failure still fails the journey.
    assert execution.submission_profile_reads == [3, 3]
    assert execution.submissions[0] == execution.submissions[1]


@pytest.mark.parametrize(
    "unready",
    [
        {"defaultForRuntime": False},
        {"state": "draft"},
        {"activeVersion": None},
        {"versions": [{"version": 1}]},
    ],
)
def test_populate_fails_without_a_ready_default_and_never_submits(
    api_server, tmp_path, monkeypatch, capsys, unready
):
    base, execution = api_server
    execution.agent_profiles[0][0].update(unready)
    execution.statuses = [{"status": "failed", "summary": "must not be submitted"}]
    clock = [0.0]
    monkeypatch.setattr(journey.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        journey.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )

    code = journey.main(
        [
            "populate",
            "--api-base",
            base,
            "--state-file",
            str(tmp_path / "state.json"),
            "--timeout",
            "5",
        ]
    )

    assert code == 1
    assert execution.submissions == []
    assert "default Agent Profile did not become ready" in capsys.readouterr().err


def test_populate_still_fails_on_admission_rejection(api_server, tmp_path, capsys):
    base, execution = api_server
    execution.admission_status = 409

    code = journey.main(
        ["populate", "--api-base", base, "--state-file", str(tmp_path / "state.json")]
    )

    assert code == 1
    assert len(execution.submissions) == 1
    assert "HTTP 409" in capsys.readouterr().err


def test_populate_waits_for_provider_bootstrap_using_identical_submission(
    api_server, tmp_path, monkeypatch, capsys
):
    base, execution = api_server
    execution.admission_replies = [
        (
            409,
            {
                "detail": "no launch-ready Provider Profile matches the default Omnigent Agent Profile"
            },
        ),
        (201, {"workflowId": "mm:journey", "runId": "run-1"}),
    ]
    execution.statuses = [{"status": "failed", "summary": "stop after admission"}]
    monkeypatch.setattr(journey.time, "sleep", lambda _seconds: None)
    earliest_start = datetime.now(timezone.utc) + timedelta(seconds=15)

    code = journey.main(
        [
            "populate",
            "--api-base",
            base,
            "--state-file",
            str(tmp_path / "state.json"),
            "--timeout",
            "5",
            "--defer-seconds",
            "10",
        ]
    )

    assert code == 1  # Admitted workflow failures must still fail the journey.
    assert len(execution.submissions) == 3  # Refusal, creation, lost-ack redelivery.
    assert all(body == execution.submissions[0] for body in execution.submissions)
    assert (
        datetime.fromisoformat(
            execution.submissions[0]["payload"]["schedule"]["scheduledFor"]
        )
        >= earliest_start
    )
    assert "closed before cancellation" in capsys.readouterr().err


def test_populate_provider_bootstrap_timeout_still_fails(
    api_server, tmp_path, monkeypatch, capsys
):
    base, execution = api_server
    pending = (
        409,
        {
            "detail": "no launch-ready Provider Profile matches the default Omnigent Agent Profile"
        },
    )
    execution.admission_replies = [pending] * 10
    clock = [0.0]
    monkeypatch.setattr(journey.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        journey.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )

    code = journey.main(
        [
            "populate",
            "--api-base",
            base,
            "--state-file",
            str(tmp_path / "state.json"),
            "--timeout",
            "5",
        ]
    )

    assert code == 1
    assert clock[0] == 5
    assert len(execution.submissions) == 2
    assert execution.submissions[0] == execution.submissions[1]
    assert "Provider Profile did not become ready" in capsys.readouterr().err


def test_pre_upgrade_populate_saves_work_the_old_release_accepts(api_server, tmp_path):
    """The upgrade journey saves work on the release it upgrades from, so it
    submits that release's own UserWorkflow request, not the candidate's."""

    base, execution = api_server
    execution.statuses = [
        {"status": "failed", "closeStatus": "failed", "summary": "stop here"},
    ]

    journey.main(
        [
            "populate",
            "--api-base",
            base,
            "--state-file",
            str(tmp_path / "state.json"),
            "--label",
            "before-upgrade",
            "--timeout",
            "20",
            "--pre-upgrade-release",
        ]
    )

    first = execution.submissions[0]
    assert first["workflowType"] == "MoonMind.UserWorkflow"
    assert first["title"] == "single-user journey before-upgrade"
    parameters = first["initialParameters"]
    assert parameters["repository"] == "o/r"
    assert parameters["publishMode"] == "none"
    assert parameters["instructions"]
    assert first["schedule"]["mode"] == "once"
    assert first["idempotencyKey"].startswith("single-user-journey-before-upgrade-")
    assert "type" not in first and "payload" not in first
    assert execution.agent_profile_reads == 0


FUTURE = "2999-01-01T00:00:00+00:00"


def _dashboard_canceled_state(state_file, **overrides):
    execution = {
        "workflowId": "mm:journey",
        "cancel": True,
        "scheduledFor": FUTURE,
        "cancelRequestedAt": "2026-01-01T00:00:00+00:00",
        **overrides,
    }
    state_file.write_text(json.dumps({"executions": [execution]}))


def _canceled(base, state_file):
    return journey.main(
        [
            "canceled",
            "--api-base",
            base,
            "--state-file",
            str(state_file),
            "--timeout",
            "20",
        ]
    )


def test_dashboard_cancel_that_fails_instead_fails_canceled(api_server, tmp_path):
    base, execution = api_server
    execution.statuses = [
        {"status": "running"},
        {"status": "failed", "closeStatus": "failed"},
    ]
    state_file = tmp_path / "state.json"
    _dashboard_canceled_state(state_file)

    assert _canceled(base, state_file) == 1


def test_dashboard_canceled_execution_passes_canceled(api_server, tmp_path):
    base, execution = api_server
    execution.statuses = [
        {"status": "running"},
        {"status": "canceled", "closeStatus": "canceled"},
    ]
    state_file = tmp_path / "state.json"
    _dashboard_canceled_state(state_file)

    assert _canceled(base, state_file) == 0
    assert json.loads(state_file.read_text())["executions"][0]["canceled"] is True


def test_canceled_without_a_dashboard_cancel_fails(api_server, tmp_path, capsys):
    """Work canceled some other way does not prove the dashboard action."""
    base, execution = api_server
    execution.statuses = [{"status": "canceled", "closeStatus": "canceled"}]
    state_file = tmp_path / "state.json"
    _dashboard_canceled_state(state_file, cancelRequestedAt=None)

    assert _canceled(base, state_file) == 1
    assert "not canceled through the dashboard" in capsys.readouterr().err


def test_canceled_with_nothing_recorded_fails(api_server, tmp_path):
    base, _ = api_server
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"executions": []}))

    assert _canceled(base, state_file) == 1


def test_dashboard_cancel_after_the_deferred_start_fails(api_server, tmp_path):
    """Canceling work that may already have run would not prove cancellation."""
    base, execution = api_server
    execution.statuses = [{"status": "canceled", "closeStatus": "canceled"}]
    state_file = tmp_path / "state.json"
    _dashboard_canceled_state(
        state_file,
        scheduledFor="2026-01-01T00:00:00+00:00",
        cancelRequestedAt="2026-01-01T00:00:05+00:00",
    )

    assert _canceled(base, state_file) == 1


def test_preset_read_back_requires_the_saved_version(api_server, tmp_path):
    base, execution = api_server
    saved = {
        "slug": "journey-preset",
        "title": "single-user journey preset",
        "presetDigest": "sha256:saved",
        "steps": [{"instructions": "Say hello."}],
    }
    api = journey.Api(base)
    state = {
        "preset": journey.preset_identity(saved),
        "presetApplication": {
            "inputs": {}, "instructions": ["Say hello."], "stepIds": ["step-1"]
        },
    }
    execution.preset_expansion = {
        "steps": [{"id": "step-1", "instructions": "Say hello."}],
        "appliedTemplate": {
            "slug": saved["slug"],
            "presetDigest": saved["presetDigest"],
            "inputs": {},
            "stepIds": ["step-1"],
        },
    }

    execution.preset = dict(saved)
    journey.verify_preset(api, state)

    execution.preset = {**saved, "presetDigest": "sha256:changed"}
    with pytest.raises(journey.JourneyFailure, match="preset journey-preset changed"):
        journey.verify_preset(api, state)


def _preset_with_explicit_input(execution):
    execution.preset = {
        "slug": "instance-journey-preset",
        "title": "Operator custom preset",
        "presetDigest": "sha256:custom",
        "inputs": [
            {
                "name": "audience",
                "label": "Audience",
                "type": "text",
                "required": True,
                "default": "default audience",
            }
        ],
        "steps": [{"instructions": "Write for {{ inputs.audience }}."}],
    }
    execution.preset_expansion = {
        "steps": [{"id": "step-1", "instructions": "Write for operator choice."}],
        "appliedTemplate": {
            "slug": "instance-journey-preset",
            "presetDigest": "sha256:custom",
            "inputs": {"audience": "operator choice"},
            "stepIds": ["step-1"],
        },
    }
    return {
        "preset": journey.preset_identity(execution.preset),
        "presetApplication": {
            "inputs": {"audience": "operator choice"},
            "instructions": ["Write for operator choice."],
            "stepIds": ["step-1"],
        },
    }


def test_preset_read_back_preserves_input_contract(api_server):
    base, execution = api_server
    state = _preset_with_explicit_input(execution)
    execution.preset["inputs"] = [{**execution.preset["inputs"][0], "default": "lost"}]

    with pytest.raises(journey.JourneyFailure, match="preset .* changed"):
        journey.verify_preset(journey.Api(base), state)


def test_preset_expands_saved_explicit_input_without_person_scope(api_server):
    base, execution = api_server
    state = _preset_with_explicit_input(execution)

    journey.verify_preset(journey.Api(base), state)

    assert execution.preset_expansions == [
        {
            "path": "/api/presets/instance-journey-preset:expand",
            "body": {"inputs": {"audience": "operator choice"}},
        }
    ]


@pytest.mark.parametrize("mismatch", ["inputs", "instructions", "slug", "presetDigest"])
def test_preset_expansion_never_accepts_lost_explicit_inputs(api_server, mismatch):
    base, execution = api_server
    state = _preset_with_explicit_input(execution)
    if mismatch == "instructions":
        execution.preset_expansion["steps"] = [
            {"instructions": "Write for default audience."}
        ]
    else:
        execution.preset_expansion["appliedTemplate"][mismatch] = (
            {} if mismatch == "inputs" else "wrong"
        )

    with pytest.raises(journey.JourneyFailure, match="preset .* expansion changed"):
        journey.verify_preset(journey.Api(base), state)


def _conversion(tmp_path, log_text):
    api_log = tmp_path / "api.log"
    api_log.write_text(log_text)
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({}))
    code = journey.main(
        [
            "conversion",
            "--api-base",
            "http://127.0.0.1:9",
            "--state-file",
            str(state_file),
            "--api-log",
            str(api_log),
        ]
    )
    return code, json.loads(state_file.read_text())


def test_published_account_era_conversion_passes(tmp_path):
    code, state = _conversion(
        tmp_path,
        "api-1 | INFO Single-user guarded upgrade published (eligible_conversion)\n",
    )

    assert code == 0
    assert state["conversion"] == {
        "outcome": "published",
        "disposition": "eligible_conversion",
    }


def test_account_era_source_that_converts_as_fresh_fails(tmp_path):
    code, _ = _conversion(
        tmp_path, "Single-user guarded upgrade published (fresh_init)\n"
    )

    assert code == 1


def test_missing_transform_coverage_fails_populated_upgrade(tmp_path, capsys):
    code, state = _conversion(
        tmp_path,
        "Single-user guarded upgrade blocked (missing_transform_coverage: "
        "retained subsystems lack registered transforms: schedules,temporal); "
        "preserving source data, serving release, and operator access without "
        "conversion-side mutation.\n",
    )

    assert code == 1
    assert state["conversion"] == {
        "outcome": "blocked",
        "reason": "missing_transform_coverage",
        "pendingSubsystems": ["schedules", "temporal"],
    }
    assert "NOT published" in capsys.readouterr().err


@pytest.mark.parametrize(
    "line",
    [
        (
            "Single-user guarded upgrade blocked (multi_person: retained data is "
            "attributable to more than one person); preserving ..."
        ),
        (
            "Single-user guarded upgrade blocked (unowned_rows: unowned retained "
            "rows lack deployment-owned evidence); preserving ..."
        ),
        "Single-user guarded upgrade deferred: StaleAttributionError",
        "Application startup events completed.",
    ],
)
def test_refused_deferred_or_unobserved_conversion_fails(tmp_path, line):
    code, _ = _conversion(tmp_path, line + "\n")

    assert code == 1


def test_latest_startup_outcome_wins(tmp_path):
    """An API restart after a deferred attempt reports its own outcome."""
    code, state = _conversion(
        tmp_path,
        "Single-user guarded upgrade deferred: OperationalError\n"
        "Single-user guarded upgrade published (eligible_conversion)\n",
    )

    assert code == 0
    assert state["conversion"]["outcome"] == "published"


class _ComposeRunner:
    """Answer the deployment controller's own Compose commands."""

    def __init__(self, reported: Any, *, api_state: str = "running") -> None:
        self.reported = reported
        self.api_state = api_state
        self.calls: list[tuple[str, ...]] = []

    def run(self, args, timeout_seconds):
        self.calls.append(tuple(args))
        if "ps" in args:
            row = {"Service": "api", "State": self.api_state, "Health": "healthy"}
            return {"exit": 0, "stdout": json.dumps(row), "output": ""}
        line = "MOONMIND_SINGLE_USER_CONVERSION=" + json.dumps(self.reported)
        return {"exit": 0, "stdout": line + "\n", "output": line}


def _controller_conversion(tmp_path, monkeypatch, runner, expect):
    """Run the phase through the repository's real deploy/controller code."""

    monkeypatch.syspath_prepend(str(ROOT / "deploy/controller"))
    import server as controller

    monkeypatch.setattr(controller.engine, "subprocess_runner", lambda: runner)
    state_file = tmp_path / "state.json"
    code = journey.main(
        [
            "controller_conversion",
            "--api-base",
            "http://127.0.0.1:9",
            "--state-file",
            str(state_file),
            "--repo",
            str(ROOT),
            "--project",
            "moonmind-test-journey",
            "--compose-file",
            str(ROOT / "docker-compose.yaml"),
            "--expect",
            expect,
            "--timeout",
            "0",
        ]
    )
    return code, json.loads(state_file.read_text())


@pytest.mark.parametrize("disposition", ["fresh_init", "eligible_conversion"])
def test_controller_conversion_check_must_report_the_expected_publish(
    tmp_path, monkeypatch, disposition
):
    runner = _ComposeRunner(
        {
            "published": True,
            "disposition": disposition,
            "reasonCode": "",
            "personCount": 1,
        }
    )

    code, state = _controller_conversion(tmp_path, monkeypatch, runner, disposition)

    assert code == 0
    assert state["controllerConversion"] == {
        "name": "single-user-conversion",
        "status": "passed",
        "detail": f"{disposition} published",
    }
    exec_call = next(call for call in runner.calls if "exec" in call)
    assert exec_call[:4] == (
        "docker",
        "compose",
        "--project-name",
        "moonmind-test-journey",
    )
    assert exec_call[exec_call.index("exec") :][:4] == ("exec", "-T", "api", "python")


@pytest.mark.parametrize(
    ("reported", "api_state", "expect"),
    [
        (
            {
                "published": False,
                "disposition": "refused",
                "reasonCode": "multi_person",
            },
            "running",
            "eligible_conversion",
        ),
        ({"deferred": True, "reason": "OperationalError"}, "running", "fresh_init"),
        (None, "running", "fresh_init"),
        (
            {"published": True, "disposition": "fresh_init"},
            "running",
            "eligible_conversion",
        ),
        ({"published": True, "disposition": "fresh_init"}, "exited", "fresh_init"),
    ],
)
def test_controller_conversion_refused_unknown_or_unexpected_fails(
    tmp_path, monkeypatch, reported, api_state, expect
):
    runner = _ComposeRunner(reported, api_state=api_state)

    code, state = _controller_conversion(tmp_path, monkeypatch, runner, expect)

    assert code == 1
    assert state["controllerConversion"]["status"] != "passed" or (
        state["controllerConversion"]["detail"] != f"{expect} published"
    )


def test_api_bypasses_egress_proxy_for_loopback(api_server, tmp_path, monkeypatch):
    """The disposable journey always targets the local stack directly.

    Container-job environments export an egress proxy; routing loopback
    journey traffic through it can only fail. The journey helper must not
    honor proxy variables for its own API base.
    """
    base, _ = api_server
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9/")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9/")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9/")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9/")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    info = journey.Api(base).json("GET", "/api/ui/info")
    assert info["dashboardConfig"]["system"]["defaultRepository"] == "o/r"


STACK_PATH = "/api/v1/operations/deployment/stacks/moonmind"
REPOSITORY = "ghcr.io/moonladderstudios/moonmind"


class _Operations:
    """Settings Operations and execution reads for the controller journey."""

    def __init__(self) -> None:
        self.update_status = 503
        self.update_response: dict[str, Any] = {
            "detail": {
                "code": "deployment_controller_not_installed",
                "message": "The standalone deployment controller is not installed.",
                "repairCommand": "./tools/update-moonmind.sh",
            }
        }
        self.execution: dict[str, Any] = {
            "workflowId": "mm:legacy",
            "status": "canceled",
        }
        self.controller: dict[str, Any] = {
            "installed": False,
            "reachable": False,
            "message": "Run the host update command (./tools/update-moonmind.sh).",
        }
        self.actions: list[dict[str, Any]] = []
        self.requests: list[tuple[str, str]] = []

    def stack(self) -> dict[str, Any]:
        return {
            "stack": "moonmind",
            "controller": self.controller,
            "recentActions": self.actions,
        }


def _history_row(status: str = "CANCELED") -> dict[str, Any]:
    return {
        "id": "depupd_run1",
        "owner": "workflow",
        "status": status,
        "requestedImage": f"{REPOSITORY}:journey-history",
        "runDetailUrl": "/workflows/mm:legacy",
        "operationId": None,
    }


def _controller_row(**overrides: Any) -> dict[str, Any]:
    return {
        "id": "ctl-ui-1",
        "owner": "controller",
        "operationId": "ui-1",
        "status": "FAILED",
        "requestedImage": f"{REPOSITORY}:journey-controller",
        "installedImage": None,
        "errorSummary": "attempt 1: staging failed (latest attempt 6: staging failed)",
        "attempts": [{"attempt": 1, "error": "staging failed", "at": None}],
        "attemptGroup": 2,
        "retryAllowed": True,
        "runDetailUrl": None,
        **overrides,
    }


@pytest.fixture
def operations_api():
    operations = _Operations()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def _send(self, status: int, body: Any) -> None:
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            operations.requests.append(("GET", self.path))
            if self.path == STACK_PATH:
                self._send(200, operations.stack())
            elif self.path.startswith("/api/v1/operations/deployment/image-targets"):
                self._send(200, {"repositories": [{"repository": REPOSITORY}]})
            elif self.path.startswith("/api/executions/"):
                self._send(200, operations.execution)
            else:
                self._send(404, {})

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            operations.requests.append(("POST", self.path))
            if self.path == "/api/v1/operations/deployment/update":
                self._send(operations.update_status, operations.update_response)
            elif self.path.endswith("/cancel"):
                self._send(202, operations.execution)
            else:
                self._send(404, {})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", operations
    finally:
        server.shutdown()


def _phase(phase, base, state_file):
    return journey.main(
        [phase, "--api-base", base, "--state-file", str(state_file), "--timeout", "5"]
    )


def test_controller_absent_refuses_the_dashboard_update_with_the_repair_route(
    operations_api, tmp_path
):
    base, operations = operations_api
    operations.actions = [_history_row()]
    state_file = tmp_path / "state.json"

    assert _phase("controller_absent", base, state_file) == 0
    state = json.loads(state_file.read_text())
    # Pre-existing workflow-backed history stays readable and is recorded.
    assert state["workflowHistory"] == ["/workflows/mm:legacy"]
    assert state["controller"]["repository"] == REPOSITORY
    assert not any(path.endswith("/cancel") for _, path in operations.requests)


def test_controller_absent_update_accepted_by_a_workflow_fails(
    operations_api, tmp_path, capsys
):
    base, operations = operations_api
    operations.update_status = 202
    operations.update_response = {
        "deploymentUpdateRunId": "depupd_run1",
        "workflowId": "mm:legacy",
        "owner": "workflow",
        "status": "QUEUED",
    }
    state_file = tmp_path / "state.json"

    assert _phase("controller_absent", base, state_file) == 1
    assert "workflow" in capsys.readouterr().err


def test_controller_absent_without_the_repair_route_fails(
    operations_api, tmp_path, capsys
):
    base, operations = operations_api
    operations.update_response = {
        "detail": {"code": "deployment_controller_unavailable", "message": "down"}
    }
    state_file = tmp_path / "state.json"

    assert _phase("controller_absent", base, state_file) == 1
    assert "repair route" in capsys.readouterr().err


def test_controller_absent_when_a_controller_is_installed_fails(
    operations_api, tmp_path, capsys
):
    base, operations = operations_api
    operations.controller = {"installed": True, "reachable": True}
    state_file = tmp_path / "state.json"

    assert _phase("controller_absent", base, state_file) == 1
    assert "already installed" in capsys.readouterr().err


def _dashboard_controller_state(state_file, **controller: Any) -> None:
    state_file.write_text(
        json.dumps(
            {
                "workflowHistory": ["/workflows/mm:legacy"],
                "controller": {
                    "repository": REPOSITORY,
                    "reference": "journey-controller",
                    "operationId": "ui-1",
                    "reloadedOperationId": "ui-1",
                    "dashboardSubmissions": 1,
                    "submission": {
                        "owner": "controller",
                        "operationId": "ui-1",
                        "workflowId": None,
                        "taskId": None,
                    },
                    "retry": {
                        "owner": "controller",
                        "operationId": "ui-1",
                        "workflowId": None,
                        "taskId": None,
                    },
                    **controller,
                },
            }
        )
    )


def _installed(operations, *actions):
    operations.controller = {"installed": True, "reachable": True}
    operations.actions = list(actions)


def test_controller_journey_with_one_owner_and_the_first_failure_passes(
    operations_api, tmp_path
):
    base, operations = operations_api
    _installed(operations, _controller_row(), _history_row())
    state_file = tmp_path / "state.json"
    _dashboard_controller_state(state_file)

    assert _phase("controller", base, state_file) == 0


def test_second_controller_operation_is_a_second_mutation_owner(
    operations_api, tmp_path, capsys
):
    base, operations = operations_api
    _installed(
        operations,
        _controller_row(operationId="ui-2", id="ctl-ui-2"),
        _controller_row(),
        _history_row(),
    )
    state_file = tmp_path / "state.json"
    _dashboard_controller_state(state_file)

    assert _phase("controller", base, state_file) == 1
    assert "one mutation owner" in capsys.readouterr().err


def test_retry_that_lost_the_first_failure_fails(operations_api, tmp_path, capsys):
    base, operations = operations_api
    _installed(
        operations,
        _controller_row(errorSummary="attempt 4: staging failed"),
        _history_row(),
    )
    state_file = tmp_path / "state.json"
    _dashboard_controller_state(state_file)

    assert _phase("controller", base, state_file) == 1
    assert "first failure" in capsys.readouterr().err


def test_retry_without_a_fresh_attempt_group_fails(operations_api, tmp_path):
    base, operations = operations_api
    _installed(operations, _controller_row(attemptGroup=1), _history_row())
    state_file = tmp_path / "state.json"
    _dashboard_controller_state(state_file)

    assert _phase("controller", base, state_file) == 1


def test_controller_submission_that_created_a_workflow_fails(
    operations_api, tmp_path, capsys
):
    base, operations = operations_api
    _installed(operations, _controller_row(), _history_row())
    state_file = tmp_path / "state.json"
    _dashboard_controller_state(
        state_file,
        submission={
            "owner": "controller",
            "operationId": "ui-1",
            "workflowId": "mm:revived",
            "taskId": "mm:revived",
        },
    )

    assert _phase("controller", base, state_file) == 1
    assert "workflow" in capsys.readouterr().err


def test_new_workflow_backed_update_after_the_controller_fails(
    operations_api, tmp_path, capsys
):
    base, operations = operations_api
    revived = {
        **_history_row("RUNNING"),
        "id": "depupd_run2",
        "runDetailUrl": "/workflows/mm:new",
    }
    _installed(operations, _controller_row(), revived, _history_row())
    state_file = tmp_path / "state.json"
    _dashboard_controller_state(state_file)

    assert _phase("controller", base, state_file) == 1
    assert "workflow-backed" in capsys.readouterr().err


def test_reload_that_did_not_reconnect_fails(operations_api, tmp_path, capsys):
    base, operations = operations_api
    _installed(operations, _controller_row(), _history_row())
    state_file = tmp_path / "state.json"
    _dashboard_controller_state(state_file, reloadedOperationId=None)

    assert _phase("controller", base, state_file) == 1
    assert "reload" in capsys.readouterr().err


def test_dashboard_that_submitted_again_after_reconnecting_fails(
    operations_api, tmp_path, capsys
):
    base, operations = operations_api
    _installed(operations, _controller_row(), _history_row())
    state_file = tmp_path / "state.json"
    _dashboard_controller_state(state_file, dashboardSubmissions=2)

    assert _phase("controller", base, state_file) == 1
    assert "submitted 2 updates" in capsys.readouterr().err


class _GeneratedApi:
    def __init__(self):
        import hashlib
        import io
        import tarfile

        self.marker = "first-run-generated:" + "a" * 32
        self.content = (
            f"# Generated scratch report\n\nRequest: {self.marker}\n"
            f"SHA-256: {hashlib.sha256(self.marker.encode()).hexdigest()}\n"
        ).encode()
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as tar:
            info = tarfile.TarInfo("report.md")
            info.size = len(self.content)
            tar.addfile(info, io.BytesIO(self.content))
        self.archive = archive.getvalue()
        self.compute = {
            "marker": self.marker,
            "bindingId": "binding-1",
            "sessionId": "session-1",
            "hostId": "host-1",
            "workspaceId": "workspace-1",
            "outputPath": "report.md",
            "sha256": hashlib.sha256(self.content).hexdigest(),
            "exitCode": 0,
            "workflowId": "mm:generated",
            "runId": "run-1",
            "logicalStepId": "implement",
            "executionOrdinal": 1,
        }
        self.checkpoint = {
            "boundary": "after_execution",
            "source": {
                "workflowId": "mm:generated",
                "runId": "run-1",
                "logicalStepId": "implement",
                "executionOrdinal": 1,
            },
            "workspace": {
                "archiveRef": "artifact://archive",
                "archiveDigest": "sha256:" + hashlib.sha256(self.archive).hexdigest(),
            },
        }
        self.cleanup = {
            "bindingId": "binding-1",
            "results": {
                "host": {"containerRemoved": True, "stateVolumeRemoved": True},
                "canonicalCleanup": {"status": "completed"},
            },
        }
        self.metadata = [
            ("compute", "first-run-generated-compute.json"),
            ("checkpoint", "step_execution_checkpoint"),
            ("cleanup", "generic-host-cleanup.json"),
        ]
        self.status = "completed"
        self.requests = []

    def json(self, method, path, **kwargs):
        self.requests.append((method, path, kwargs))
        if path.endswith("/artifacts"):
            return {
                "artifacts": [
                    {
                        "artifact_id": ref,
                        "status": "complete",
                        "metadata": {"name": name},
                    }
                    for ref, name in self.metadata
                ]
            }
        if path.endswith("/download"):
            return getattr(self, path.split("/")[-2])
        return {
            "workflowId": "mm:generated",
            "runId": "run-1",
            "namespace": "default",
            "status": self.status,
        }

    def request(self, method, path, **kwargs):
        self.requests.append((method, path, kwargs))
        return 200, self.archive


def test_generated_output_verifies_compute_save_and_download_separately():
    api = _GeneratedApi()
    state = {"generatedOutput": {"workflowId": "mm:generated", "marker": api.marker}}
    journey.verify_generated_output(api, state)
    saved = state["generatedOutput"]
    assert saved["bindingId"] == "binding-1"
    assert saved["archiveRef"] == "artifact://archive"
    assert saved["checkpointRef"] == "artifact://checkpoint"
    assert saved["sha256"] == api.compute["sha256"]
    assert not any(method != "GET" for method, _, _ in api.requests)


@pytest.mark.parametrize(
    "fault",
    ["failed", "compute", "checkpoint", "cleanup", "bytes", "digest", "identity"],
)
def test_generated_output_never_accepts_missing_or_failed_boundaries(fault):
    api = _GeneratedApi()
    if fault == "failed":
        api.status = "failed"
    elif fault in {"compute", "checkpoint", "cleanup"}:
        api.metadata = [(ref, name) for ref, name in api.metadata if ref != fault]
    elif fault == "bytes":
        api.archive = b"not an archive"
    elif fault == "digest":
        api.compute["sha256"] = "0" * 64
    else:
        api.checkpoint["source"]["workflowId"] = "someone-else"
    state = {"generatedOutput": {"workflowId": "mm:generated", "marker": api.marker}}
    with pytest.raises(journey.JourneyFailure):
        journey.verify_generated_output(api, state)


def test_generated_output_requires_owned_workspace_cleanup_before_final_pass(tmp_path):
    api = _GeneratedApi()
    state = {"generatedOutput": {"workflowId": "mm:generated", "marker": api.marker}}
    journey.verify_generated_output(api, state)
    receipt = tmp_path / "cleanup.json"
    receipt.write_text(
        json.dumps(
            {
                "bindingId": "other",
                "workspaceId": "workspace-1",
                "workspaceRemoved": True,
                "hostRemoved": True,
            }
        )
    )
    with pytest.raises(journey.JourneyFailure, match="cleanup"):
        journey.verify_generated_output(api, state, cleanup_receipt=receipt)
    receipt.write_text(
        json.dumps(
            {
                "bindingId": "binding-1",
                "workspaceId": "workspace-1",
                "workspaceRemoved": True,
                "hostRemoved": True,
            }
        )
    )
    journey.verify_generated_output(api, state, cleanup_receipt=receipt)
    assert state["generatedOutput"]["downloadAfterCleanup"] is True


def test_generated_receipt_redelivery_is_safe_but_conflicting_compute_is_not():
    api = _GeneratedApi()
    api.metadata.append(("compute", "first-run-generated-compute.json"))
    state = {"generatedOutput": {"workflowId": "mm:generated", "marker": api.marker}}
    journey.verify_generated_output(api, state)
    api.other_compute = {**api.compute, "sessionId": "unexpected-second-session"}
    api.metadata.append(("other_compute", "first-run-generated-compute.json"))
    with pytest.raises(journey.JourneyFailure, match="consistent"):
        journey.verify_generated_output(api, state)


def test_generate_submits_immediate_scratch_defaults_and_redelivers_same_request(
    monkeypatch,
):
    from types import SimpleNamespace

    api = _GeneratedApi()
    monkeypatch.setattr(journey.uuid, "uuid4", lambda: SimpleNamespace(hex="a" * 32))
    monkeypatch.setattr(
        journey, "wait_for_default_agent_profile", lambda *args, **kwargs: None
    )
    state = {}
    journey.generate_output(api, state, label="fresh", timeout=5)
    posts = [
        kwargs["body"] for method, path, kwargs in api.requests if method == "POST"
    ]
    assert len(posts) == 2 and posts[0] == posts[1]
    payload = posts[0]["payload"]
    assert payload["publishMode"] == "none"
    assert api.marker in payload["task"]["instructions"]
    assert (
        not {
            "schedule",
            "repository",
            "targetRuntime",
            "agentProfile",
            "providerProfile",
        }
        & payload.keys()
    )
    assert state["generatedOutput"]["archiveRef"] == "artifact://archive"


def test_generated_save_and_cleanup_acknowledgement_retries_accept_equivalent_evidence():
    import copy

    api = _GeneratedApi()
    api.other_checkpoint = copy.deepcopy(api.checkpoint)
    api.other_checkpoint["workspace"]["archiveRef"] = "artifact://retry-archive"
    api.other_cleanup = {"bindingId": "binding-1", "results": {}}
    api.metadata.extend(
        [
            ("other_checkpoint", "step_execution_checkpoint"),
            ("other_cleanup", "generic-host-cleanup.json"),
        ]
    )
    state = {"generatedOutput": {"workflowId": "mm:generated", "marker": api.marker}}
    journey.verify_generated_output(api, state)
    api.other_checkpoint["workspace"]["archiveDigest"] = "sha256:conflicting"
    with pytest.raises(journey.JourneyFailure, match="consistent"):
        journey.verify_generated_output(api, state)
    api.other_checkpoint = copy.deepcopy(api.checkpoint)
    api.other_cleanup["results"]["host"] = {"containerRemoved": False}
    with pytest.raises(journey.JourneyFailure, match="cleanup"):
        journey.verify_generated_output(api, state)


def test_owner_fixture_uses_distinct_runtime_without_losing_bound_launch_evidence(
    monkeypatch,
):
    """Synthetic ownership credentials must not occupy the generated provider lane."""
    from types import SimpleNamespace
    from urllib.parse import parse_qs, urlsplit
    from api_service.api.routers.provider_profiles import (
        ProviderProfileCreate,
        _activate_selected_api_key_refs,
        _normalized_create_values,
    )
    from api_service.services.provider_profile_creation_presets import (
        ProviderProfileAuthenticationMethod,
        get_provider_profile_creation_preset,
    )
    from moonmind.omnigent.bootstrap.provider_revalidation import OPENCODE_RUNTIME_ID
    from moonmind.omnigent.harness_platform.materializers import provider_config_endpoint

    class OwnerApi:
        def __init__(self, owner):
            self.owner = owner
            self.profile = None
            self.target = None

        def json(self, method, path, *, body=None, expect=()):
            if method == "GET" and path.startswith(
                "/api/v1/provider-profiles/creation-preset?"
            ):
                options = {
                    key: values[0]
                    for key, values in parse_qs(urlsplit(path).query).items()
                }
                preset = get_provider_profile_creation_preset(
                    runtime_id=options["runtime_id"],
                    provider_id=options["provider_id"],
                    authentication_method=ProviderProfileAuthenticationMethod(
                        options["authentication_method"]
                    ),
                )
                return {
                    "version": preset.version,
                    "fields": {
                        "secret_ref_roles": {
                            "value": preset.fields["secret_ref_roles"].value
                        }
                    },
                }
            if path == "/api/v1/secrets":
                return {"slug": body["slug"]}
            if path == "/api/v1/repository-connections/pat":
                return {"id": f"connection-{self.owner}"}
            if path == "/api/v1/provider-profiles":
                authored = ProviderProfileCreate.model_validate(body)
                values = _normalized_create_values(authored)
                _activate_selected_api_key_refs(body=authored, values=values)
                self.profile = SimpleNamespace(**values)
                assert self.profile.runtime_id != OPENCODE_RUNTIME_ID
                assert self.profile.enabled and self.profile.auth_state == "connected"
                assert provider_config_endpoint(self.profile)[0] is not None
                return {"profile_id": f"profile-{self.owner}"}
            if path == "/api/recurring-workflows":
                self.target = body["target"]["initialParameters"]
                return {"id": f"schedule-{self.owner}"}
            raise AssertionError(path)

    launches = {}

    def launch(api, work, *, timeout):
        runtime = api.target["task"]["runtime"]
        # The fixture still asks for the default Omnigent admission path,
        # never the native/direct path that lacks a retained Agent Profile snapshot.
        assert runtime == {"providerProfileRef": work["profileId"]}
        assert api.target["repository"]["connectionRef"] == work["connectionId"]
        assert work["privateSecret"] in api.profile.secret_refs["openai_api_key"]
        run = {
            "workflowId": f"run-{api.owner}",
            "namespace": "default",
            "temporalRunId": f"temporal-{api.owner}",
        }
        work["runs"].append(run)
        launches[run["workflowId"]] = {
            "owner": None if api.owner == "operator" else api.owner,
            "parameters": {
                "agentProfileSnapshot": {"providerProfileRef": work["profileId"]},
                "repository": api.target["repository"],
            },
        }
        return run

    monkeypatch.setattr(journey, "launch_owned_schedule", launch)
    monkeypatch.setattr(
        journey, "attach_artifact", lambda *args, **kwargs: {"artifactId": "fixture"}
    )
    monkeypatch.setattr(
        journey, "owned_work_view", lambda _api, work: {"profileId": work["profileId"]}
    )

    works = {
        name: journey.save_owned_work(OwnerApi(name), timeout=1)
        for name in ("operator", "second", "third")
    }
    state = {
        "ownedWork": works["operator"],
        "owners": {
            name: {"ownerId": name, "work": works[name]} for name in ("second", "third")
        },
    }
    journey.owned_launches(state, launches)
    assert len({work["profileId"] for work in works.values()}) == 3
    launches["run-third"]["parameters"]["agentProfileSnapshot"]["providerProfileRef"] = (
        works["second"]["profileId"]
    )
    with pytest.raises(journey.JourneyFailure, match="started with"):
        journey.owned_launches(state, launches)
