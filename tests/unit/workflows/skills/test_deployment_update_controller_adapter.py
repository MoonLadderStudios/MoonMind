"""deployment.update_compose_stack is only a submit/observe adapter for the controller.

A workflow that requests the typed update tool must not become a second
updater beside the standalone controller: it submits the same controller
operation under its durable execution identity and observes the result, and
without an installed controller it refuses the way the Operations API does.
Runs against the in-process ``deploy/controller`` endpoint.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from moonmind.workflows.skills import deployment_controller as controller_client
from moonmind.workflows.skills import deployment_execution
from moonmind.workflows.skills.tool_plan_contracts import ToolFailure
from tests.support.deployment_controller import (
    DEFAULT_TARGET,
    InProcessController,
    failing_until,
    forget_controller_modules,
    install_controller_state,
    load_controller_modules,
    slow_applier,
)

SECRET = "adapter-test-secret-value"
DIGEST = "sha256:" + "d" * 64
IMAGE = f"ghcr.io/moonladderstudios/moonmind@{DIGEST}"
INPUTS = {
    "stack": "moonmind",
    "image": {"repository": "ghcr.io/moonladderstudios/moonmind", "reference": DIGEST},
    "mode": "changed_services",
    "reason": "Workflow-requested update",
}
CONTEXT = {
    "idempotency_key": "deployment-update|moonmind|wf-1",
    "workflow_id": "mm:wf-1",
}


@pytest.fixture
def controller_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., InProcessController]]:
    load_controller_modules(monkeypatch)
    state_dir = tmp_path / "controller-state"
    state_dir.mkdir()
    monkeypatch.setenv("MOONMIND_CONTROLLER_STATE_DIR", str(state_dir))
    monkeypatch.delenv("MOONMIND_CONTROLLER_SECRET", raising=False)
    monkeypatch.delenv("MOONMIND_CONTROLLER_SECRET_FILE", raising=False)
    monkeypatch.setattr(
        deployment_execution, "CONTROLLER_OBSERVE_INTERVAL_SECONDS", 0.05
    )
    started: list[InProcessController] = []

    def start(applier=None, target=None) -> InProcessController:
        controller = InProcessController(
            state_dir,
            secret=SECRET,
            applier=applier,
            target_resolver=lambda stack: dict(target or DEFAULT_TARGET),
        )
        started.append(controller)
        install_controller_state(state_dir, port=controller.port, secret=SECRET)
        monkeypatch.setenv("MOONMIND_CONTROLLER_URL", controller.url)
        return controller

    yield start
    for controller in started:
        controller.close()
    forget_controller_modules()


def _handler():
    return deployment_execution.build_deployment_update_handler()


def test_tool_submits_and_observes_the_controller_operation(
    controller_factory: Callable[..., InProcessController],
) -> None:
    controller = controller_factory()

    result = asyncio.run(_handler()(dict(INPUTS), dict(CONTEXT)))

    assert result.status == "COMPLETED"
    operation_id = result.outputs["operationId"]
    assert operation_id.startswith("wf-")
    assert result.outputs["owner"] == "controller"
    assert result.outputs["status"] == "SUCCEEDED"
    assert result.outputs["requestedImage"] == IMAGE
    assert result.outputs["installedImage"] == IMAGE
    assert result.outputs["resolvedDigest"] == DIGEST
    assert controller.applied == [operation_id]
    # An activity retry reattaches to the same operation instead of
    # launching another updater.
    again = asyncio.run(_handler()(dict(INPUTS), dict(CONTEXT)))
    assert again.outputs["operationId"] == operation_id
    assert controller.applied == [operation_id]


@pytest.mark.parametrize(
    "health",
    [
        {"status": "ok"},
        # Predates request identity: it answered a new request for `latest`
        # with the earlier success instead of applying.
        {"status": "ok", "capabilities": ["active-journal-transition"]},
    ],
)
def test_old_controller_is_bootstrapped_before_the_durable_update_is_submitted(
    controller_factory, monkeypatch, health
):
    controller = controller_factory()
    request = controller_client._controller_request
    bootstrapped = False

    def old_health(endpoint, **kwargs):
        if kwargs["path"] == "/v1/healthz" and not bootstrapped:
            return 200, health
        if kwargs["method"] == "POST":
            assert bootstrapped
        return request(endpoint, **kwargs)

    def bootstrap(command, **kwargs):
        nonlocal bootstrapped
        assert "ensure" in command
        assert "--state-dir" in command
        assert IMAGE in command
        assert controller.applied == []
        bootstrapped = True
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(controller_client, "_controller_request", old_health)
    monkeypatch.setattr(controller_client, "subprocess", SimpleNamespace(run=bootstrap))
    result = asyncio.run(_handler()(dict(INPUTS), dict(CONTEXT)))
    assert result.status == "COMPLETED"
    assert bootstrapped
    assert len(controller.applied) == 1


def test_tool_waits_for_a_running_operation_after_a_lost_acknowledgment(
    controller_factory: Callable[..., InProcessController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    controller = controller_factory(slow_applier(release))
    monkeypatch.setattr(controller_client, "CONTROLLER_SUBMIT_TIMEOUT_SECONDS", 0.3)
    timer = threading.Timer(1.0, release.set)
    timer.start()
    try:
        result = asyncio.run(_handler()(dict(INPUTS), dict(CONTEXT)))
    finally:
        release.set()
        timer.cancel()
    assert result.status == "COMPLETED"
    assert controller.applied == [result.outputs["operationId"]]


def _refresh_receipt(refreshed: bool) -> SimpleNamespace:
    receipt = {"refreshed": refreshed, "image": "sha256:requested"}
    return SimpleNamespace(
        returncode=0,
        stdout=f"MOONMIND_CONTROLLER_REFRESH={json.dumps(receipt)}\n",
        stderr="",
    )


@pytest.mark.parametrize(
    "outcome",
    ["refreshed", "refreshed-retry-unreachable", "current", "bootstrap-failed"],
)
def test_tool_retries_with_the_requested_release_controller_after_installed_one_fails(
    controller_factory, monkeypatch, outcome
):
    """A capable installed controller can still carry the bug its release fixes."""
    refreshed = False
    controller = controller_factory(failing_until(lambda: refreshed))
    ensures = []
    retry_posts = []
    request = controller_client._controller_request

    def bootstrap(command, **kwargs):
        nonlocal refreshed
        assert command[2] == "ensure" and "--prefer-requested" in command
        assert command[command.index("--image") + 1] == IMAGE
        ensures.append(command)
        if outcome == "bootstrap-failed":
            return SimpleNamespace(
                returncode=1, stdout="", stderr="Controller image pull failed (exit 1)."
            )
        refreshed = outcome != "current"
        return _refresh_receipt(refreshed)

    def recreated_controller(endpoint, **kwargs):
        if kwargs["path"].endswith("/retry"):
            retry_posts.append(kwargs["path"])
            if outcome == "refreshed-retry-unreachable" and len(retry_posts) == 1:
                # The just-recreated controller refused the connection.
                raise controller_client.ControllerTransportError("connection refused")
        return request(endpoint, **kwargs)

    monkeypatch.setattr(controller_client, "subprocess", SimpleNamespace(run=bootstrap))
    monkeypatch.setattr(controller_client, "_controller_request", recreated_controller)
    monkeypatch.setattr(controller_client, "CONTROLLER_RETRY_PAUSE_SECONDS", 0)

    result = asyncio.run(_handler()(dict(INPUTS), dict(CONTEXT)))

    assert len(ensures) == 1
    operation = controller.store.load(result.outputs["operationId"])
    if refreshed:
        assert result.status == "COMPLETED", result
        assert (operation["status"], operation["attemptGroup"]) == ("succeeded", 2)
        assert "Expecting value" in operation["attempts"][0]["error"]
        assert result.outputs["controllerRefresh"] == {"refreshed": True, "detail": ""}
        assert len(retry_posts) == (2 if outcome.endswith("unreachable") else 1)
        return
    assert result.status == "FAILED"
    assert retry_posts == []
    assert operation["attemptGroup"] == 1
    # The original error stays the failure; the recovery diagnostic sits beside it.
    assert result.outputs["failure"]["reason"].startswith(
        "attempt 1: apply failed: journal-prepare failed"
    )
    recovery = result.outputs["controllerRefresh"]
    assert recovery["refreshed"] is False
    expected = (
        "Controller image pull failed"
        if outcome == "bootstrap-failed"
        else "already runs the requested release"
    )
    assert expected in recovery["detail"]


def test_tool_reports_a_failed_controller_operation_with_its_original_error(
    controller_factory: Callable[..., InProcessController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing(controller: InProcessController, operation: dict) -> None:
        controller.store.record_attempt_error(
            operation["operationId"], error="up failed: init-db exited 1"
        )
        raise controller.engine.ApplyError("up", 1, "init-db exited 1")

    controller_factory(failing)
    # The controller already runs the requested release's code.
    monkeypatch.setattr(
        controller_client,
        "subprocess",
        SimpleNamespace(run=lambda command, **kwargs: _refresh_receipt(False)),
    )

    result = asyncio.run(_handler()(dict(INPUTS), dict(CONTEXT)))

    assert result.status == "FAILED"
    assert result.outputs["status"] == "FAILED"
    assert result.outputs["failure"]["reason"].startswith(
        "attempt 1: up failed: init-db exited 1"
    )
    assert result.outputs["failure"]["retryable"] is False
    assert result.outputs["retryAllowed"] is True


def test_tool_reports_an_unavailable_controller_as_retryable(
    controller_factory: Callable[..., InProcessController],
) -> None:
    controller = controller_factory()
    controller.close()

    with pytest.raises(ToolFailure) as failure:
        asyncio.run(_handler()(dict(INPUTS), dict(CONTEXT)))

    assert failure.value.error_code == "DEPLOYMENT_CONTROLLER_UNAVAILABLE"
    assert failure.value.retryable is True
    assert SECRET not in str(failure.value)


def test_tool_without_an_installed_controller_reports_the_host_repair_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tool refuses the way the API does; it never applies the update itself."""
    state_dir = tmp_path / "controller-state"
    state_dir.mkdir()
    monkeypatch.setenv("MOONMIND_CONTROLLER_STATE_DIR", str(state_dir))
    monkeypatch.delenv("MOONMIND_CONTROLLER_URL", raising=False)
    api_error = controller_client.controller_not_installed_error()

    with pytest.raises(ToolFailure) as failure:
        asyncio.run(_handler()(dict(INPUTS), dict(CONTEXT)))

    assert failure.value.error_code == "DEPLOYMENT_CONTROLLER_NOT_INSTALLED"
    assert failure.value.message == api_error.message
    assert "./tools/update-moonmind.sh" in failure.value.message
    assert failure.value.details["repairCommand"] == "./tools/update-moonmind.sh"
    # Only the host command can install the controller, so retrying the
    # Activity would wait out its whole budget for nothing.
    assert failure.value.retryable is False


@pytest.mark.parametrize(
    ("overrides", "expected_details"),
    [
        ({"updaterRunnerImage": "docker:29-cli"}, {"fields": ["updaterRunnerImage"]}),
        ({"stack": "other-stack"}, {"stack": "other-stack"}),
        ({"removeOrphans": "false"}, {"field": "removeOrphans", "value_type": "str"}),
        ({"wait": "false"}, {"field": "wait", "value_type": "str"}),
    ],
)
def test_tool_rejects_invalid_inputs_before_contacting_the_controller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overrides, expected_details
) -> None:
    monkeypatch.setenv("MOONMIND_CONTROLLER_STATE_DIR", str(tmp_path))
    # Nothing listens here: input validation must refuse before any request.
    monkeypatch.setenv("MOONMIND_CONTROLLER_URL", "http://127.0.0.1:9")

    with pytest.raises(ToolFailure) as failure:
        asyncio.run(_handler()({**INPUTS, **overrides}, dict(CONTEXT)))

    assert failure.value.error_code == "INVALID_INPUT"
    assert failure.value.retryable is False
    assert failure.value.details["failureClass"] == "invalid_input"
    for key, value in expected_details.items():
        assert failure.value.details[key] == value


def test_tool_without_a_durable_identity_is_refused(
    controller_factory: Callable[..., InProcessController],
) -> None:
    controller = controller_factory()

    with pytest.raises(ToolFailure) as failure:
        asyncio.run(_handler()(dict(INPUTS), {}))

    assert failure.value.error_code == "INVALID_INPUT"
    assert controller.applied == []


@pytest.mark.parametrize("configured_env", [False, True])
def test_workflow_controller_update_converges_the_selected_omnigent_release(
    controller_factory, tmp_path, monkeypatch, configured_env
):
    from types import SimpleNamespace

    from moonmind.omnigent import settings as omnigent_settings
    from moonmind.workflows.skills import deployment_release, omnigent_release

    repo = tmp_path / "deployment-checkout"
    repo.mkdir()
    (repo / "docker-compose.yaml").write_text("services: {}\n")
    if configured_env:
        (repo / ".env").write_text("OMNIGENT_IMAGE_TAG=latest\n")
    state = repo / "deploy" / "state"
    monkeypatch.setenv("MOONMIND_DEPLOYMENT_LOCAL_PROJECT_DIR", str(repo))
    monkeypatch.setenv(
        "MOONMIND_DEPLOYMENT_DESIRED_STATE_ENV_FILE", str(state / ".env.deploy")
    )
    monkeypatch.setenv(
        "MOONMIND_DEPLOYMENT_DESIRED_STATE_JSON_FILE", str(state / "desired-state.json")
    )
    monkeypatch.setenv("MOONMIND_DEPLOYMENT_LOCK_DIR", str(state / "locks"))
    monkeypatch.setattr(
        omnigent_settings, "build_omnigent_gate", lambda: SimpleNamespace(enabled=True)
    )
    monkeypatch.setattr(omnigent_settings, "generic_host_enabled", lambda: True)
    monkeypatch.setattr(deployment_execution, "CONTROLLER_OBSERVE_TIMEOUT_SECONDS", 5)
    target = {
        "project": "moonmind-test-controller-omnigent",
        "projectDir": str(repo),
        "composeFiles": ["docker-compose.yaml"],
        "services": ["api", "omnigent"],
    }
    candidate = {
        "server": "example/server@sha256:" + "a" * 64,
        "shared": "example/host@sha256:" + "b" * 64,
    }
    live = {"server": "example/server@sha256:" + "c" * 64}
    resolved = []
    phases = []

    async def inputs():
        return await omnigent_release._default_deployment_inputs(repo / ".env")

    async def resolve(inputs):
        assert inputs["OMNIGENT_IMAGE_TAG"] == "latest"
        resolved.append(dict(inputs))
        return dict(candidate)

    async def read_live():
        return dict(live)

    async def restart(selected):
        phases.append("migrate")
        live.update(selected)

    async def await_resolution(selected):
        return dict(selected)

    async def running_server(expected):
        return live["server"]

    async def publish_resolution(selected):
        return None

    def drivers(**kwargs):
        assert kwargs["runner"].project_name == target["project"]
        assert kwargs["moonmind_image"] == IMAGE
        return omnigent_release.OmnigentReleaseDrivers(
            deployment_inputs=inputs,
            resolve_candidates=resolve,
            read_live_refs=read_live,
            restart_server=restart,
            await_resolution=await_resolution,
            verify_live_container=running_server,
            publish_resolution=publish_resolution,
        )

    monkeypatch.setattr(omnigent_release, "production_drivers", drivers)

    class ComposeBoundary:
        def run(self, args, timeout_seconds):
            if args[:3] == ("docker", "image", "inspect"):
                return {
                    "exit": 0,
                    "stdout": json.dumps([{"Id": "selected-image", "RepoDigests": [IMAGE]}]),
                }
            if args[:2] == ("docker", "run"):
                assert "--network" in args and args[args.index("--network") + 1] == "none"
                return {
                    "exit": 0,
                    "stdout": json.dumps(
                        {"services": {name: {"image": IMAGE} for name in target["services"]}}
                    ),
                }
            if args[-2:] == ("config", "--services"):
                return {"exit": 0, "stdout": "\n".join(target["services"])}
            if args[:2] == ("docker", "ps"):
                return {"exit": 0, "output": ""}
            if args[-3:] == ("config", "--format", "json"):
                return {
                    "exit": 0,
                    "output": json.dumps(
                        {
                            "services": {
                                "api": {
                                    "environment": {
                                        "MOONMIND_PUBLIC_BASE_URL": "https://operator.example"
                                    }
                                }
                            }
                        }
                    ),
                }
            if "--omnigent-select" in args or "--omnigent-migrate" in args:
                phase = args[-2].removeprefix("--omnigent-")
                if phase == "select":
                    phases.append("select")
                result = asyncio.run(
                    deployment_release.run_controller_omnigent_step(phase, json.loads(args[-1]))
                )
                return {
                    "exit": 0,
                    "output": "MOONMIND_OMNIGENT_RESULT=" + json.dumps(result),
                }
            if "up" in args:
                phases.append("up")
                desired_env = controller.server.read_env_file(str(state / ".env.deploy"))
                assert desired_env["OMNIGENT_IMAGE_REF"] == candidate["server"]
            if "ps" in args:
                return {
                    "exit": 0,
                    "output": json.dumps(
                        [{"Service": name, "State": "running"} for name in target["services"]]
                    ),
                }
            if "exec" in args:
                # The installed API's reply to the controller's conversion probe.
                return {
                    "exit": 0,
                    "output": "MOONMIND_SINGLE_USER_CONVERSION="
                    + json.dumps({"published": True, "disposition": "eligible_conversion"}),
                }
            return {"exit": 0, "output": "ok"}

    def apply(controller, operation):
        return controller.server.production_apply(controller.store, operation)

    controller = controller_factory(apply, target=target)
    operator_origins = []

    def operator_probe(url):
        operator_origins.append(url)
        assert url == "https://operator.example"
        return "ok"

    monkeypatch.setattr(
        controller.server.operator_access_mod, "check_operator_url", operator_probe
    )
    # The fixture retains the real endpoint; only daemon/registry/database
    # side effects are replaced. Both release algorithms and state stores run.
    monkeypatch.setattr(
        controller.engine, "subprocess_runner", lambda: ComposeBoundary()
    )
    result = asyncio.run(_handler()(dict(INPUTS), dict(CONTEXT)))
    assert result.status == "COMPLETED", result
    assert operator_origins == ["https://operator.example"]
    operation = controller.store.load(result.outputs["operationId"])
    assert operation["omnigentSelection"]["revision"] == 1
    assert phases == ["select", "up", "migrate"]
    assert len(resolved) == 1
    assert live == candidate
    release_record = json.loads((state / "desired-state.json").read_text())[
        "omnigentRelease"
    ]
    assert release_record["revision"] == 1
    assert release_record["serverImageRef"] == candidate["server"]
    assert all(check["status"] == "passed" for check in operation["verification"])
    # Retrying the workflow observes the same confirmed operation, without a
    # new full updater or another Omnigent selection/migration.
    again = asyncio.run(_handler()(dict(INPUTS), dict(CONTEXT)))
    assert again.outputs["operationId"] == result.outputs["operationId"]
    assert phases == ["select", "up", "migrate"]


@pytest.mark.parametrize("absolute", [False, True])
def test_omnigent_helper_refuses_compose_files_outside_checkout(
    tmp_path, monkeypatch, absolute
):
    from deploy.controller.record import OperationStore
    from moonmind.workflows.skills.deployment_release import (
        run_controller_omnigent_step,
    )

    repo = tmp_path / "deployment-checkout"
    repo.mkdir()
    (repo / "docker-compose.yaml").write_text("services: {}\n")
    outside = tmp_path / "outside.yaml"
    outside.write_text("services: {}\n")
    state = repo / "deploy/state"
    monkeypatch.setenv("MOONMIND_DEPLOYMENT_LOCAL_PROJECT_DIR", str(repo))
    monkeypatch.setenv(
        "MOONMIND_DEPLOYMENT_DESIRED_STATE_ENV_FILE", str(state / ".env.deploy")
    )
    store = OperationStore(state / "controller")
    operation = store.begin(
        stack="moonmind-test-override-admission",
        desired_image=IMAGE,
        source_revision="",
        target={
            "project": "moonmind-test-override-admission",
            "projectDir": str(repo),
            "composeFiles": [
                str(repo / "docker-compose.yaml"),
                str(outside) if absolute else "../outside.yaml",
            ],
        },
    )
    with pytest.raises(ValueError):
        asyncio.run(
            run_controller_omnigent_step(
                "select",
                {
                    "operationId": operation["operationId"],
                    "target": operation["target"],
                    "moonmindImage": operation["desired"]["image"],
                    "controllerCapabilities": [
                        "controller-handoff",
                        "active-journal-transition",
                        "unversioned-routing-cutover",
                    ],
                },
            )
        )
    assert not (state / "controller-omnigent-jobs").exists()
    assert store.load(operation["operationId"]) == operation
