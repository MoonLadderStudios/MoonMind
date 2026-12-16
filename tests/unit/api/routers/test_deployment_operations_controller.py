"""Settings Operations against the real standalone controller endpoint.

These tests run the actual Operations router against an in-process
``deploy/controller`` server (its production threaded HTTP server, bearer
check, operation store, and reattach rules) with an execution service that
fails if Temporal is touched. Only the Compose applier is replaced.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api_service.api.routers.deployment_operations import (
    _get_temporal_execution_service,
    router,
)
from api_service.auth_providers import get_instance_access
from moonmind.security.operator_admission import OperatorAdmission
from moonmind.workflows.skills import deployment_controller as controller_client
from moonmind.workflows.skills.deployment_tools import (
    DEPLOYMENT_UPDATE_TOOL_NAME,
    DEPLOYMENT_UPDATE_TOOL_VERSION,
)
from moonmind.workflows.temporal import worker_code_identity
from tests.support.deployment_controller import (
    DEFAULT_TARGET,
    InProcessController,
    forget_controller_modules,
    install_controller_state,
    load_controller_modules,
    slow_applier,
)

SECRET = "controller-test-secret-value"
IMAGE_REPOSITORY = "ghcr.io/moonladderstudios/moonmind"


class _TemporalStopped:
    """An execution service whose every use fails like a stopped Temporal."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.execution_items: list[object] = []

    async def create_execution(self, **_kwargs: object) -> object:
        self.calls.append("create_execution")
        raise AssertionError("an update must not create a MoonMind.UserWorkflow")

    async def list_executions(self, **_kwargs: object) -> SimpleNamespace:
        if self.execution_items:
            return SimpleNamespace(items=self.execution_items)
        raise ConnectionError("Temporal is stopped")


@pytest.fixture
def controller_factory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[..., InProcessController]]:
    load_controller_modules(monkeypatch)
    started: list[InProcessController] = []
    state_dir = tmp_path / "controller-state"
    state_dir.mkdir()
    monkeypatch.setenv("MOONMIND_CONTROLLER_STATE_DIR", str(state_dir))
    monkeypatch.delenv("MOONMIND_CONTROLLER_SECRET", raising=False)
    monkeypatch.delenv("MOONMIND_CONTROLLER_SECRET_FILE", raising=False)

    def start(
        applier: Callable[[InProcessController, dict], object] | None = None,
        *,
        api_secret: str = SECRET,
    ) -> InProcessController:
        controller = InProcessController(
            state_dir,
            secret=SECRET,
            applier=applier,
            target_resolver=lambda stack: dict(DEFAULT_TARGET),
        )
        started.append(controller)
        install_controller_state(state_dir, port=controller.port, secret=api_secret)
        # The alias resolves only on the deployment network; tests use the
        # published loopback endpoint the host entrypoint also uses.
        monkeypatch.setenv("MOONMIND_CONTROLLER_URL", controller.url)
        return controller

    yield start
    for controller in started:
        controller.close()
    forget_controller_modules()


def _override_access(app: FastAPI, *, admitted: bool = True) -> None:
    access = (
        OperatorAdmission(via="loopback")
        if admitted
        else SimpleNamespace(id="retired-account", is_superuser=True)
    )
    app.dependency_overrides[get_instance_access] = lambda: access


def _client(*, admitted: bool = True) -> tuple[TestClient, _TemporalStopped]:
    app = FastAPI()
    app.include_router(router)
    _override_access(app, admitted=admitted)
    temporal = _TemporalStopped()
    app.dependency_overrides[_get_temporal_execution_service] = lambda: temporal
    return TestClient(app), temporal


def _update(reference: str = "sha256:" + "b" * 64) -> dict[str, object]:
    return {
        "stack": "moonmind",
        "image": {"repository": IMAGE_REPOSITORY, "reference": reference},
        "mode": "changed_services",
        "reason": "Operator update",
    }


def _desired(reference: str) -> str:
    separator = "@" if reference.startswith("sha256:") else ":"
    return f"{IMAGE_REPOSITORY}{separator}{reference}"


def _stack(client: TestClient) -> dict:
    response = client.get("/api/v1/operations/deployment/stacks/moonmind")
    assert response.status_code == 200, response.text
    return response.json()


# A controller predating journal transition, and one predating request
# identity: it answered a new `latest` request with the earlier success.
_OLD_CONTROLLER_HEALTH = (
    {"status": "ok"},
    {"status": "ok", "capabilities": ["active-journal-transition"]},
)


@pytest.mark.parametrize("health", _OLD_CONTROLLER_HEALTH)
def test_old_controller_is_refreshed_from_the_host_never_through_a_workflow(
    controller_factory, monkeypatch, health
):
    controller = controller_factory()
    request = controller_client._controller_request
    monkeypatch.setattr(
        controller_client,
        "_controller_request",
        lambda endpoint, **kwargs: (
            (200, health)
            if kwargs["path"] == "/v1/healthz"
            else request(endpoint, **kwargs)
        ),
    )
    # The deployment worker is no longer a prerequisite of the API path.
    monkeypatch.setattr(
        worker_code_identity,
        "probe_worker_readiness",
        lambda url: pytest.fail("the API must not probe the deployment worker"),
    )
    client, temporal = _client()

    response = client.post("/api/v1/operations/deployment/update", json=_update())

    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "deployment_controller_refresh_required"
    assert detail["repairCommand"] == "./tools/update-moonmind.sh"
    assert temporal.calls == []
    assert controller.applied == []


def test_missing_controller_returns_the_host_repair_route_without_a_workflow(
    controller_factory, monkeypatch
):
    # The fixture points the API at an empty controller state directory.
    monkeypatch.delenv("MOONMIND_CONTROLLER_URL", raising=False)
    client, temporal = _client()

    response = client.post("/api/v1/operations/deployment/update", json=_update())

    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "deployment_controller_not_installed"
    assert detail["repairCommand"] == "./tools/update-moonmind.sh"
    assert "operationId" not in detail
    assert temporal.calls == []
    state = _stack(client)
    assert state["controller"]["installed"] is False
    assert state["controller"]["reachable"] is False
    assert "./tools/update-moonmind.sh" in state["controller"]["message"]
    assert "workflow" not in state["controller"]["message"]


def test_update_submission_never_constructs_a_temporal_client(controller_factory):
    controller = controller_factory()
    app = FastAPI()
    app.include_router(router)
    _override_access(app)

    def temporal_unavailable():
        raise AssertionError("an update submission must not depend on Temporal")

    app.dependency_overrides[_get_temporal_execution_service] = temporal_unavailable
    client = TestClient(app)

    response = client.post("/api/v1/operations/deployment/update", json=_update())

    assert response.status_code == 202, response.text
    assert response.json()["owner"] == "controller"
    assert len(controller.applied) == 1


def test_request_identity_names_the_controller_operation(controller_factory):
    controller = controller_factory()
    client, temporal = _client()

    first = client.post(
        "/api/v1/operations/deployment/update",
        json={**_update(), "requestId": "browser-intent-1"},
    )
    assert first.status_code == 202, first.text
    assert first.json()["operationId"] == "ui-browser-intent-1"

    # The same intent resubmitted after a lost response reattaches.
    again = client.post(
        "/api/v1/operations/deployment/update",
        json={**_update(), "requestId": "browser-intent-1"},
    )
    assert again.status_code == 202, again.text
    assert again.json()["operationId"] == "ui-browser-intent-1"
    assert controller.applied == ["ui-browser-intent-1"]

    # Reusing an identity for a different target is refused, not applied.
    changed = client.post(
        "/api/v1/operations/deployment/update",
        json={**_update("sha256:" + "c" * 64), "requestId": "browser-intent-1"},
    )
    assert changed.status_code == 409, changed.text
    assert controller.applied == ["ui-browser-intent-1"]
    assert temporal.calls == []


@pytest.mark.parametrize("request_id", ["", "../secrets", "x" * 121, "has space"])
def test_unsafe_request_identity_is_rejected_before_the_controller(
    controller_factory, request_id
):
    controller = controller_factory()
    client, _temporal = _client()

    response = client.post(
        "/api/v1/operations/deployment/update",
        json={**_update(), "requestId": request_id},
    )

    assert response.status_code == 422, response.text
    assert controller.applied == []


@pytest.mark.parametrize("reported", ["", "reticulating", None])
def test_unrecognized_controller_status_is_unknown_not_queued(
    controller_factory, monkeypatch, reported
):
    controller_factory()
    client, _temporal = _client()
    submitted = client.post("/api/v1/operations/deployment/update", json=_update())
    assert submitted.status_code == 202, submitted.text
    request = controller_client._controller_request

    def unreadable_status(endpoint, **kwargs):
        status, parsed = request(endpoint, **kwargs)
        for operation in parsed.get("operations") or ():
            operation["status"] = reported
        return status, parsed

    monkeypatch.setattr(controller_client, "_controller_request", unreadable_status)

    latest = _stack(client)["latestAction"]

    assert latest["status"] == "UNKNOWN"
    assert latest["completedAt"] is None
    assert latest["retryAllowed"] is False


def test_operations_router_submits_to_the_real_controller_with_temporal_stopped(
    controller_factory: Callable[..., InProcessController],
) -> None:
    controller = controller_factory()
    client, temporal = _client()

    response = client.post("/api/v1/operations/deployment/update", json=_update())

    assert response.status_code == 202, response.text
    accepted = response.json()
    operation_id = accepted["operationId"]
    assert accepted["owner"] == "controller"
    assert accepted["status"] == "SUCCEEDED"
    # No workflow identity is manufactured for a local controller operation.
    assert set(accepted) == {"operationId", "owner", "status"}
    assert operation_id.startswith("ui-")
    assert controller.applied == [operation_id]
    assert temporal.calls == []
    recorded = controller.store.load(operation_id)
    assert recorded["desired"]["image"] == _desired("sha256:" + "b" * 64)
    # The controller derived the deployment target; the API sent none.
    assert recorded["target"] == DEFAULT_TARGET

    state = _stack(client)
    assert state["controller"] == {
        "installed": True,
        "reachable": True,
        "message": None,
    }
    latest = state["latestAction"]
    assert latest["operationId"] == operation_id
    assert latest["owner"] == "controller"
    assert latest["status"] == "SUCCEEDED"
    assert latest["requestedImage"] == _desired("sha256:" + "b" * 64)
    assert latest["installedImage"] == _desired("sha256:" + "b" * 64)
    assert latest["runDetailUrl"] is None
    assert latest["logsArtifactUrl"] is None
    assert latest["rollbackEligibility"] is None
    assert SECRET not in response.text
    assert SECRET not in json.dumps(state)


def test_lost_acknowledgment_and_duplicates_keep_one_update_owner(
    controller_factory: Callable[..., InProcessController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    controller = controller_factory(slow_applier(release))
    # The controller applies inside the submission request, so the API's
    # bounded wait ends first: exactly the lost-acknowledgment case.
    monkeypatch.setattr(controller_client, "CONTROLLER_SUBMIT_TIMEOUT_SECONDS", 0.5)
    client, temporal = _client()
    try:
        first = client.post("/api/v1/operations/deployment/update", json=_update())
        assert first.status_code == 202, first.text
        operation_id = first.json()["operationId"]
        assert first.json()["status"] == "RUNNING"

        # Browser refresh / double submit of the same target reattaches.
        again = client.post("/api/v1/operations/deployment/update", json=_update())
        assert again.status_code == 202, again.text
        assert again.json()["operationId"] == operation_id

        # A changed target is new intent, refused while the stack is owned.
        changed = client.post(
            "/api/v1/operations/deployment/update",
            json=_update("sha256:" + "c" * 64),
        )
        assert changed.status_code == 409, changed.text
        assert changed.json()["detail"]["code"] == "deployment_controller_busy"
        assert changed.json()["detail"]["activeOperationId"] == operation_id

        # A replacement API process (fresh service instance) reconnects to
        # the same in-progress operation through ordinary bounded reads.
        running = _stack(client)["latestAction"]
        assert (running["operationId"], running["status"]) == (operation_id, "RUNNING")
        assert running["completedAt"] is None
    finally:
        release.set()
    for _ in range(100):
        latest = _stack(client)["latestAction"]
        if latest["status"] == "SUCCEEDED":
            break
        threading.Event().wait(0.05)
    assert latest["operationId"] == operation_id
    assert latest["status"] == "SUCCEEDED"
    assert controller.applied == [operation_id]
    assert len(controller.store.list_open()) == 0
    assert len(controller.store.list_terminal()) == 1
    assert temporal.calls == []


def test_explicit_retry_after_exhaustion_preserves_the_first_failure(
    controller_factory: Callable[..., InProcessController],
) -> None:
    holder = {"fail": True}

    def flaky_apply(controller: InProcessController, operation: dict) -> None:
        if holder["fail"]:
            controller.store.record_attempt_error(
                operation["operationId"], error="pull failed: manifest unknown"
            )
            raise controller.engine.StageError("pull", 1, "manifest unknown")
        controller.store.confirm_installed(
            operation["operationId"], image=operation["desired"]["image"]
        )

    controller_factory(flaky_apply)
    client, temporal = _client()

    submitted = client.post("/api/v1/operations/deployment/update", json=_update())
    assert submitted.status_code == 202, submitted.text
    operation_id = submitted.json()["operationId"]
    assert submitted.json()["status"] == "FAILED"

    failed = _stack(client)["latestAction"]
    assert failed["status"] == "FAILED"
    assert failed["retryAllowed"] is True
    assert failed["installedImage"] is None
    assert failed["errorSummary"].startswith("attempt 1: pull failed: manifest unknown")
    assert [attempt["attempt"] for attempt in failed["attempts"]] == [1, 2, 3]

    holder["fail"] = False
    retried = client.post(
        f"/api/v1/operations/deployment/operations/{operation_id}/retry"
    )
    assert retried.status_code == 202, retried.text
    assert retried.json()["operationId"] == operation_id
    assert retried.json()["status"] == "SUCCEEDED"

    recovered = _stack(client)["latestAction"]
    assert recovered["operationId"] == operation_id
    assert recovered["status"] == "SUCCEEDED"
    assert recovered["retryAllowed"] is False
    assert recovered["attemptGroup"] == 2
    # The original failure stays visible after the fresh attempt succeeds.
    assert recovered["errorSummary"].startswith("attempt 1: pull failed")
    assert temporal.calls == []


def test_readiness_completion_time_is_separate_from_the_installed_checkpoint(
    controller_factory: Callable[..., InProcessController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed = threading.Event()
    release = threading.Event()
    installed_at = "2026-10-19T23:06:00+00:00"
    finished_at = "2026-10-19T23:15:40+00:00"
    clock = {"now": installed_at}

    def await_readiness(controller: InProcessController, operation: dict) -> None:
        controller.store.confirm_installed(
            operation["operationId"],
            image=operation["desired"]["image"],
            verification_pending=True,
        )
        installed.set()
        assert release.wait(timeout=30)
        clock["now"] = finished_at
        controller.store.finish_verification(operation["operationId"], complete=True)

    # The submission timeout can expire while the controller is still queued.
    # Read the real operation between installation and readiness verification.
    observe = controller_client.observe_controller_operation

    def observe_installed(endpoint, operation_id):
        assert installed.wait(timeout=10)
        return observe(endpoint, operation_id)

    controller = controller_factory(await_readiness)
    monkeypatch.setattr(controller_client, "observe_controller_operation", observe_installed)
    monkeypatch.setattr(controller.record, "_utc_now", lambda: clock["now"])
    monkeypatch.setattr(controller_client, "CONTROLLER_SUBMIT_TIMEOUT_SECONDS", 0.5)
    client, _temporal = _client()
    try:
        submitted = client.post("/api/v1/operations/deployment/update", json=_update())
        assert submitted.status_code == 202, submitted.text
        assert submitted.json()["status"] == "RUNNING"
        pending = _stack(client)
        assert pending["latestAction"]["installedImage"] == _desired(
            "sha256:" + "b" * 64
        )
        assert pending["latestAction"]["completedAt"] is None
        assert pending["currentImage"]["updatedAt"] == installed_at
    finally:
        release.set()

    for _ in range(100):
        final = _stack(client)
        if final["latestAction"]["status"] == "SUCCEEDED":
            break
        threading.Event().wait(0.05)
    assert final["latestAction"]["completedAt"] == finished_at
    assert final["currentImage"]["updatedAt"] == installed_at
    assert final["currentImage"]["deployedImage"] == _desired("sha256:" + "b" * 64)


def test_later_diagnostics_do_not_reorder_confirmed_installations(
    controller_factory: Callable[..., InProcessController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = controller_factory()
    clock = {"now": "2026-10-19T23:06:00+00:00"}
    monkeypatch.setattr(controller.record, "_utc_now", lambda: clock["now"])
    client, _temporal = _client()
    first = client.post("/api/v1/operations/deployment/update", json=_update())
    assert first.status_code == 202, first.text
    clock["now"] = "2026-10-19T23:20:00+00:00"
    second = client.post(
        "/api/v1/operations/deployment/update",
        json=_update("sha256:" + "c" * 64),
    )
    assert second.status_code == 202, second.text
    clock["now"] = "2026-10-19T23:30:00+00:00"
    controller.store.note_reporting_failure(
        first.json()["operationId"],
        error="secondary reporting unavailable",
    )

    current = _stack(client)["currentImage"]
    assert current["deployedImage"] == _desired("sha256:" + "c" * 64)
    assert current["updatedAt"] == "2026-10-19T23:20:00+00:00"


def test_failed_postcheck_is_partially_verified_with_the_failed_check(
    controller_factory: Callable[..., InProcessController],
) -> None:
    def apply_with_failed_postcheck(
        controller: InProcessController, operation: dict
    ) -> None:
        store = controller.store
        store.confirm_installed(
            operation["operationId"], image=operation["desired"]["image"]
        )
        store.record_verification(
            operation["operationId"],
            name="operator-access:http://127.0.0.1:1",
            status="failed",
            detail="Operator URL failed its health check",
        )

    controller_factory(apply_with_failed_postcheck)
    client, _temporal = _client()

    submitted = client.post("/api/v1/operations/deployment/update", json=_update())
    assert submitted.status_code == 202, submitted.text
    assert submitted.json()["status"] == "PARTIALLY_VERIFIED"
    latest = _stack(client)["latestAction"]
    assert latest["status"] == "PARTIALLY_VERIFIED"
    assert latest["installedImage"] == _desired("sha256:" + "b" * 64)
    assert latest["verification"] == [
        {
            "name": "operator-access:http://127.0.0.1:1",
            "status": "failed",
            "detail": "Operator URL failed its health check",
        }
    ]
    assert latest["retryAllowed"] is False


def test_compose_failure_cause_survives_operations_diagnostic_limits(
    controller_factory: Callable[..., InProcessController],
) -> None:
    progress = " Container moonmind-worker-1 Waiting\n" * 150
    error = f"apply failed: up failed (exit 1)\n{progress}container moonmind-api-1 is unhealthy"

    def fail(controller: InProcessController, operation: dict) -> None:
        controller.store.record_attempt_error(operation["operationId"], error=error)
        raise controller.engine.ApplyError(
            "up", 1, "container moonmind-api-1 is unhealthy"
        )

    controller = controller_factory(fail)
    client, _temporal = _client()
    submitted = client.post("/api/v1/operations/deployment/update", json=_update())

    assert submitted.status_code == 202, submitted.text
    latest = _stack(client)["latestAction"]
    assert latest["status"] == "FAILED"
    assert latest["errorSummary"].startswith(
        "attempt 1: container moonmind-api-1 is unhealthy"
    )
    assert (
        "latest attempt 3: container moonmind-api-1 is unhealthy"
        in latest["errorSummary"]
    )
    assert all(
        item["error"].endswith("container moonmind-api-1 is unhealthy")
        and len(item["error"]) <= 2000
        for item in latest["attempts"]
    )
    saved = controller.store.load(submitted.json()["operationId"])
    assert all(item["error"] == error for item in saved["attempts"])


def test_submission_observes_through_a_controller_handoff_restart(
    controller_factory: Callable[..., InProcessController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The submitting controller is replaced by its requested release's own."""
    controller_factory()
    request = controller_client._controller_request
    outages = {"post": 1, "get": 2}

    def handoff_restart(endpoint, **kwargs):
        answer = request(endpoint, **kwargs)
        kind = "post" if kwargs["method"] == "POST" else "get"
        if kwargs["path"].startswith("/v1/operations") and outages[kind]:
            # The accepted submission's answer and the next reads are lost
            # while the replacement controller starts.
            outages[kind] -= 1
            raise controller_client.ControllerTransportError("connection refused")
        return answer

    monkeypatch.setattr(controller_client, "_controller_request", handoff_restart)
    monkeypatch.setattr(controller_client, "CONTROLLER_RETRY_PAUSE_SECONDS", 0)
    client, temporal = _client()

    response = client.post("/api/v1/operations/deployment/update", json=_update())

    assert response.status_code == 202, response.text
    assert response.json()["status"] == "SUCCEEDED"
    assert outages == {"post": 0, "get": 0}
    assert temporal.calls == []

    # A status read during the restart is asked again, not reported as an
    # outage that needs the host command.
    outages["get"] = 1
    state = _stack(client)
    assert state["controller"]["reachable"] is True
    assert state["latestAction"]["status"] == "SUCCEEDED"


def test_unavailable_controller_is_reported_and_never_becomes_a_workflow(
    controller_factory: Callable[..., InProcessController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = controller_factory()
    controller.close()
    monkeypatch.setattr(controller_client, "CONTROLLER_RESTART_GRACE_SECONDS", 0)
    monkeypatch.setattr(controller_client, "CONTROLLER_RETRY_PAUSE_SECONDS", 0)
    client, temporal = _client()

    response = client.post("/api/v1/operations/deployment/update", json=_update())

    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "deployment_controller_unavailable"
    assert detail["operationId"]
    assert temporal.calls == []
    state = _stack(client)
    assert state["controller"]["installed"] is True
    assert state["controller"]["reachable"] is False
    assert "unreachable" in state["controller"]["message"]
    assert SECRET not in response.text


def test_controller_rejecting_the_api_credential_is_distinct_and_redacted(
    controller_factory: Callable[..., InProcessController],
) -> None:
    controller_factory(api_secret="stale-api-secret-value")
    client, temporal = _client()

    response = client.post("/api/v1/operations/deployment/update", json=_update())

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "deployment_controller_access_denied"
    assert "stale-api-secret-value" not in response.text
    assert SECRET not in response.text
    assert temporal.calls == []


def test_legacy_superuser_cannot_retry_without_operator_admission(
    controller_factory: Callable[..., InProcessController],
) -> None:
    controller_factory()
    client, _temporal = _client(admitted=False)

    response = client.post("/api/v1/operations/deployment/operations/op-1/retry")

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "deployment_update_forbidden"


def test_retry_rejects_an_unsafe_operation_id_before_calling_the_controller(
    controller_factory: Callable[..., InProcessController],
) -> None:
    controller = controller_factory()
    client, _temporal = _client()

    response = client.post(
        "/api/v1/operations/deployment/operations/op..%2F..%2Fsecrets/retry"
    )

    assert response.status_code in {404, 422}
    assert controller.applied == []


def test_historical_workflow_actions_remain_readable_beside_controller_operations(
    controller_factory: Callable[..., InProcessController],
) -> None:
    controller_factory()
    client, temporal = _client()
    temporal.execution_items = [
        SimpleNamespace(
            workflow_id="mm:workflow-history",
            run_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            owner_id="admin@example.com",
            state="completed",
            close_status="completed",
            parameters={
                "workflow": {
                    "operation": {"kind": "update"},
                    "plan": [
                        {
                            "tool": {
                                "name": DEPLOYMENT_UPDATE_TOOL_NAME,
                                "version": DEPLOYMENT_UPDATE_TOOL_VERSION,
                            },
                            "inputs": {
                                "stack": "moonmind",
                                "image": {
                                    "repository": IMAGE_REPOSITORY,
                                    "reference": "20260425.1234",
                                },
                                "mode": "changed_services",
                            },
                        }
                    ],
                }
            },
            # Before-state evidence once made this row a rollback source.
            memo={"deploymentBeforeSummary": f"{IMAGE_REPOSITORY}:stable"},
            artifact_refs=["art_history"],
            started_at="2026-04-25T18:00:00Z",
            closed_at="2026-04-25T18:04:00Z",
        )
    ]
    submitted = client.post("/api/v1/operations/deployment/update", json=_update())
    assert submitted.status_code == 202, submitted.text

    actions = _stack(client)["recentActions"]
    assert [action["owner"] for action in actions] == ["controller", "workflow"]
    history = actions[1]
    assert history["runDetailUrl"] == "/workflows/mm:workflow-history"
    assert history["logsArtifactUrl"] == "/api/artifacts/art_history"
    assert history["operationId"] is None
    assert history["retryAllowed"] is False
    assert history["rollbackEligibility"]["eligible"] is False
    assert history["rollbackEligibility"]["targetImage"] is None
    assert "retired workflow updater" in history["rollbackEligibility"]["reason"]
    assert temporal.calls == []


def test_controller_endpoint_is_resolved_only_from_an_installed_controller(
    tmp_path: Path,
) -> None:
    resolve = controller_client.resolve_controller_endpoint
    state = tmp_path / "state"
    env = {"MOONMIND_CONTROLLER_STATE_DIR": str(state)}
    assert resolve(env) is None
    (state / "secrets").mkdir(parents=True)
    (state / "secrets" / "controller-bearer").write_text("s3cret\n")
    # An install that could not pin its image left an identity only.
    (state / "controller-identity.json").write_text(
        json.dumps({"project": "moonmind-controller-x", "port": 8511, "alias": "evil"})
    )
    (state / "controller-image.json").write_text(json.dumps({"verified": False}))
    assert resolve(env) is None
    (state / "controller-image.json").write_text(json.dumps({"verified": True}))
    endpoint = resolve(env)
    # The host is the fixed network alias; a state file never redirects it.
    assert endpoint == controller_client.ControllerEndpoint(
        base_url="http://moonmind-controller:8511", secret="s3cret"
    )
    explicit = resolve({**env, "MOONMIND_CONTROLLER_URL": "http://controller.test:1/"})
    assert explicit.base_url == "http://controller.test:1"


def test_retry_of_a_non_failed_operation_is_refused_by_the_controller(
    controller_factory: Callable[..., InProcessController],
) -> None:
    controller = controller_factory()
    client, temporal = _client()
    submitted = client.post("/api/v1/operations/deployment/update", json=_update())
    assert submitted.status_code == 202, submitted.text
    operation_id = submitted.json()["operationId"]
    assert submitted.json()["status"] == "SUCCEEDED"

    retried = client.post(
        f"/api/v1/operations/deployment/operations/{operation_id}/retry"
    )
    assert retried.status_code == 409, retried.text
    assert retried.json()["detail"]["code"] == "deployment_controller_conflict"
    # The confirmed installation is never re-applied through Retry.
    assert controller.applied == [operation_id]
    assert controller.store.load(operation_id)["attemptGroup"] == 1
    assert temporal.calls == []


def test_current_image_is_the_newest_installation_the_controller_confirmed(
    controller_factory: Callable[..., InProcessController],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The transitional updater's last desired state names an older image.
    legacy_state = tmp_path / "desired-state.json"
    legacy_state.write_text(
        json.dumps(
            {
                "stack": "moonmind",
                "imageRepository": IMAGE_REPOSITORY,
                "requestedReference": "20260425.1234",
                "createdAt": "2026-04-25T18:04:00Z",
            }
        )
    )
    monkeypatch.setenv("MOONMIND_DEPLOYMENT_DESIRED_STATE_JSON_FILE", str(legacy_state))
    monkeypatch.delenv("MOONMIND_IMAGE", raising=False)
    monkeypatch.delenv("MOONMIND_IMAGE_REQUESTED", raising=False)
    installed = "sha256:" + "b" * 64
    broken = "sha256:" + "c" * 64

    def apply(controller: InProcessController, operation: dict) -> None:
        if operation["desired"]["image"] == _desired(broken):
            controller.store.record_attempt_error(
                operation["operationId"], error="pull failed: manifest unknown"
            )
            raise controller.engine.StageError("pull", 1, "manifest unknown")
        controller.store.confirm_installed(
            operation["operationId"], image=operation["desired"]["image"]
        )

    controller_factory(apply)
    client, _temporal = _client()

    first = client.post("/api/v1/operations/deployment/update", json=_update(installed))
    assert first.json()["status"] == "SUCCEEDED", first.text
    # A newer request that never installed must not become the current image.
    failed = client.post("/api/v1/operations/deployment/update", json=_update(broken))
    assert failed.json()["status"] == "FAILED", failed.text

    state = _stack(client)
    assert state["latestAction"]["status"] == "FAILED"
    current = state["currentImage"]
    assert current["evidence"] == "controller"
    assert current["deployedImage"] == _desired(installed)
    assert current["resolvedDigest"] == installed
    assert current["repository"] == IMAGE_REPOSITORY


def test_controller_bearer_never_traverses_an_ambient_proxy(
    controller_factory: Callable[..., InProcessController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = controller_factory()
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        # Nothing listens here: a proxied request could never succeed.
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    client, temporal = _client()

    response = client.post("/api/v1/operations/deployment/update", json=_update())

    assert response.status_code == 202, response.text
    assert controller.applied == [response.json()["operationId"]]
    assert temporal.calls == []
