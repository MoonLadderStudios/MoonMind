import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from moonmind.workflows.skills import deployment_release as release


def test_controller_helper_reads_staged_release_base_and_deployment_overrides(
    tmp_path, monkeypatch
):
    controller = tmp_path / "controller"
    exported = controller / "image-overlays" / "update-compose.json"
    exported.parent.mkdir(parents=True)
    exported.write_text('{"services":{"api":{"image":"selected-release"}}}')
    repo = tmp_path / "checkout"
    repo.mkdir()
    (repo / "docker-compose.override.yaml").write_text(
        "services: {api: {ports: ['7000:8000']}}"
    )
    monkeypatch.setenv("MOONMIND_CONTROLLER_STATE_DIR", str(controller))
    monkeypatch.setenv("MOONMIND_DEPLOYMENT_LOCAL_PROJECT_DIR", str(repo))
    monkeypatch.setattr(
        release,
        "_omnigent_release_store",
        lambda: SimpleNamespace(env_file_path=str(tmp_path / ".env.deploy")),
    )
    runner = release.controller_release_runner(
        {
            "target": {
                "project": "moonmind-test",
                "projectDir": "/host/checkout",
                "composeFiles": [
                    "/var/lib/moonmind-controller/image-overlays/update-compose.json",
                    "docker-compose.override.yaml",
                ],
                "releaseComposeFile": "update-compose.json",
            }
        }
    )
    command = runner._compose_base_command()
    assert [command[i + 1] for i, arg in enumerate(command) if arg == "-f"] == [
        str(exported),
        str(repo / "docker-compose.override.yaml"),
    ]
    assert command[command.index("--project-directory") + 1] == "/host/checkout"


@pytest.mark.asyncio
async def test_unreadable_daemon_is_not_an_absent_owner(monkeypatch):
    async def unavailable(*args):
        raise RuntimeError("daemon unavailable")

    monkeypatch.setattr(release, "docker", unavailable)
    with pytest.raises(RuntimeError, match="unavailable"):
        await release.inspect_owned("owned-container", "execution")


@pytest.mark.asyncio
async def test_foreign_container_is_never_adopted(monkeypatch):
    async def daemon(*args):
        if args[0] == "ps":
            return "container-id"
        return json.dumps(
            [{"Config": {"Labels": {"moonmind.release.owner": "another-owner"}}}]
        )

    monkeypatch.setattr(release, "docker", daemon)
    with pytest.raises(ValueError, match="ownership differs"):
        await release.inspect_owned("owned-container", "execution")


@pytest.mark.asyncio
@pytest.mark.parametrize("bounded", [False, True])
async def test_docker_failure_preserves_redacted_multiline_diagnostic(
    monkeypatch, bounded
):
    reason = "Error response from daemon: port is already allocated"
    diagnostic = f"{reason}\npassword=example-secret\n"
    expected = f"{reason}\npassword=[REDACTED]\n"
    if bounded:
        padding = "x" * (990 - len(diagnostic)) + " "
        diagnostic += padding + "ghp_" + "A" * 36 + "\n" + "y" * 1200 + "\n"
        expected += padding + "[REDACTED]\n" + "y" * 1200 + "\n"
    summary = "Error: failed to start containers: release-test"
    diagnostic += summary
    expected += summary

    class FakeProcess:
        returncode = 1

        async def communicate(self, input_bytes):
            return b"", diagnostic.encode()

    async def fake_exec(*args, **kwargs):
        return FakeProcess()

    monkeypatch.setattr(release.asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(RuntimeError) as exc_info:
        await release.docker("start", "release-test")
    message = str(exc_info.value)
    assert reason in message
    assert "example-secret" not in message
    assert "ghp_" not in message
    assert message == f"Docker start failed: {expected[:1000]}"
    assert len(message) <= len("Docker start failed: ") + 1000


# runpy re-executes the already imported module as ``__main__``.
@pytest.mark.filterwarnings("ignore:.*found in sys.modules:RuntimeWarning")
@pytest.mark.parametrize(
    "argv", [["--submit", "{}"], ["/state/release-jobs/x/request.json"]]
)
def test_retired_updater_entrypoints_name_the_controller_repair_route(
    monkeypatch, argv
):
    """An older host script in a rollback window gets the repair route, not a job."""
    import runpy
    import sys

    monkeypatch.setattr(sys, "argv", ["deployment_release", *argv])

    with pytest.raises(SystemExit) as exited:
        runpy.run_module(
            "moonmind.workflows.skills.deployment_release", run_name="__main__"
        )

    assert isinstance(exited.value.code, str)
    assert "./tools/update-moonmind.sh" in exited.value.code


def test_bounded_diagnosis_keeps_the_line_that_names_the_failure() -> None:
    """A bounded diagnosis must not discard the exception it ends with.

    A Python traceback names its cause on its last line. Keeping only the head
    of a long failure published frame stacks and dropped ``RuntimeError:
    restricted-egress gateway is not healthy``, so operator surfaces fed from
    the record reported a failure without saying why.
    """
    cause = "RuntimeError: restricted-egress gateway is not healthy"
    diagnosis = (
        "Previous release could not retain compatible pollers"
        " (fleet=agent_runtime; gateway=unhealthy; retained-logs="
        + "  File \"/app/moonmind/workflows/temporal/worker_runtime.py\"\n" * 40
        + cause
        + ")"
    )

    recorded = release.bounded_diagnosis(diagnosis)

    assert "fleet=agent_runtime" in recorded
    assert "gateway=unhealthy" in recorded
    assert cause in recorded
    assert len(recorded) <= release.DIAGNOSIS_BOUND


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_handoff", [False, True])
async def test_controller_omnigent_steps_reuse_selection_after_restart(
    tmp_path, monkeypatch, legacy_handoff
):
    repo = tmp_path / "mounted-project"
    repo.mkdir()
    (repo / "docker-compose.yaml").write_text("services: {}\n")
    (repo / "docker-compose.override.yaml").write_text("services: {}\n")
    state = tmp_path / "deployment-state"
    monkeypatch.setenv("MOONMIND_DEPLOYMENT_LOCAL_PROJECT_DIR", str(repo))
    monkeypatch.setenv(
        "MOONMIND_DEPLOYMENT_DESIRED_STATE_ENV_FILE", str(state / ".env.deploy")
    )
    monkeypatch.setenv(
        "MOONMIND_DEPLOYMENT_DESIRED_STATE_JSON_FILE", str(state / "desired-state.json")
    )
    monkeypatch.setenv("MOONMIND_DEPLOYMENT_LOCK_DIR", str(state / "locks"))
    calls = []

    async def select(runner, owner, image):
        calls.append(("select", owner, image))
        assert image == "example/moonmind@sha256:selected"
        assert runner.project_name == "moonmind-test-custom"
        assert runner.project_dir == "/host/installed-project"
        assert runner.local_project_dir == str(repo)
        assert str(runner._compose_file_path()) == str(repo / "docker-compose.yaml")
        assert runner.override_files == (str(repo / "docker-compose.override.yaml"),)
        return {"status": "advanced", "revision": 7}

    async def migrate(runner, owner, image, *, selected_revision=None):
        calls.append(("migrate", owner, image, selected_revision))
        return {"status": "converged", "revision": selected_revision}

    monkeypatch.setattr(release, "select_omnigent", select)
    monkeypatch.setattr(release, "migrate_omnigent", migrate)
    payload = {
        "operationId": "controller-operation",
        "controllerCapabilities": [
            "active-journal-transition", "unversioned-routing-cutover",
            "controller-handoff",
        ],
        "moonmindImage": "example/moonmind@sha256:selected",
        "target": {
            "project": "moonmind-test-custom",
            "projectDir": "/host/installed-project",
            "composeFiles": ["docker-compose.yaml", "docker-compose.override.yaml"],
        },
    }
    if legacy_handoff:
        payload["resolvedMoonmindImage"] = payload["moonmindImage"]
        payload["moonmindImage"] = "example/moonmind:rollback"
    selected = await release.run_controller_omnigent_step("select", payload)
    assert selected == {"status": "advanced", "revision": 7}
    # Lost acknowledgment/restart reattaches to the durable selection; it
    # must not resolve a moved channel into another desired-state revision.
    again = await release.run_controller_omnigent_step("select", payload)
    assert again == selected
    migration_payload = {**payload, "selectedRevision": 7}
    if legacy_handoff:
        # The receiving controller predates resolvedMoonmindImage and sends
        # its original request identity, including after a failed handoff.
        migration_payload.pop("resolvedMoonmindImage")
    migrated = await release.run_controller_omnigent_step("migrate", migration_payload)
    assert migrated == {"status": "converged", "revision": 7}
    assert [call[0] for call in calls] == ["select", "migrate"]
    assert calls[-1][-1] == 7
    # Same identity may not be repurposed for a different image or target.
    with pytest.raises(ValueError, match="different"):
        await release.run_controller_omnigent_step(
            "select", {**payload, "moonmindImage": "example/moonmind@sha256:other"}
        )
    with pytest.raises(ValueError, match="selection"):
        await release.run_controller_omnigent_step(
            "migrate", {**payload, "selectedRevision": 8}
        )
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_controller_omnigent_failure_preserves_selection_for_retry(
    tmp_path, monkeypatch
):
    state = tmp_path / "deployment-state"
    monkeypatch.setenv(
        "MOONMIND_DEPLOYMENT_DESIRED_STATE_ENV_FILE", str(state / ".env.deploy")
    )
    monkeypatch.setenv("MOONMIND_DEPLOYMENT_LOCK_DIR", str(state / "locks"))
    selected = []
    migrated = []

    async def select(*args, **kwargs):
        selected.append(True)
        return {"status": "advanced", "revision": 3}

    async def migrate(*args, **kwargs):
        migrated.append(kwargs["selected_revision"])
        if len(migrated) == 1:
            raise RuntimeError("catalog unavailable")
        return {"status": "aligned", "revision": 3}

    monkeypatch.setattr(release, "select_omnigent", select)
    monkeypatch.setattr(release, "migrate_omnigent", migrate)
    payload = {
        "operationId": "retry-omnigent",
        "controllerCapabilities": [
            "active-journal-transition", "unversioned-routing-cutover",
            "controller-handoff",
        ],
        "moonmindImage": "example/moonmind@sha256:selected",
        "target": {
            "project": "moonmind-test",
            "projectDir": "/host/repo",
            "composeFiles": ["docker-compose.yaml"],
        },
    }
    await release.run_controller_omnigent_step("select", payload)
    with pytest.raises(RuntimeError, match="catalog unavailable"):
        await release.run_controller_omnigent_step(
            "migrate", {**payload, "selectedRevision": 3}
        )
    await release.run_controller_omnigent_step("select", payload)
    assert await release.run_controller_omnigent_step(
        "migrate", {**payload, "selectedRevision": 3}
    ) == {"status": "aligned", "revision": 3}
    assert selected == [True]
    assert migrated == [3, 3]


@pytest.mark.asyncio
async def test_controller_omnigent_reconciles_selection_before_lost_receipt(
    tmp_path, monkeypatch
):
    from moonmind.workflows.skills.omnigent_release import OmnigentRelease

    state = tmp_path / "deployment-state"
    monkeypatch.setenv(
        "MOONMIND_DEPLOYMENT_DESIRED_STATE_ENV_FILE", str(state / ".env.deploy")
    )
    monkeypatch.setenv(
        "MOONMIND_DEPLOYMENT_DESIRED_STATE_JSON_FILE", str(state / "desired-state.json")
    )
    monkeypatch.setenv("MOONMIND_DEPLOYMENT_LOCK_DIR", str(state / "locks"))
    calls = []

    async def select(runner, owner, image):
        calls.append(owner)
        recorded = OmnigentRelease(
            revision=len(calls),
            server_image_ref="example/server@sha256:" + "a" * 64,
            host_image_refs={"shared": "example/host@sha256:" + "b" * 64},
            updated_at="2026-10-01T07:00:00Z",
            updated_by=owner,
        )
        await release._omnigent_release_store().merge(
            env_updates=recorded.to_env(),
            json_updates={"omnigentRelease": recorded.to_record()},
        )
        return {
            "status": "advanced",
            "revision": recorded.revision,
            "serverImageRef": recorded.server_image_ref,
            "hostImageRefs": recorded.host_image_refs,
        }

    monkeypatch.setattr(release, "select_omnigent", select)
    original_write = release.write_record
    interrupted = []

    def lose_receipt(path, value):
        if path.name == "selection.json" and not interrupted:
            interrupted.append(True)
            raise OSError("selection acknowledgment interrupted")
        original_write(path, value)

    monkeypatch.setattr(release, "write_record", lose_receipt)
    payload = {
        "operationId": "lost-selection-receipt",
        "controllerCapabilities": [
            "active-journal-transition", "unversioned-routing-cutover",
            "controller-handoff",
        ],
        "moonmindImage": "example/moonmind@sha256:selected",
        "target": {
            "project": "moonmind-test",
            "projectDir": "/host/repo",
            "composeFiles": ["docker-compose.yaml"],
        },
    }
    with pytest.raises(OSError, match="acknowledgment interrupted"):
        await release.run_controller_omnigent_step("select", payload)
    recovered = await release.run_controller_omnigent_step("select", payload)
    assert recovered["revision"] == 1
    assert calls == ["controller:lost-selection-receipt"]
    assert await release.run_controller_omnigent_step("select", payload) == recovered


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["select", "migrate"])
async def test_old_controller_callback_refuses_before_release_state_access(monkeypatch, phase):
    """An old owner the requested release's controller could not replace."""
    def mutable_release_store():
        pytest.fail("An owner without journal transition support reached release state")

    handoffs = []

    def unavailable(payload):
        handoffs.append(payload["operationId"])
        return {"status": "unavailable", "reason": "other deployment work is open"}

    monkeypatch.setattr(release, "_omnigent_release_store", mutable_release_store)
    monkeypatch.setattr(release, "hand_off_controller", unavailable)
    old_request = {
        "operationId": "installed-old-controller",
        "moonmindImage": "example/moonmind@sha256:new",
        "target": {"project": "moonmind-test", "projectDir": "/installed/repo",
                   "composeFiles": ["docker-compose.yaml"]},
    }
    with pytest.raises(RuntimeError, match="updated MoonMind checkout") as failure:
        await release.run_controller_omnigent_step(phase, old_request)
    assert "./tools/update-moonmind.sh" in str(failure.value)
    assert "active-journal-transition" in str(failure.value)
    # Only selection runs before anything changes, so only it hands off.
    assert handoffs == (["installed-old-controller"] if phase == "select" else [])
    assert ("other deployment work is open" in str(failure.value)) is (phase == "select")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "capabilities",
    [[], ["active-journal-transition", "request-identity", "unversioned-routing-cutover"]],
)
async def test_selection_hands_an_old_controllers_operation_to_this_release(
    monkeypatch, capabilities
):
    """A controller installed before handoff upgrades through its own update."""
    def mutable_release_store():
        pytest.fail("A replaced owner's callback reached release state")

    monkeypatch.setattr(release, "_omnigent_release_store", mutable_release_store)
    monkeypatch.setattr(
        release, "hand_off_controller",
        lambda payload: {"status": "handed-off", "image": "sha256:requested"},
    )
    request = {
        "operationId": "installed-old-controller",
        "controllerCapabilities": capabilities,
        "moonmindImage": "example/moonmind:latest",
        "target": {"project": "moonmind-test", "projectDir": "/installed/repo",
                   "composeFiles": ["docker-compose.yaml"]},
    }
    with pytest.raises(RuntimeError, match="resumes it"):
        await release.run_controller_omnigent_step("select", request)


@pytest.mark.asyncio
async def test_capable_old_controller_still_selects_when_handoff_is_unavailable(
    tmp_path, monkeypatch
):
    state = tmp_path / "deployment-state"
    monkeypatch.setenv(
        "MOONMIND_DEPLOYMENT_DESIRED_STATE_ENV_FILE", str(state / ".env.deploy")
    )
    monkeypatch.setenv("MOONMIND_DEPLOYMENT_LOCK_DIR", str(state / "locks"))
    monkeypatch.setattr(
        release, "hand_off_controller",
        lambda payload: {"status": "unavailable", "reason": "no installed controller"},
    )

    async def select(runner, owner, image):
        return {"status": "advanced", "revision": 4}

    monkeypatch.setattr(release, "select_omnigent", select)
    request = {
        "operationId": "capable-old-controller",
        "controllerCapabilities": [
            "active-journal-transition", "request-identity", "unversioned-routing-cutover",
        ],
        "moonmindImage": "example/moonmind@sha256:new",
        "target": {"project": "moonmind-test", "projectDir": "/installed/repo",
                   "composeFiles": ["docker-compose.yaml"]},
    }
    assert await release.run_controller_omnigent_step("select", request) == {
        "status": "advanced", "revision": 4,
    }


@pytest.mark.parametrize("outcome", ["receipt", "no-receipt"])
def test_handoff_runs_this_images_controller_lifecycle(tmp_path, monkeypatch, outcome):
    bootstrap = tmp_path / "bootstrap.py"
    bootstrap.write_text(
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "assert args[0] == 'handoff'\n"
        "assert args[args.index('--state-dir') + 1] == '/deployment/controller'\n"
        "assert args[args.index('--operation') + 1] == 'ui-op'\n"
        "assert args[args.index('--image') + 1] == 'example/moonmind:latest'\n"
        + (
            "print('compose output')\n"
            "print('MOONMIND_CONTROLLER_HANDOFF=' + json.dumps({'status': 'current'}))\n"
            if outcome == "receipt"
            else "print('docker unavailable', file=sys.stderr)\nsys.exit(3)\n"
        )
    )
    monkeypatch.setattr(release, "CONTROLLER_BOOTSTRAP", bootstrap)
    monkeypatch.setenv("MOONMIND_CONTROLLER_STATE_DIR", "/deployment/controller")
    receipt = release.hand_off_controller(
        {"operationId": "ui-op", "moonmindImage": "example/moonmind:latest"}
    )
    if outcome == "receipt":
        assert receipt == {"status": "current"}
    else:
        assert receipt["status"] == "unavailable"
        assert "exit 3" in receipt["reason"] and "docker unavailable" in receipt["reason"]


@pytest.mark.asyncio
async def test_controller_without_routing_cutover_is_refused_before_selection(
    monkeypatch,
):
    """Installing unversioned workers needs the owner that moves routing.

    An older controller would recreate them while Temporal still routes to
    the old Worker Deployment version. Refusing at selection fails the
    operation before any container changes, so the submitter retries with
    the requested release's controller.
    """

    def mutable_release_store():
        pytest.fail("An owner without the routing cutover reached release state")

    monkeypatch.setattr(release, "_omnigent_release_store", mutable_release_store)
    monkeypatch.setattr(
        release, "hand_off_controller",
        lambda payload: {"status": "unavailable", "reason": "no installed controller"},
    )
    request = {
        "operationId": "journal-capable-old-controller",
        "controllerCapabilities": ["active-journal-transition", "request-identity"],
        "moonmindImage": "example/moonmind@sha256:new",
        "target": {"project": "moonmind-test", "projectDir": "/installed/repo",
                   "composeFiles": ["docker-compose.yaml"]},
    }
    with pytest.raises(RuntimeError, match="unversioned-routing-cutover") as failure:
        await release.run_controller_omnigent_step("select", request)
    assert "active-journal-transition" not in str(failure.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["handed-off", "unavailable", "current"])
async def test_storage_copy_upgrades_an_owner_with_the_old_command_budget(
    monkeypatch, status
):
    handoffs = []

    def handoff(payload):
        handoffs.append(payload["operationId"])
        return {"status": status, "reason": "test handoff outcome"}

    def no_copy(payload):
        pytest.fail("An old controller reached the storage copy")

    monkeypatch.setattr(release, "hand_off_controller", handoff)
    monkeypatch.setattr(release, "controller_release_runner", no_copy)
    with pytest.raises(RuntimeError, match="controller"):
        await release.controller_storage_cli(
            "storage-prepare",
            {
                "operationId": "old-storage-owner",
                "moonmindImage": "candidate",
                "controllerCapabilities": ["controller-handoff"],
            },
        )
    assert handoffs == ["old-storage-owner"]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["storage-prepare", "storage-observe"])
async def test_storage_cli_uses_the_capable_owner_and_resolved_image(
    tmp_path, monkeypatch, capsys, phase
):
    from moonmind.workflows.skills import omnigent_release, storage_migration

    @asynccontextmanager
    async def lock():
        yield

    def no_handoff(payload):
        pytest.fail("A capable storage owner tried to hand off again")

    runner = object()

    def make_runner(payload):
        assert payload["moonmindImage"] == "resolved-release"
        return runner

    async def prepare(actual_runner, docker, payload, directory, *, observe_only):
        assert actual_runner is runner and docker is release.docker
        assert directory == tmp_path / "storage-transfers"
        assert observe_only == (phase == "storage-observe")
        return {"status": "prepared", "verifiedObjects": 3}

    monkeypatch.setattr(omnigent_release, "_deployment_lock", lock)
    monkeypatch.setattr(storage_migration, "prepare_compose_storage", prepare)
    monkeypatch.setattr(release, "state_root", lambda: tmp_path / "release-jobs")
    monkeypatch.setattr(release, "controller_release_runner", make_runner)
    monkeypatch.setattr(release, "hand_off_controller", no_handoff)
    assert (
        await release.controller_storage_cli(
            phase,
            {
                "operationId": "capable-storage-owner",
                "moonmindImage": "submitted-latest",
                "resolvedMoonmindImage": "resolved-release",
                "controllerCapabilities": (
                    ["storage-transfer-budget"] if phase == "storage-prepare" else []
                ),
            },
        )
        == 0
    )
    assert '"verifiedObjects": 3' in capsys.readouterr().err
