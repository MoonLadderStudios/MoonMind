from __future__ import annotations

import asyncio
import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

import pytest

from moonmind.workflows.skills import deployment_execution
from moonmind.workflows.skills.deployment_execution import (
    FileDeploymentUpdateLockManager,
    FileDesiredStateStore,
    HostDockerComposeRunner,
    TemporalDeploymentEvidenceWriter,
    _compose_up_target_services,
    _docker_desktop_host_path,
    _ensure_command_succeeded,
    _is_host_absolute_path,
    _is_wsl_distro_path,
    _remap_host_compose_path,
    _service_is_excluded,
    _service_name_matches,
    _tail_text,
)
from moonmind.workflows.skills.tool_plan_contracts import ToolFailure


@pytest.mark.asyncio
async def test_file_stack_lock_rejects_second_process_boundary_acquire(tmp_path) -> None:
    manager = FileDeploymentUpdateLockManager(lock_dir=str(tmp_path / "locks"))
    lease = await manager.acquire("moonmind")

    try:
        with pytest.raises(ToolFailure) as exc_info:
            await manager.acquire("moonmind")
    finally:
        await lease.release()

    assert exc_info.value.error_code == "DEPLOYMENT_LOCKED"
    assert exc_info.value.details["failureClass"] == "deployment_lock_unavailable"
    assert (tmp_path / "locks" / "moonmind.lock").exists()
    async with await manager.acquire("moonmind"):
        pass


@pytest.mark.asyncio
async def test_file_stack_lock_waits_out_a_bounded_background_owner(tmp_path) -> None:
    """A routine background sweep must not fail an operator's update.

    The same stack lock serializes deployment updates and the bounded
    observation sweeps that run in every deployment worker. A release lost
    all three of its attempts to those sweeps within six seconds, so an
    update the operator asked for failed while nothing was updating. A
    caller that declares a wait budget waits the holder out.
    """
    manager = FileDeploymentUpdateLockManager(lock_dir=str(tmp_path / "locks"))
    background = await manager.acquire("moonmind")

    async def _release_soon() -> None:
        await asyncio.sleep(0.2)
        await background.release()

    async with asyncio.TaskGroup() as releases:
        releases.create_task(_release_soon())
        lease = await manager.acquire("moonmind", wait_seconds=10)
    await lease.release()


@pytest.mark.asyncio
async def test_file_stack_lock_reports_contention_once_the_wait_expires(
    tmp_path,
) -> None:
    manager = FileDeploymentUpdateLockManager(lock_dir=str(tmp_path / "locks"))
    holder = await manager.acquire("moonmind")

    try:
        with pytest.raises(ToolFailure) as exc_info:
            await manager.acquire("moonmind", wait_seconds=0.2)
    finally:
        await holder.release()

    assert exc_info.value.error_code == "DEPLOYMENT_LOCKED"
    assert exc_info.value.retryable is True
    assert exc_info.value.details["failureClass"] == "deployment_lock_unavailable"


@pytest.mark.asyncio
async def test_file_stack_lock_keeps_nonblocking_acquire_for_background_owners(
    tmp_path,
) -> None:
    """Sweeps must yield to an update immediately, never queue behind it."""
    manager = FileDeploymentUpdateLockManager(lock_dir=str(tmp_path / "locks"))
    holder = await manager.acquire("moonmind")
    started = asyncio.get_running_loop().time()

    try:
        with pytest.raises(ToolFailure):
            await manager.acquire("moonmind")
    finally:
        await holder.release()

    assert asyncio.get_running_loop().time() - started < 0.2


def test_update_lock_wait_outlasts_every_bounded_background_owner() -> None:
    """The wait is derived from the longest bounded hold, not guessed."""
    assert (
        deployment_execution.DEPLOYMENT_UPDATE_LOCK_WAIT_SECONDS
        > deployment_execution.DEPLOYMENT_MAINTENANCE_PASS_TIMEOUT_SECONDS
        > deployment_execution.DEPLOYMENT_AVAILABILITY_SWEEP_TIMEOUT_SECONDS
    )


@pytest.mark.asyncio
async def test_file_stack_lock_rejects_path_traversal_stack_name(tmp_path) -> None:
    manager = FileDeploymentUpdateLockManager(lock_dir=str(tmp_path / "locks"))

    with pytest.raises(ToolFailure) as exc_info:
        await manager.acquire("../moonmind")

    assert exc_info.value.error_code == "INVALID_STACK_NAME"
    assert not (tmp_path / "locks").exists()


@pytest.mark.asyncio
async def test_file_stack_lock_does_not_steal_legacy_owner_from_pid_or_age(tmp_path) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock_path = lock_dir / "moonmind.lock"
    lock_path.write_text(
        json.dumps(
            {
                "stack": "moonmind",
                "pid": 999999999,
                "createdAt": (
                    datetime.now(UTC) - timedelta(hours=7)
                ).isoformat().replace("+00:00", "Z"),
            },
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    manager = FileDeploymentUpdateLockManager(lock_dir=str(lock_dir))

    with pytest.raises(ToolFailure) as error:
        await manager.acquire("moonmind")
    assert error.value.details["failureClass"] == "legacy_deployment_owner"
    assert json.loads(lock_path.read_text())["pid"] == 999999999


@pytest.mark.asyncio
async def test_file_desired_state_store_writes_compose_env_and_audit_json(
    tmp_path,
) -> None:
    env_file = tmp_path / "state" / ".env.deploy"
    json_file = tmp_path / "state" / "desired-state.json"
    store = FileDesiredStateStore(
        env_file_path=str(env_file),
        json_file_path=str(json_file),
    )

    ref = await store.persist(
        {
            "stack": "moonmind",
            "imageRepository": "ghcr.io/moonladderstudios/moonmind",
            "requestedReference": "stable",
            "resolvedDigest": "sha256:" + "b" * 64,
            "reason": "Operator requested stable",
            "operator": "admin@example.com",
            "createdAt": "2026-04-26T00:00:00Z",
            "sourceRunId": "depupd_123",
        }
    )

    assert ref == f"file:{env_file}"
    env_text = env_file.read_text(encoding="utf-8")
    assert (
        'MOONMIND_IMAGE="ghcr.io/moonladderstudios/moonmind@sha256:'
        + "b" * 64
        + '"'
    ) in env_text
    assert (
        'MOONMIND_IMAGE_REQUESTED="ghcr.io/moonladderstudios/moonmind:stable"'
        in env_text
    )
    assert 'MOONMIND_DEPLOYMENT_RUN_ID="depupd_123"' in env_text
    audit = json.loads(json_file.read_text(encoding="utf-8"))
    assert audit["stack"] == "moonmind"
    assert audit["operator"] == "admin@example.com"
    assert audit["reason"] == "Operator requested stable"


@pytest.mark.asyncio
async def test_file_desired_state_store_normalizes_replaced_file_permissions(
    tmp_path,
    monkeypatch,
) -> None:
    env_file = tmp_path / "state" / ".env.deploy"
    json_file = tmp_path / "state" / "desired-state.json"
    json_file.parent.mkdir(parents=True)
    parent_stat = json_file.parent.stat()
    chown_calls: list[tuple[str, int, int]] = []

    monkeypatch.setattr(
        "moonmind.workflows.skills.deployment_execution.os.geteuid",
        lambda: 0,
        raising=False,
    )
    monkeypatch.setattr(
        "moonmind.workflows.skills.deployment_execution.os.chown",
        lambda path, uid, gid: chown_calls.append((str(path), uid, gid)),
        raising=False,
    )
    store = FileDesiredStateStore(
        env_file_path=str(env_file),
        json_file_path=str(json_file),
    )

    await store.persist(
        {
            "stack": "moonmind",
            "imageRepository": "ghcr.io/moonladderstudios/moonmind",
            "requestedReference": "stable",
            "sourceRunId": "depupd_123",
        }
    )

    assert stat.S_IMODE(json_file.stat().st_mode) == 0o664
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o664
    assert (str(json_file), parent_stat.st_uid, parent_stat.st_gid) in chown_calls
    assert (str(env_file), parent_stat.st_uid, parent_stat.st_gid) in chown_calls


@pytest.mark.asyncio
async def test_file_desired_state_store_quotes_compose_env_values(tmp_path) -> None:
    env_file = tmp_path / "state" / ".env.deploy"
    json_file = tmp_path / "state" / "desired-state.json"
    store = FileDesiredStateStore(
        env_file_path=str(env_file),
        json_file_path=str(json_file),
    )

    await store.persist(
        {
            "stack": "moonmind",
            "imageRepository": "ghcr.io/moonladderstudios/moonmind",
            "requestedReference": 'stable"quoted',
            "sourceRunId": "depupd_$123#tag",
        }
    )

    env_text = env_file.read_text(encoding="utf-8")
    assert (
        'MOONMIND_IMAGE="ghcr.io/moonladderstudios/moonmind:stable\\"quoted"'
        in env_text
    )
    assert 'MOONMIND_DEPLOYMENT_RUN_ID="depupd_$123#tag"' in env_text


def test_up_target_services_ignores_option_values() -> None:
    # ``--pull never`` stages nothing by itself: ``never`` is the option's
    # value, not a service to reconcile, exclude, or mistake for a one-shot.
    args = ("docker", "compose", "up", "-d", "--pull", "never", "--no-build")
    assert _compose_up_target_services(args) == ()
    assert _compose_up_target_services((*args, "api")) == ("api",)


def test_service_exclusion_matches_compose_container_names() -> None:
    excluded = {"temporal-worker-deployment-control"}

    assert _service_is_excluded(
        "moonmind-temporal-worker-deployment-control-1",
        excluded,
    )
    assert _service_is_excluded(
        "moonmind_temporal-worker-deployment-control_1",
        excluded,
    )
    assert not _service_is_excluded("moonmind-api-1", excluded)


@pytest.mark.parametrize(
    "candidate",
    [
        "moonmind-api-1",
        "moonmind_api_1",
        "api-1",
        "api_1",
        "api",
    ],
)
def test_service_name_matches_compose_service_tokens(candidate: str) -> None:
    assert _service_name_matches(candidate, "api") is True


@pytest.mark.parametrize(
    "candidate",
    [
        "moonmind-api-gateway-1",
        "moonmind_api_gateway_1",
        "api-gateway-1",
        "worker-api-sidecar-1",
    ],
)
def test_service_name_does_not_match_service_prefixes(candidate: str) -> None:
    assert _service_name_matches(candidate, "api") is False


def test_host_alias_replaces_broken_symlink(tmp_path) -> None:
    local_dir = tmp_path / "workspace" / "host_project"
    local_dir.mkdir(parents=True)
    host_dir = tmp_path / "host" / "MoonMind"
    host_dir.parent.mkdir(parents=True)
    # Install a broken symlink pointing nowhere.
    host_dir.symlink_to(tmp_path / "missing", target_is_directory=True)
    assert host_dir.is_symlink()
    assert not host_dir.exists()

    runner = HostDockerComposeRunner(
        project_dir=str(host_dir),
        local_project_dir=str(local_dir),
    )
    runner._ensure_host_project_read_alias()

    assert host_dir.is_symlink()
    assert host_dir.resolve() == local_dir.resolve()


def test_host_alias_fails_when_existing_path_targets_other_checkout(tmp_path) -> None:
    local_dir = tmp_path / "workspace" / "host_project"
    local_dir.mkdir(parents=True)
    other_dir = tmp_path / "other_project"
    other_dir.mkdir()
    host_dir = tmp_path / "host" / "MoonMind"
    host_dir.parent.mkdir(parents=True)
    # Pre-existing directory at the alias path that does not match the checkout.
    host_dir.mkdir()
    (host_dir / "marker").write_text("foreign", encoding="utf-8")

    runner = HostDockerComposeRunner(
        project_dir=str(host_dir),
        local_project_dir=str(local_dir),
    )

    with pytest.raises(ToolFailure) as exc_info:
        runner._ensure_host_project_read_alias()

    assert exc_info.value.error_code == "POLICY_VIOLATION"
    assert exc_info.value.details["failureClass"] == "policy_violation"
    # The pre-existing foreign directory must be left untouched.
    assert (host_dir / "marker").read_text(encoding="utf-8") == "foreign"


def test_host_alias_is_idempotent_when_already_aliased(tmp_path) -> None:
    local_dir = tmp_path / "workspace" / "host_project"
    local_dir.mkdir(parents=True)
    host_dir = tmp_path / "host" / "MoonMind"

    runner = HostDockerComposeRunner(
        project_dir=str(host_dir),
        local_project_dir=str(local_dir),
    )
    runner._ensure_host_project_read_alias()
    # Second call must not fail when the alias already resolves to the checkout.
    runner._ensure_host_project_read_alias()

    assert host_dir.is_symlink()
    assert host_dir.resolve() == local_dir.resolve()


def test_compose_config_validation_failure_has_normalized_class() -> None:
    with pytest.raises(ToolFailure) as exc_info:
        _ensure_command_succeeded("config", {"status": "invalid"})

    assert exc_info.value.error_code == "DEPLOYMENT_COMMAND_FAILED"
    assert exc_info.value.details["failureClass"] == "compose_config_validation_failure"


@pytest.mark.parametrize(
    ("phase", "stderr", "expected_class"),
    [
        (
            "pull updater",
            "failed to connect to the docker API at tcp://docker-proxy:2375: "
            "lookup docker-proxy on 127.0.0.11:53: no such host",
            "runner_unavailable",
        ),
        (
            "pull",
            "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
            "Is the docker daemon running?",
            "runner_unavailable",
        ),
        (
            "pull updater",
            'Error response from daemon: Head "https://ghcr.io/v2/moonmind/manifests/latest": '
            "unauthorized: authentication required",
            "image_pull_failure",
        ),
    ],
)
def test_updater_pull_failure_reports_its_actual_failure_class(
    phase: str, stderr: str, expected_class: str
) -> None:
    result = {"exitCode": 1, "stdout": "", "stderr": stderr}

    with pytest.raises(ToolFailure) as exc_info:
        _ensure_command_succeeded(phase, result)

    failure = exc_info.value
    assert failure.error_code == "DEPLOYMENT_COMMAND_FAILED"
    assert failure.details["failureClass"] == expected_class
    assert failure.details["phase"] == phase
    assert failure.details["result"] == result


def test_one_shot_service_failure_has_normalized_class() -> None:
    with pytest.raises(ToolFailure) as exc_info:
        _ensure_command_succeeded("one-shot service init-db", {"exitCode": 2})

    assert exc_info.value.error_code == "DEPLOYMENT_COMMAND_FAILED"
    assert exc_info.value.details["failureClass"] == "one_shot_service_failure"


def test_tail_text_returns_empty_for_non_positive_limit() -> None:
    payload = b"abcdef"

    assert _tail_text(payload, max_chars=0) == ""
    assert _tail_text(payload, max_chars=-3) == ""


@pytest.mark.parametrize(
    "value,expected",
    [
        ("/host/repo", True),
        ("relative/path", False),
        ("", False),
        ("C:\\repo", True),
        ("c:/repo", True),
        ("\\\\server\\share", True),
    ],
)
def test_is_host_absolute_path_handles_windows_paths(value: str, expected: bool):
    from pathlib import PurePosixPath

    assert _is_host_absolute_path(value) is expected
    # Path-like values should also work
    if value:
        assert _is_host_absolute_path(PurePosixPath(value)) is _is_host_absolute_path(value)


def test_remap_host_compose_path_preserves_subpath_under_host_dir(tmp_path):
    from pathlib import Path

    host_dir = Path("/host/repo")
    local_dir = tmp_path / "host_project"
    local_dir.mkdir()
    nested = local_dir / "deploy"
    nested.mkdir()
    compose = nested / "docker-compose.prod.yaml"
    compose.write_text("services: {}\n", encoding="utf-8")

    remapped = _remap_host_compose_path(
        Path("/host/repo/deploy/docker-compose.prod.yaml"),
        host_dir,
        local_dir,
    )
    assert remapped == compose


def test_remap_host_compose_path_falls_back_to_basename_when_unrelated(tmp_path):
    from pathlib import Path

    host_dir = Path("/host/repo")
    local_dir = tmp_path / "host_project"
    local_dir.mkdir()

    remapped = _remap_host_compose_path(
        Path("/elsewhere/docker-compose.yaml"),
        host_dir,
        local_dir,
    )
    assert remapped == local_dir / "docker-compose.yaml"


def test_compose_base_command_remaps_subpath_for_host_compose_file(tmp_path):
    """Absolute host compose paths must resolve into the local mount with subpath intact."""

    local_dir = tmp_path / "host_project"
    nested = local_dir / "deploy"
    nested.mkdir(parents=True)
    compose = nested / "docker-compose.prod.yaml"
    compose.write_text("services: {}\n", encoding="utf-8")

    runner = HostDockerComposeRunner(
        project_dir="/host/repo",
        compose_file="/host/repo/deploy/docker-compose.prod.yaml",
        project_name="moonmind",
        local_project_dir=str(local_dir),
    )
    command = runner._compose_base_command()
    assert command[-2] == "-f"
    assert command[-1] == str(compose)
    assert command[5] == "/host/repo"


def test_compose_base_command_accepts_windows_host_paths(tmp_path):
    """Worker on Linux must treat Windows drive-letter host paths as absolute."""

    local_dir = tmp_path / "host_project"
    local_dir.mkdir()
    compose = local_dir / "docker-compose.yaml"
    compose.write_text("services: {}\n", encoding="utf-8")

    runner = HostDockerComposeRunner(
        project_dir="C:\\Users\\dev\\MoonMind",
        compose_file="C:\\Users\\dev\\MoonMind\\docker-compose.yaml",
        project_name="moonmind",
        local_project_dir=str(local_dir),
    )
    command = runner._compose_base_command()
    assert command[5] == "C:\\Users\\dev\\MoonMind"
    assert command[-1] == str(compose)


def test_compose_base_command_uses_env_file_when_desired_state_exists(tmp_path):
    compose = tmp_path / "docker-compose.yaml"
    compose.write_text("services: {}\n", encoding="utf-8")
    env_file = tmp_path / ".env.deploy"
    env_file.write_text("MOONMIND_IMAGE=example/app:tag\n", encoding="utf-8")

    runner = HostDockerComposeRunner(
        project_dir=str(tmp_path),
        env_file=str(env_file),
    )

    command = runner._compose_base_command()

    assert command[-2:] == ["--env-file", str(env_file)]


@pytest.mark.asyncio
async def test_host_compose_runner_returns_bounded_command_output_tails(
    tmp_path, monkeypatch
):
    compose = tmp_path / "docker-compose.yaml"
    compose.write_text("services: {}\n", encoding="utf-8")
    captured: dict[str, Any] = {}

    class FakeProcess:
        returncode = 0

        async def communicate(self):
            return b"0123456789abcdefTAIL", b"compose stderr tail"

    async def fake_create_subprocess_exec(
        *args: str,
        cwd: str,
        env: Mapping[str, str],
        stdout: Any,
        stderr: Any,
    ):
        captured["args"] = args
        captured["cwd"] = cwd
        captured["env"] = env
        captured["stdout"] = stdout
        captured["stderr"] = stderr
        return FakeProcess()

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", fake_create_subprocess_exec
    )
    runner = HostDockerComposeRunner(project_dir=str(tmp_path))

    result = await runner._run_compose_command(
        ("docker", "compose", "ps"),
        max_stdout_chars=8,
        max_stderr_chars=8,
    )

    assert result["exitCode"] == 0
    assert result["stdout"] == "cdefTAIL"
    assert result["stderr"] == "err tail"
    assert result["command"][-1] == "ps"
    assert captured["cwd"] == str(tmp_path)


@pytest.mark.asyncio
async def test_host_compose_runner_aliases_host_project_path_for_file_reads(
    tmp_path, monkeypatch
):
    local_dir = tmp_path / "workspace" / "host_project"
    local_dir.mkdir(parents=True)
    compose = local_dir / "docker-compose.yaml"
    compose.write_text(
        "services:\n"
        "  api:\n"
        "    image: example/app:latest\n"
        "    env_file:\n"
        "      - .env\n",
        encoding="utf-8",
    )
    dotenv = local_dir / ".env"
    dotenv.write_text("POSTGRES_PASSWORD=secret\n", encoding="utf-8")
    host_dir = tmp_path / "host" / "MoonMind"
    captured: dict[str, Any] = {}

    class FakeProcess:
        returncode = 0

        async def communicate(self):
            return b"ok", b""

    async def fake_create_subprocess_exec(
        *args: str,
        cwd: str,
        env: Mapping[str, str],
        stdout: Any,
        stderr: Any,
    ):
        captured["args"] = args
        captured["cwd"] = cwd
        assert (host_dir / ".env").read_text(encoding="utf-8") == (
            "POSTGRES_PASSWORD=secret\n"
        )
        return FakeProcess()

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", fake_create_subprocess_exec
    )
    runner = HostDockerComposeRunner(
        project_dir=str(host_dir),
        local_project_dir=str(local_dir),
    )

    result = await runner._run_compose_command(("docker", "compose", "up", "-d"))

    assert result["exitCode"] == 0
    assert host_dir.is_symlink()
    assert host_dir.resolve() == local_dir
    assert captured["cwd"] == str(local_dir)
    assert "--project-directory" in captured["args"]
    assert str(host_dir) in captured["args"]


@pytest.mark.asyncio
async def test_host_compose_runner_rewrites_windows_bind_sources_via_resolved_config(
    tmp_path, monkeypatch
):
    local_dir = tmp_path / "workspace" / "host_project"
    local_dir.mkdir(parents=True)
    (local_dir / "docker-compose.yaml").write_text(
        "services:\n"
        "  api:\n"
        "    image: example/app:latest\n"
        "    env_file:\n"
        "      - .env\n",
        encoding="utf-8",
    )
    (local_dir / ".env").write_text("POSTGRES_PASSWORD=secret\n", encoding="utf-8")
    calls: list[tuple[str, ...]] = []
    generated_compose: dict[str, Any] = {}

    class FakeProcess:
        returncode = 0

        def __init__(self, stdout: bytes = b"ok") -> None:
            self._stdout = stdout

        async def communicate(self):
            return self._stdout, b""

    async def fake_create_subprocess_exec(
        *args: str,
        cwd: str,
        env: Mapping[str, str],
        stdout: Any,
        stderr: Any,
    ):
        calls.append(args)
        if args[-2:] == ("config", "json") or args[-2:] == ("--format", "json"):
            payload = {
                "services": {
                    "api": {
                        "image": "example/app:latest",
                        "volumes": [
                            {
                                "type": "bind",
                                "source": str(local_dir / "moonmind"),
                                "target": "/app/moonmind",
                            }
                        ],
                    }
                }
            }
            return FakeProcess(json.dumps(payload).encode("utf-8"))
        compose_path = Path(args[args.index("-f") + 1])
        generated_compose.update(json.loads(compose_path.read_text(encoding="utf-8")))
        return FakeProcess()

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", fake_create_subprocess_exec
    )
    runner = HostDockerComposeRunner(
        project_dir="D:\\code\\MoonMind",
        local_project_dir=str(local_dir),
    )

    result = await runner._run_compose_command(("docker", "compose", "up", "-d"))

    assert result["exitCode"] == 0
    assert len(calls) == 2
    assert calls[0][calls[0].index("--project-directory") + 1] == str(local_dir)
    assert calls[1][calls[1].index("--project-directory") + 1] == str(local_dir)
    volume = generated_compose["services"]["api"]["volumes"][0]
    assert volume["source"] == "/run/desktop/mnt/host/d/code/MoonMind/moonmind"
    assert volume["bind"]["create_host_path"] is False


@pytest.mark.asyncio
async def test_host_compose_runner_sets_requested_image_with_env_file(
    tmp_path, monkeypatch
):
    compose = tmp_path / "docker-compose.yaml"
    compose.write_text("services: {}\n", encoding="utf-8")
    env_file = tmp_path / ".env.deploy"
    env_file.write_text("MOONMIND_IMAGE=example/app@sha256:abc\n", encoding="utf-8")
    captured: dict[str, Any] = {}

    class FakeProcess:
        returncode = 0

        async def communicate(self):
            return b"ok", b""

    async def fake_create_subprocess_exec(
        *args: str,
        cwd: str,
        env: Mapping[str, str],
        stdout: Any,
        stderr: Any,
    ):
        captured["args"] = args
        captured["env"] = env
        return FakeProcess()

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", fake_create_subprocess_exec
    )
    runner = HostDockerComposeRunner(
        project_dir=str(tmp_path),
        env_file=str(env_file),
    )

    await runner._run_compose_command(
        ("docker", "compose", "pull"),
        requested_image="example/app:stable",
    )

    assert "--env-file" in captured["args"]
    assert captured["env"].get("MOONMIND_IMAGE") == "example/app:stable"


@pytest.mark.asyncio
async def test_temporal_deployment_evidence_writer_persists_json_artifact() -> None:
    class FakeArtifact:
        artifact_id = "artifact-123"

    class FakeArtifactService:
        def __init__(self) -> None:
            self.created: dict[str, Any] | None = None
            self.completed: dict[str, Any] | None = None

        async def create(self, **kwargs: Any):
            self.created = kwargs
            return FakeArtifact(), object()

        async def write_complete(self, **kwargs: Any):
            self.completed = kwargs
            return FakeArtifact()

    service = FakeArtifactService()
    writer = TemporalDeploymentEvidenceWriter(
        artifact_service=service,
        principal="system:deployment",
        execution_ref={"workflow_id": "wf", "run_id": "run"},
    )

    ref = await writer.write("verification", {"status": "SUCCEEDED"})

    assert ref == "artifact-123"
    assert service.created is not None
    assert service.created["metadata_json"]["deploymentEvidenceKind"] == "verification"
    assert service.completed is not None
    payload = json.loads(service.completed["payload"].decode("utf-8"))
    assert payload["status"] == "SUCCEEDED"


@pytest.mark.asyncio
async def test_host_compose_runner_parses_full_json_stdout_with_stderr_warning(
    tmp_path, monkeypatch
):
    compose = tmp_path / "docker-compose.yaml"
    compose.write_text("services: {}\n", encoding="utf-8")
    calls: list[tuple[str, ...]] = []
    large_service_record = {
        "Service": "api",
        "State": "running",
        "Labels": "x" * 22000,
    }
    images_record = {
        "Service": "api",
        "Repository": "ghcr.io/moonladderstudios/moonmind",
        "Tag": "latest",
    }

    class FakeProcess:
        returncode = 0

        def __init__(self, stdout: bytes, stderr: bytes) -> None:
            self._stdout = stdout
            self._stderr = stderr

        async def communicate(self):
            return self._stdout, self._stderr

    async def fake_create_subprocess_exec(
        *args: str,
        cwd: str,
        env: Mapping[str, str],
        stdout: Any,
        stderr: Any,
    ):
        calls.append(args)
        if args[-3:] == ("config", "--format", "json"):
            payload = json.dumps(
                {
                    "services": {
                        "api": {
                            "image": "ghcr.io/moonladderstudios/moonmind:latest"
                        },
                        "worker": {
                            "image": "ghcr.io/moonladderstudios/moonmind:latest"
                        },
                    }
                }
            )
        elif args[-2:] == ("config", "--services"):
            payload = "api\nworker\n"
        elif args[-3:] == ("images", "--format", "json"):
            payload = json.dumps(images_record) + "\n"
        else:
            payload = json.dumps(large_service_record) + "\n"
        return FakeProcess(
            payload.encode("utf-8"),
            b'time="2026-05-13T16:37:34Z" level=warning msg="diagnostic"\n',
        )

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", fake_create_subprocess_exec
    )
    runner = HostDockerComposeRunner(project_dir=str(tmp_path))

    state = await runner.capture_state(stack="moonmind", phase="before")

    assert state["services"] == [large_service_record]
    assert state["images"] == [images_record]
    assert state["configuredServices"] == ("api", "worker")
    assert state["configuredServiceImages"] == {
        "api": "ghcr.io/moonladderstudios/moonmind:latest",
        "worker": "ghcr.io/moonladderstudios/moonmind:latest",
    }
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_host_compose_runner_invalid_json_stdout_is_tool_failure(
    tmp_path, monkeypatch
):
    compose = tmp_path / "docker-compose.yaml"
    compose.write_text("services: {}\n", encoding="utf-8")

    class FakeProcess:
        returncode = 0

        async def communicate(self):
            return (
                b"not json\n",
                b'time="2026-05-13T16:37:34Z" level=warning msg="diagnostic"\n',
            )

    async def fake_create_subprocess_exec(
        *args: str,
        cwd: str,
        env: Mapping[str, str],
        stdout: Any,
        stderr: Any,
    ):
        return FakeProcess()

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", fake_create_subprocess_exec
    )
    runner = HostDockerComposeRunner(project_dir=str(tmp_path))

    with pytest.raises(ToolFailure) as exc_info:
        await runner._run_compose_json(("ps", "--format", "json"))

    failure = exc_info.value
    assert failure.error_code == "DEPLOYMENT_COMMAND_FAILED"
    assert failure.message == "Deployment compose command returned invalid JSON."
    assert failure.details["failureClass"] == "compose_config_validation_failure"
    assert failure.details["stderr"]


@pytest.mark.asyncio
async def test_run_compose_json_failure_bounds_stderr_in_tool_failure(
    tmp_path, monkeypatch
):
    compose = tmp_path / "docker-compose.yaml"
    compose.write_text("services: {}\n", encoding="utf-8")
    huge_stderr = ("compose diagnostic line\n" * 5000).encode("utf-8")

    class FakeProcess:
        returncode = 1

        async def communicate(self):
            return b"", huge_stderr

    async def fake_create_subprocess_exec(
        *args: str,
        cwd: str,
        env: Mapping[str, str],
        stdout: Any,
        stderr: Any,
    ):
        return FakeProcess()

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", fake_create_subprocess_exec
    )
    runner = HostDockerComposeRunner(project_dir=str(tmp_path))

    with pytest.raises(ToolFailure) as exc_info:
        await runner._run_compose_json(("ps", "--format", "json"))

    failure = exc_info.value
    assert failure.error_code == "DEPLOYMENT_COMMAND_FAILED"
    assert failure.details["failureClass"] == "compose_config_validation_failure"
    embedded_result = failure.details["result"]
    assert len(embedded_result["stderr"]) <= 2000
    assert len(embedded_result["stderr"]) < len(huge_stderr)


@pytest.mark.parametrize(
    ("host_dir", "expected"),
    [
        (r"D:\code\MoonMind", "/run/desktop/mnt/host/d/code/MoonMind"),
        ("C:/Projects/Moon Mind", "/run/desktop/mnt/host/c/Projects/Moon Mind"),
        ("D:/", "/run/desktop/mnt/host/d"),
        ("/mnt/d/code/MoonMind", "/run/desktop/mnt/host/d/code/MoonMind"),
        ("/mnt/c/Users/test", "/run/desktop/mnt/host/c/Users/test"),
        ("/mnt/d", "/run/desktop/mnt/host/d"),
        ("/srv/moonmind", "/srv/moonmind"),
        ("/mnt/data", "/mnt/data"),
    ],
)
def test_checkout_bind_mapping_preserves_mount_options_and_other_sources(
    tmp_path, host_dir, expected
):
    runner = HostDockerComposeRunner(
        project_dir=host_dir, local_project_dir=str(tmp_path)
    )
    checkout = {
        "type": "bind",
        "source": str(tmp_path / "init_db"),
        "target": "/app/init_db",
        "read_only": True,
        "bind": {"create_host_path": True, "propagation": "rprivate"},
    }
    other = {"type": "bind", "source": "/data/shared", "target": "/shared"}
    neighbor = {"type": "bind", "source": str(tmp_path) + "-other", "target": "/other"}
    named = {"type": "volume", "source": "data", "target": "/data"}
    config = {"services": {"init-db": {"volumes": [checkout, other, neighbor, named]}}}

    rewritten = runner._rewrite_local_bind_sources_to_host(config)

    volumes = rewritten["services"]["init-db"]["volumes"]
    assert volumes[0] == {
        **checkout,
        "source": expected + "/init_db",
        "bind": {"create_host_path": False, "propagation": "rprivate"},
    }
    assert volumes[1:] == [other, neighbor, named]
    assert runner._host_bind_source_for_local_path(str(tmp_path)) == expected
    assert checkout["bind"]["create_host_path"] is True


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (r"D:\code\MoonMind", "/run/desktop/mnt/host/d/code/MoonMind"),
        ("C:/repo", "/run/desktop/mnt/host/c/repo"),
        ("/mnt/d/code/MoonMind", "/run/desktop/mnt/host/d/code/MoonMind"),
        ("/mnt/d", "/run/desktop/mnt/host/d"),
        ("/mnt/d/", "/run/desktop/mnt/host/d"),
        ("/mnt/c/Users/test", "/run/desktop/mnt/host/c/Users/test"),
        ("/srv/moonmind", None),
        ("/mnt/data", None),
        ("/mnt/d2/code", None),
        ("relative/path", None),
    ],
)
def test_desktop_host_path_translates_windows_and_wsl_distro_paths(path, expected):
    """WSL /mnt/<drive> paths are not daemon-visible; they need the same
    Desktop host rewrite as Windows drive paths. Longer /mnt/<name> mounts
    are genuine Linux paths and must pass through.

    Regression: a WSL checkout at /mnt/d/... launched updater containers
    with empty /workspace/deployment_state volumes, causing three silent
    FileNotFoundError deliveries and the generic exhaustion error.
    """
    assert _docker_desktop_host_path(path) == expected


@pytest.mark.parametrize(
    ("project_dir", "expected"),
    [
        (r"D:\code\MoonMind", True),
        ("C:/repo", True),
        ("/mnt/d/code/MoonMind", True),
        ("/mnt/c", True),
        ("/srv/moonmind", False),
        ("/mnt/data", False),
        ("/home/user/repo", False),
    ],
)
def test_desktop_rewrite_triggers_for_windows_and_wsl_project_dirs(
    tmp_path, project_dir, expected
):
    runner = HostDockerComposeRunner(
        project_dir=project_dir, local_project_dir=str(tmp_path)
    )
    assert runner._requires_desktop_host_rewrite() is expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/mnt/d/code/MoonMind", True),
        ("/mnt/c", True),
        ("/mnt/d/", True),
        (r"D:\code\MoonMind", False),
        ("/srv/moonmind", False),
        ("/mnt/data", False),
        ("/mnt/d2/code", False),
        ("relative/path", False),
    ],
)
def test_wsl_distro_path_matches_only_single_letter_mnt_mounts(path, expected):
    assert _is_wsl_distro_path(path) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("project_dir", "probe_result", "expected"),
    [
        # Windows drive paths are unambiguous Desktop signals: always rewrite.
        (r"D:\code\MoonMind", False, True),
        (r"D:\code\MoonMind", None, True),
        # WSL shapes rewrite on Desktop-confirmed or unknown daemons, and keep
        # the POSIX namespace on a confirmed native Linux daemon.
        ("/mnt/d/code/MoonMind", True, True),
        ("/mnt/d/code/MoonMind", None, True),
        ("/mnt/d/code/MoonMind", False, False),
        # Native Linux paths never rewrite regardless of the daemon.
        ("/srv/moonmind", False, False),
        ("/srv/moonmind", True, False),
    ],
)
async def test_desktop_rewrite_decision_uses_daemon_signal_for_wsl(
    tmp_path, monkeypatch, project_dir, probe_result, expected
):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        "moonmind.workflows.skills.deployment_execution._probe_docker_desktop_daemon",
        AsyncMock(return_value=probe_result),
    )
    runner = HostDockerComposeRunner(
        project_dir=project_dir, local_project_dir=str(tmp_path)
    )
    assert await runner._use_desktop_host_rewrite() is expected


@pytest.mark.asyncio
async def test_desktop_rewrite_requires_a_local_checkout_for_daemon_input(
    tmp_path, monkeypatch
):
    from unittest.mock import AsyncMock

    probe = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "moonmind.workflows.skills.deployment_execution._probe_docker_desktop_daemon",
        probe,
    )
    runner = HostDockerComposeRunner(project_dir="/mnt/d/code/MoonMind")
    assert await runner._use_desktop_host_rewrite() is False
    probe.assert_not_awaited()


@pytest.fixture
def host_dir_evidence(monkeypatch):
    """Model what the daemon reports, without touching a real daemon."""

    state = {"installed": (), "self": None}
    monkeypatch.setattr(deployment_execution, "_host_dir_evidence_cache", {})
    monkeypatch.setattr(
        deployment_execution,
        "installed_bind_sources",
        lambda local_mount, *, project_name: state["installed"],
    )
    monkeypatch.setattr(
        deployment_execution,
        "daemon_bind_source",
        lambda local_mount, **kwargs: state["self"],
    )
    return state


@pytest.mark.asyncio
async def test_installed_containers_decide_the_compose_project_directory(
    tmp_path, monkeypatch, host_dir_evidence
):
    """The deployment's own containers settle which host path Compose receives.

    Docker Desktop records two spellings for the same WSL checkout, and Compose
    hashes the bind source string into every container's config. Following this
    worker's own ephemeral mount instead recreated every service mid-release —
    including the socket proxy the updater talks to — so the installed
    containers decide.
    """

    from unittest.mock import AsyncMock

    host_dir_evidence["installed"] = ("/mnt/d/code/MoonMind",)
    host_dir_evidence["self"] = "/run/desktop/mnt/host/wsl/docker-desktop-bind-mounts/x"
    desktop = AsyncMock(return_value=True)
    monkeypatch.setattr(
        deployment_execution, "_probe_docker_desktop_daemon", desktop
    )
    runner = HostDockerComposeRunner(
        project_dir="/mnt/d/code/MoonMind", local_project_dir=str(tmp_path)
    )

    assert await runner._record_daemon_host_dir() == "/mnt/d/code/MoonMind"
    assert await runner._use_desktop_host_rewrite() is False
    assert runner._host_dir() == Path("/mnt/d/code/MoonMind")
    desktop.assert_not_awaited()


@pytest.mark.asyncio
async def test_installed_spelling_survives_a_differently_written_project_dir(
    tmp_path, host_dir_evidence
):
    """An equivalent spelling must not rewrite every container's config hash."""

    share = "/run/desktop/mnt/host/wsl/docker-desktop-bind-mounts/Ubuntu/abc"
    host_dir_evidence["installed"] = (share,)
    runner = HostDockerComposeRunner(
        project_dir="/mnt/d/code/MoonMind", local_project_dir=str(tmp_path)
    )

    assert await runner._record_daemon_host_dir() == share


@pytest.mark.asyncio
async def test_configured_project_dir_wins_when_the_deployment_proves_it(
    tmp_path, host_dir_evidence
):
    """A declared path the deployment already uses is never replaced."""

    host_dir_evidence["installed"] = (
        "/run/desktop/mnt/host/wsl/docker-desktop-bind-mounts/Ubuntu/abc",
        "/mnt/d/code/MoonMind",
    )
    runner = HostDockerComposeRunner(
        # Compose interpolation can leave a doubled separator; the same path.
        project_dir="//mnt/d/code/MoonMind",
        local_project_dir=str(tmp_path),
    )

    assert await runner._record_daemon_host_dir() == "/mnt/d/code/MoonMind"


@pytest.mark.asyncio
async def test_worker_mount_decides_before_the_deployment_has_containers(
    tmp_path, host_dir_evidence
):
    """A first install has nothing to match, so our own mount is the evidence."""

    host_dir_evidence["self"] = "/mnt/d/code/MoonMind"
    runner = HostDockerComposeRunner(
        project_dir="/mnt/d/code/MoonMind", local_project_dir=str(tmp_path)
    )

    assert await runner._record_daemon_host_dir() == "/mnt/d/code/MoonMind"
    assert await runner._use_desktop_host_rewrite() is False


@pytest.mark.asyncio
async def test_windows_effective_host_rewrites_even_with_daemon_evidence(
    tmp_path, monkeypatch, host_dir_evidence
):
    """A Windows host directory is never a Linux Compose project directory.

    Regression: an installed ``D:\\...`` spelling proved the daemon resolves
    it, so the runner reused it as ``--project-directory``. Linux Compose
    treats a drive-letter path as relative, resolving binds to
    ``/workspace/host_project/D:\\...`` and failing with ``too many colons``.
    The Linux worker must render through its local checkout and map binds
    into the Desktop namespace instead.
    """

    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        deployment_execution,
        "_probe_docker_desktop_daemon",
        AsyncMock(return_value=True),
    )
    # WSL checkout with a previously Windows-created deployment.
    host_dir_evidence["installed"] = ("D:\\code\\MoonMind",)
    runner = HostDockerComposeRunner(
        project_dir="/mnt/d/code/MoonMind", local_project_dir=str(tmp_path)
    )

    assert await runner._record_daemon_host_dir() == "D:\\code\\MoonMind"
    assert await runner._use_desktop_host_rewrite() is True
    assert runner._host_bind_source_for_local_path(str(tmp_path)) == (
        "/run/desktop/mnt/host/d/code/MoonMind"
    )


@pytest.mark.asyncio
async def test_desktop_rewrite_still_guesses_without_daemon_evidence(
    tmp_path, monkeypatch, host_dir_evidence
):
    """Outside a container the path shape remains the only available signal."""

    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        deployment_execution,
        "_probe_docker_desktop_daemon",
        AsyncMock(return_value=True),
    )
    runner = HostDockerComposeRunner(
        project_dir="/mnt/d/code/MoonMind", local_project_dir=str(tmp_path)
    )

    assert await runner._use_desktop_host_rewrite() is True
    assert runner._host_dir() == Path("/mnt/d/code/MoonMind")


@pytest.mark.asyncio
async def test_compose_uses_the_checkout_source_its_deployment_resolves(
    tmp_path, monkeypatch, host_dir_evidence
):
    """Compose runs against the host path this deployment already resolves.

    The detached release updater inherits these bind sources, so a project
    directory the daemon cannot resolve gives it an empty state volume instead
    of its durable request.
    """

    local_dir = tmp_path / "checkout"
    local_dir.mkdir()
    (local_dir / "docker-compose.yaml").write_text(
        "services:\n  api:\n    image: example/app:latest\n", encoding="utf-8"
    )
    host_dir = tmp_path / "host-checkout"
    host_dir.symlink_to(local_dir, target_is_directory=True)
    host_dir_evidence["installed"] = (str(host_dir),)
    calls: list[tuple[str, ...]] = []

    class FakeProcess:
        returncode = 0

        async def communicate(self):
            return b"ok", b""

    async def fake_create_subprocess_exec(
        *args: str,
        cwd: str,
        env: Mapping[str, str],
        stdout: Any,
        stderr: Any,
    ):
        calls.append(args)
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    runner = HostDockerComposeRunner(
        project_dir="/mnt/d/code/MoonMind", local_project_dir=str(local_dir)
    )

    result = await runner._run_compose_command(("docker", "compose", "up", "-d"))

    assert result["exitCode"] == 0
    # One command: the daemon-visible source needs no rendered rewrite pass.
    assert len(calls) == 1
    assert calls[0][calls[0].index("--project-directory") + 1] == str(host_dir)
    assert calls[0][calls[0].index("-f") + 1] == str(local_dir / "docker-compose.yaml")


def test_installed_bind_sources_reads_the_deployment_containers(monkeypatch):
    """Installed services are ranked by how many of them share a spelling."""

    import subprocess

    share = "/run/desktop/mnt/host/wsl/docker-desktop-bind-mounts/Ubuntu/abc"
    recorded: list[list[str]] = []

    def _fake_run(args, **kwargs):
        recorded.append(list(args))
        if args[1] == "ps":
            return SimpleNamespace(stdout="aaa\nbbb\nccc\n", stderr="", returncode=0)
        mounts = [
            [{"Source": "/mnt/d/code/MoonMind", "Destination": "/workspace/host_project"}],
            [{"Source": share, "Destination": "/workspace/host_project"}],
            [
                {"Source": "/mnt/d/code/MoonMind", "Destination": "/workspace/host_project/"},
                {"Source": "/elsewhere", "Destination": "/workspace/other"},
            ],
        ]
        return SimpleNamespace(
            stdout="\n".join(json.dumps(row) for row in mounts),
            stderr="",
            returncode=0,
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)

    assert deployment_execution.installed_bind_sources(
        "/workspace/host_project", project_name="moonmind"
    ) == ("/mnt/d/code/MoonMind", share)
    assert "label=com.docker.compose.project=moonmind" in recorded[0]
    # Release cohorts and `compose run` containers are transient, not installed.
    assert "label=com.docker.compose.oneoff=False" in recorded[0]
    assert recorded[1][-3:] == ["aaa", "bbb", "ccc"]


def test_installed_bind_sources_reports_nothing_without_containers(monkeypatch):
    import subprocess

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **kwargs: SimpleNamespace(stdout="", stderr="", returncode=0),
    )

    assert (
        deployment_execution.installed_bind_sources(
            "/workspace/host_project", project_name="moonmind"
        )
        == ()
    )


def test_daemon_bind_source_reads_the_worker_container_mount_table(monkeypatch):
    import subprocess

    monkeypatch.setattr(
        deployment_execution, "_read_self_container_id", lambda: "abc123"
    )
    recorded: list[list[str]] = []

    def _fake_run(args, **kwargs):
        recorded.append(list(args))
        mounts = json.dumps(
            [
                {"Source": "/other", "Destination": "/workspace/elsewhere"},
                {"Source": "/mnt/d/code/MoonMind", "Destination": "/workspace/host_project/"},
            ]
        )
        return SimpleNamespace(stdout=mounts, stderr="", returncode=0)

    monkeypatch.setattr(subprocess, "run", _fake_run)

    assert (
        deployment_execution.daemon_bind_source("/workspace/host_project")
        == "/mnt/d/code/MoonMind"
    )
    assert recorded[0][:2] == ["docker", "inspect"]


def test_daemon_bind_source_retries_a_transient_inspect_failure(monkeypatch):
    import subprocess
    import time

    monkeypatch.setattr(
        deployment_execution, "_read_self_container_id", lambda: "abc123"
    )
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    attempts = {"count": 0}

    def _fake_run(args, **kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise subprocess.TimeoutExpired(cmd="docker", timeout=10)
        mounts = json.dumps(
            [{"Source": "/host/repo", "Destination": "/workspace/host_project"}]
        )
        return SimpleNamespace(stdout=mounts, stderr="", returncode=0)

    monkeypatch.setattr(subprocess, "run", _fake_run)

    assert (
        deployment_execution.daemon_bind_source(
            "/workspace/host_project", attempts=3, backoff_seconds=0.0
        )
        == "/host/repo"
    )
    assert attempts["count"] == 2


def test_daemon_bind_source_returns_none_after_exhausting_retries(monkeypatch):
    import subprocess
    import time

    monkeypatch.setattr(
        deployment_execution, "_read_self_container_id", lambda: "abc123"
    )
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    calls = {"count": 0}

    def _always_fail(args, **kwargs):
        calls["count"] += 1
        raise FileNotFoundError("docker missing")

    monkeypatch.setattr(subprocess, "run", _always_fail)

    assert (
        deployment_execution.daemon_bind_source(
            "/workspace/host_project", attempts=3, backoff_seconds=0.0
        )
        is None
    )
    assert calls["count"] == 3


def test_daemon_bind_source_reports_no_evidence_outside_a_container(monkeypatch):
    monkeypatch.setattr(deployment_execution, "_read_self_container_id", lambda: None)

    assert deployment_execution.daemon_bind_source("/workspace/host_project") is None


@pytest.mark.asyncio
async def test_definition_drift_renders_with_each_containers_recorded_project_dir(
    tmp_path, monkeypatch
) -> None:
    """Compose hashes the project directory string it rendered with.

    Docker Desktop reports the checkout as ``/host_mnt/Users/...`` while the
    host CLI installed it as ``/Users/...``; rendering with the daemon spelling
    changes every bind-mounted service's hash. Each container is compared
    under the directory it recorded, and unreadable evidence is unknown,
    never drift.
    """
    runner = HostDockerComposeRunner(project_dir=str(tmp_path))
    labels = {
        "pg1": {
            "com.docker.compose.service": "postgres",
            "com.docker.compose.oneoff": "False",
            "com.docker.compose.config-hash": "installed-postgres",
            "com.docker.compose.project.working_dir": "/Users/operator/MoonMind",
        },
        "proxy1": {
            "com.docker.compose.service": "docker-proxy",
            "com.docker.compose.oneoff": "False",
            "com.docker.compose.config-hash": "installed-proxy",
            "com.docker.compose.project.working_dir": "/host_mnt/Users/operator/MoonMind",
        },
        "minio1": {
            "com.docker.compose.service": "minio",
            "com.docker.compose.oneoff": "False",
            "com.docker.compose.config-hash": "installed-minio",
            "com.docker.compose.project.working_dir": "C:\\Users\\operator\\MoonMind",
        },
        "run1": {
            "com.docker.compose.service": "postgres",
            "com.docker.compose.oneoff": "True",
            "com.docker.compose.config-hash": "one-off",
            "com.docker.compose.project.working_dir": "/elsewhere",
        },
    }
    monkeypatch.setattr(
        deployment_execution,
        "_docker_json_lines",
        lambda args, **_kwargs: [labels[identifier] for identifier in args[4:]],
    )
    rendered: list[str] = []

    async def config_hashes(self, project_dir: Path) -> Mapping[str, str]:
        rendered.append(str(project_dir))
        if str(project_dir) == "/Users/operator/MoonMind":
            return {"postgres": "installed-postgres", "docker-proxy": "other"}
        return {"postgres": "other", "docker-proxy": "changed-proxy"}

    monkeypatch.setattr(
        HostDockerComposeRunner, "_compose_config_hashes", config_hashes
    )
    services = [
        {"ID": identifier, "Service": entry["com.docker.compose.service"], "State": "running"}
        for identifier, entry in labels.items()
    ]

    drift = await runner._installed_definition_drift(services)

    assert drift == {"postgres": False, "docker-proxy": True}
    assert sorted(rendered) == [
        "/Users/operator/MoonMind",
        "/host_mnt/Users/operator/MoonMind",
    ]

    async def unreadable(self, project_dir: Path) -> Mapping[str, str] | None:
        return None

    monkeypatch.setattr(HostDockerComposeRunner, "_compose_config_hashes", unreadable)
    assert await runner._installed_definition_drift(services) == {}


