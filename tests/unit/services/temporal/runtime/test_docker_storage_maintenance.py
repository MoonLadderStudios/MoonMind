from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from moonmind.workflows.temporal.runtime.docker_storage_maintenance import (
    DiskUsageSnapshot,
    DockerStorageMaintenanceConfig,
    reclaim_docker_storage_under_pressure,
)

# Routine expiry removes only untagged images (superseded digest-pinned
# releases) and anonymous volumes no container references.
ROUTINE_IMAGE_PRUNE = ("docker", "image", "prune", "-f", "--filter", "until=24h")
ROUTINE_BUILDER_PRUNE = ("docker", "builder", "prune", "-af", "--filter", "until=24h")
ROUTINE_VOLUME_PRUNE = (
    "docker",
    "volume",
    "prune",
    "-f",
    "--filter",
    "label=com.docker.volume.anonymous",
)
# Volumes the pre-reuse backend keyed by run principal. The current backend
# mounts the declared deployment volume, so these are never reattached.
LEGACY_CACHE_VOLUME_PRUNE = (
    "docker",
    "volume",
    "prune",
    "--all",
    "-f",
    "--filter",
    "label=moonmind.kind=container-job-cache",
    "--filter",
    "label=moonmind.cache_owner",
)
BUILDX_DISCOVERY = (
    "docker",
    "ps",
    "--no-trunc",
    "--filter",
    "name=buildx_buildkit_",
    "--format",
    "{{.ID}}",
)
HOLD_DISCOVERY = (
    "docker",
    "container",
    "ls",
    "--all",
    "--no-trunc",
    "--filter",
    "label=moonmind.kind=image-retention-hold",
    "--filter",
    "label=moonmind.deployment=moonmind",
    "--format",
    '{{.ID}} {{.Label "moonmind.retained_image_id"}}',
)
ROUTINE_COMMANDS = [
    HOLD_DISCOVERY,
    ROUTINE_IMAGE_PRUNE,
    ROUTINE_BUILDER_PRUNE,
    ROUTINE_VOLUME_PRUNE,
    LEGACY_CACHE_VOLUME_PRUNE,
    BUILDX_DISCOVERY,
]


def _usage(percent: int) -> DiskUsageSnapshot:
    total = 1_000
    used = total * percent // 100
    return DiskUsageSnapshot(total=total, used=used, free=total - used)


@pytest.mark.asyncio
async def test_storage_maintenance_prunes_aged_cache_below_high_watermark() -> None:
    commands: list[tuple[str, ...]] = []

    async def _run(
        command: Sequence[str],
    ) -> tuple[int, str, str]:
        commands.append(tuple(command))
        return 0, "", ""

    result = await reclaim_docker_storage_under_pressure(
        config=DockerStorageMaintenanceConfig(data_path=Path("/work/agent_jobs")),
        command_runner=_run,
        disk_usage=lambda _path: _usage(79),
    )

    assert result.pressure_detected is False
    assert result.usage_percent_before == 79
    assert result.commands_attempted == (
        "image retention hold discovery",
        "age-bounded image prune",
        "age-bounded builder prune",
        "unreferenced anonymous volume prune",
        "legacy owner-scoped cache volume prune",
        "Buildx builder discovery",
    )
    assert commands == ROUTINE_COMMANDS
    assert result.critical_pressure_detected is False


@pytest.mark.asyncio
async def test_routine_expiry_keeps_tagged_images_below_critical_pressure() -> None:
    """A declared container-job image is reused across jobs, not re-pulled.

    Image age is its build time, so an all-images age filter removed the
    multi-gigabyte Unreal base image whenever its last job had just exited.
    Only critical pressure may remove tagged images that no container uses.
    """
    commands: list[tuple[str, ...]] = []
    usages = iter((_usage(89), _usage(89)))

    async def _run(command: Sequence[str]) -> tuple[int, str, str]:
        commands.append(tuple(command))
        return 0, "", ""

    result = await reclaim_docker_storage_under_pressure(
        config=DockerStorageMaintenanceConfig(),
        command_runner=_run,
        disk_usage=lambda _path: next(usages),
    )

    image_prunes = [
        command for command in commands if command[1:3] == ("image", "prune")
    ]
    assert image_prunes == [ROUTINE_IMAGE_PRUNE]
    assert result.critical_pressure_detected is False


@pytest.mark.asyncio
async def test_disabled_storage_maintenance_does_not_prune() -> None:
    async def _run(command: Sequence[str]) -> tuple[int, str, str]:
        raise AssertionError("Disabled maintenance must not mutate Docker")

    result = await reclaim_docker_storage_under_pressure(
        config=DockerStorageMaintenanceConfig(enabled=False),
        command_runner=_run,
        disk_usage=lambda _path: _usage(96),
    )

    assert result.enabled is False
    assert result.commands_attempted == ()


@pytest.mark.asyncio
async def test_storage_maintenance_prunes_aged_data_at_high_watermark() -> None:
    commands: list[tuple[str, ...]] = []
    usages = iter((_usage(85), _usage(72)))

    async def _run(
        command: Sequence[str],
    ) -> tuple[int, str, str]:
        commands.append(tuple(command))
        return 0, "", ""

    result = await reclaim_docker_storage_under_pressure(
        config=DockerStorageMaintenanceConfig(data_path=Path("/work/agent_jobs")),
        command_runner=_run,
        disk_usage=lambda _path: next(usages),
    )

    assert commands == ROUTINE_COMMANDS
    assert result.pressure_detected is True
    assert result.critical_pressure_detected is False
    assert result.usage_percent_after == 72
    assert result.reclaimed_bytes == 130
    assert result.errors == ()


@pytest.mark.asyncio
async def test_storage_maintenance_escalates_while_critical_pressure_remains() -> None:
    commands: list[tuple[str, ...]] = []
    usages = iter((_usage(96), _usage(93), _usage(68)))

    async def _run(
        command: Sequence[str],
    ) -> tuple[int, str, str]:
        commands.append(tuple(command))
        return 0, "", ""

    result = await reclaim_docker_storage_under_pressure(
        config=DockerStorageMaintenanceConfig(data_path=Path("/work/agent_jobs")),
        command_runner=_run,
        disk_usage=lambda _path: next(usages),
    )

    # MoonMind-owned waste (leaked cache volumes) is reclaimed before the
    # pressure reading that decides whether unused tagged images go too.
    assert commands == [
        *ROUTINE_COMMANDS,
        ("docker", "image", "prune", "-af"),
        ("docker", "builder", "prune", "-af"),
    ]
    assert result.critical_pressure_detected is True
    assert result.usage_percent_after == 68
    assert result.reclaimed_bytes == 280


@pytest.mark.asyncio
async def test_storage_maintenance_continues_after_one_prune_failure() -> None:
    commands: list[tuple[str, ...]] = []
    usages = iter((_usage(85), _usage(70)))

    async def _run(
        command: Sequence[str],
    ) -> tuple[int, str, str]:
        commands.append(tuple(command))
        return (1, "", "denied") if command[1:3] == ("image", "prune") else (0, "", "")

    result = await reclaim_docker_storage_under_pressure(
        config=DockerStorageMaintenanceConfig(data_path=Path("/work/agent_jobs")),
        command_runner=_run,
        disk_usage=lambda _path: next(usages),
    )

    assert len(commands) == len(ROUTINE_COMMANDS)
    assert result.errors == ("age-bounded image prune exited with code 1",)


def test_storage_maintenance_config_defaults_and_validation() -> None:
    config = DockerStorageMaintenanceConfig.from_env({})

    assert config.enabled is True
    assert config.high_watermark_percent == 80
    assert config.critical_watermark_percent == 90
    assert config.image_min_age_hours == 24
    assert config.build_cache_min_age_hours == 24
    assert (
        DockerStorageMaintenanceConfig.from_env(
            {"MOONMIND_DOCKER_STORAGE_JANITOR_ENABLED": "false"}
        ).enabled
        is False
    )

    with pytest.raises(ValueError, match="high watermark"):
        DockerStorageMaintenanceConfig.from_env(
            {
                "MOONMIND_DOCKER_STORAGE_HIGH_WATERMARK_PERCENT": "95",
                "MOONMIND_DOCKER_STORAGE_CRITICAL_WATERMARK_PERCENT": "90",
            }
        )

    with pytest.raises(ValueError, match="must be a boolean"):
        DockerStorageMaintenanceConfig.from_env(
            {"MOONMIND_DOCKER_STORAGE_JANITOR_ENABLED": "sometimes"}
        )


def _buildx_container(name: str = "buildx_buildkit_default") -> dict[str, object]:
    return {
        "name": f"/{name}",
        "running": True,
        "entrypoint": ["/usr/bin/buildkitd"],
        "mounts": [
            {
                "Type": "volume",
                "Name": f"{name}_state",
                "Destination": "/var/lib/buildkit",
            }
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entrypoint", ["/usr/bin/buildkitd", "/usr/bin/buildkitd-entrypoint"]
)
async def test_prunes_container_builder_cache_without_host_buildx_configuration(
    entrypoint: str,
) -> None:
    builder_id = "a" * 64
    commands: list[tuple[str, ...]] = []

    async def run(command: Sequence[str]) -> tuple[int, str, str]:
        commands.append(tuple(command))
        if command[1] == "ps":
            return 0, builder_id + "\n", ""
        if command[1] == "inspect":
            builder = _buildx_container()
            builder["entrypoint"] = [entrypoint]
            return 0, json.dumps(builder), ""
        return 0, "", ""

    result = await reclaim_docker_storage_under_pressure(
        config=DockerStorageMaintenanceConfig(build_cache_min_age_hours=24),
        command_runner=run,
        disk_usage=lambda _: _usage(40),
    )

    assert (
        "docker",
        "exec",
        builder_id,
        "buildctl",
        "prune",
        "--all",
        "--keep-duration",
        "24h",
    ) in commands
    # The builder's named state volume survives; only anonymous volumes no
    # container references are eligible for routine expiry.
    assert not any("buildx_buildkit_default_state" in command for command in commands)
    assert not any("rm" in command for command in commands)
    assert [command for command in commands if command[1] == "volume"] == [
        ROUTINE_VOLUME_PRUNE,
        LEGACY_CACHE_VOLUME_PRUNE,
    ]
    assert result.errors == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["name", "stopped", "entrypoint", "mount"])
async def test_does_not_execute_cleanup_in_an_unverified_builder(invalid: str) -> None:
    builder = _buildx_container()
    if invalid == "name":
        builder["name"] = "/active-workflow"
    elif invalid == "stopped":
        builder["running"] = False
    elif invalid == "entrypoint":
        builder["entrypoint"] = ["python"]
    else:
        builder["mounts"] = []
    commands: list[tuple[str, ...]] = []

    async def run(command: Sequence[str]) -> tuple[int, str, str]:
        commands.append(tuple(command))
        if command[1] == "ps":
            return 0, "b" * 64 + "\n", ""
        if command[1] == "inspect":
            return 0, json.dumps(builder), ""
        return 0, "", ""

    await reclaim_docker_storage_under_pressure(
        config=DockerStorageMaintenanceConfig(),
        command_runner=run,
        disk_usage=lambda _: _usage(40),
    )

    assert any(command[1] == "inspect" for command in commands)
    assert not any(command[1] == "exec" for command in commands)


@pytest.mark.asyncio
async def test_builder_discovery_failure_keeps_other_cleanup_and_reports_error() -> (
    None
):
    commands: list[tuple[str, ...]] = []

    async def run(command: Sequence[str]) -> tuple[int, str, str]:
        commands.append(tuple(command))
        return (1, "", "denied") if command[1] == "ps" else (0, "", "")

    result = await reclaim_docker_storage_under_pressure(
        config=DockerStorageMaintenanceConfig(),
        command_runner=run,
        disk_usage=lambda _: _usage(40),
    )

    assert ROUTINE_BUILDER_PRUNE in commands
    assert result.errors == ("Buildx builder discovery exited with code 1",)


HOST_IMAGE = "ghcr.io/moonladderstudios/omnigent-host-moonmind@sha256:" + "1" * 64
JOB_IMAGE = "ghcr.io/moonladderstudios/tactics-ue-base:5.8"
ABSENT_IMAGE = "ghcr.io/example/never-pulled:1"
HOST_IMAGE_ID = "sha256:" + "a" * 64
JOB_IMAGE_ID = "sha256:" + "b" * 64
SUPERSEDED_IMAGE_ID = "sha256:" + "c" * 64


def _retention_runner(
    commands: list[tuple[str, ...]],
    *,
    existing_holds: str = "",
    create_code: int = 0,
):
    image_ids = {HOST_IMAGE: HOST_IMAGE_ID, JOB_IMAGE: JOB_IMAGE_ID}

    async def run(command: Sequence[str]) -> tuple[int, str, str]:
        command = tuple(command)
        commands.append(command)
        if command[1:3] == ("image", "inspect"):
            ref = command[-1]
            if ref in image_ids:
                return 0, image_ids[ref] + "\n", ""
            return 1, "", f"Error response from daemon: No such image: {ref}"
        if command == HOLD_DISCOVERY:
            return 0, existing_holds, ""
        if command[1:3] == ("container", "create"):
            return create_code, "", "" if not create_code else "denied"
        return 0, "", ""

    return run


@pytest.mark.asyncio
async def test_launch_images_are_held_before_any_image_prune() -> None:
    """An unused Host Class or declared job image survives critical pruning.

    Docker has no image pin, but it never prunes an image a container
    references. A stopped, never-started hold container per retained image
    keeps the digest-pinned host image (and the multi-gigabyte job base image)
    out of both prunes, so the next launch does not re-pull it under pressure.
    """
    commands: list[tuple[str, ...]] = []
    usages = iter((_usage(96), _usage(95), _usage(91)))

    result = await reclaim_docker_storage_under_pressure(
        config=DockerStorageMaintenanceConfig(),
        command_runner=_retention_runner(
            commands,
            existing_holds=(
                f"{'d' * 64} {HOST_IMAGE_ID}\n{'e' * 64} {SUPERSEDED_IMAGE_ID}\n"
            ),
        ),
        disk_usage=lambda _path: next(usages),
        retained_images=(HOST_IMAGE, JOB_IMAGE, ABSENT_IMAGE, HOST_IMAGE),
    )

    first_prune = commands.index(ROUTINE_IMAGE_PRUNE)
    holds = commands[:first_prune]
    # The superseded image's hold is released so routine expiry can take it.
    assert ("docker", "container", "rm", "e" * 64) in holds
    creates = [command for command in holds if command[1:3] == ("container", "create")]
    assert len(creates) == 1
    create = creates[0]
    assert create[-2:] == (JOB_IMAGE_ID, "true")
    assert "--pull" in create and create[create.index("--pull") + 1] == "never"
    assert "moonmind.kind=image-retention-hold" in create
    assert "moonmind.deployment=moonmind" in create
    assert f"moonmind.retained_image_id={JOB_IMAGE_ID}" in create
    assert ("docker", "image", "prune", "-af") in commands[first_prune:]
    assert result.retained_images == (HOST_IMAGE, JOB_IMAGE)
    assert result.to_dict()["retainedImages"] == [HOST_IMAGE, JOB_IMAGE]
    assert result.errors == ()


@pytest.mark.asyncio
async def test_image_prunes_wait_until_launch_images_are_held() -> None:
    """Fail closed: an unheld launch image is never exposed to a prune."""
    commands: list[tuple[str, ...]] = []
    usages = iter((_usage(96), _usage(95), _usage(94)))

    result = await reclaim_docker_storage_under_pressure(
        config=DockerStorageMaintenanceConfig(),
        command_runner=_retention_runner(commands, create_code=1),
        disk_usage=lambda _path: next(usages),
        retained_images=(HOST_IMAGE,),
    )

    assert not [command for command in commands if command[1:3] == ("image", "prune")]
    # Every other owner still reclaims, including the critical builder pass.
    assert ROUTINE_BUILDER_PRUNE in commands
    assert LEGACY_CACHE_VOLUME_PRUNE in commands
    assert ("docker", "builder", "prune", "-af") in commands
    assert result.critical_pressure_detected is True
    assert result.retained_images == ()
    assert "image retention hold" in " ".join(result.errors)
    assert any("image prunes skipped" in error for error in result.errors)


class _HoldDaemon:
    """A daemon that applies label filters and refuses duplicate names."""

    def __init__(self) -> None:
        self.commands: list[tuple[str, ...]] = []
        self.holds: dict[str, tuple[str, dict[str, str]]] = {}
        self.created = 0

    def add(self, container_id: str, name: str, labels: dict[str, str]) -> None:
        self.holds[container_id] = (name, labels)

    @staticmethod
    def _option_values(command: tuple[str, ...], option: str) -> list[str]:
        return [command[i + 1] for i, arg in enumerate(command) if arg == option]

    async def __call__(self, command: Sequence[str]) -> tuple[int, str, str]:
        command = tuple(command)
        self.commands.append(command)
        if command[1:3] == ("image", "inspect"):
            return 0, JOB_IMAGE_ID + "\n", ""
        if command[1:3] == ("container", "ls"):
            wanted = [
                tuple(f.removeprefix("label=").split("=", 1))
                for f in self._option_values(command, "--filter")
            ]
            lines = [
                f"{container_id} {labels.get('moonmind.retained_image_id', '')}"
                for container_id, (_name, labels) in self.holds.items()
                if all(
                    key in labels and (len(rest) == 0 or labels[key] == rest[0])
                    for key, *rest in wanted
                )
            ]
            return 0, "".join(line + "\n" for line in lines), ""
        if command[1:3] == ("container", "rm"):
            self.holds.pop(command[3], None)
            return 0, "", ""
        if command[1:3] == ("container", "create"):
            name = self._option_values(command, "--name")[0]
            if any(existing == name for existing, _ in self.holds.values()):
                return 1, "", f"Conflict. The container name {name} is already in use"
            labels = dict(
                label.split("=", 1) for label in self._option_values(command, "--label")
            )
            self.created += 1
            self.add(f"{self.created:064x}", name, labels)
            return 0, "", ""
        return 0, "", ""

    def held(self, deployment: str) -> set[str]:
        return {
            labels["moonmind.retained_image_id"]
            for _name, labels in self.holds.values()
            if labels.get("moonmind.deployment") == deployment
        }


@pytest.mark.asyncio
async def test_each_deployment_reconciles_only_its_own_holds() -> None:
    """Deployments sharing a daemon keep every image either of them launches.

    Releasing another deployment's hold, or colliding with its hold name,
    would expose that deployment's launch image to the critical prune.
    """
    daemon = _HoldDaemon()
    daemon.add(
        "f" * 64,
        "moonmind-image-hold-other",
        {
            "moonmind.kind": "image-retention-hold",
            "moonmind.deployment": "moonmind-b",
            "moonmind.retained_image_id": SUPERSEDED_IMAGE_ID,
        },
    )

    first = await reclaim_docker_storage_under_pressure(
        config=DockerStorageMaintenanceConfig(deployment="moonmind-a"),
        command_runner=daemon,
        disk_usage=lambda _path: _usage(40),
        retained_images=(JOB_IMAGE,),
    )
    assert daemon.held("moonmind-b") == {SUPERSEDED_IMAGE_ID}
    assert daemon.held("moonmind-a") == {JOB_IMAGE_ID}

    second = await reclaim_docker_storage_under_pressure(
        config=DockerStorageMaintenanceConfig(deployment="moonmind-b"),
        command_runner=daemon,
        disk_usage=lambda _path: _usage(40),
        retained_images=(JOB_IMAGE,),
    )
    # B releases only its own superseded hold and holds the shared image itself.
    assert daemon.held("moonmind-b") == {JOB_IMAGE_ID}
    assert daemon.held("moonmind-a") == {JOB_IMAGE_ID}
    assert first.errors == () and second.errors == ()
    assert first.retained_images == second.retained_images == (JOB_IMAGE,)


def test_hold_owner_follows_the_compose_project() -> None:
    assert DockerStorageMaintenanceConfig.from_env({}).deployment == "moonmind"
    assert (
        DockerStorageMaintenanceConfig.from_env(
            {"MOONMIND_DEPLOYMENT_PROJECT_NAME": " moonmind-b "}
        ).deployment
        == "moonmind-b"
    )

@pytest.mark.asyncio
async def test_versioned_cache_idle_removal_requires_persisted_idle_and_no_refs(tmp_path, monkeypatch):
    from moonmind.workflows.temporal.runtime import docker_storage_maintenance as storage

    identity = "a" * 64
    name = f"moonmind-versioned-cache-{identity[:48]}"
    foreign = "moonmind-versioned-cache-" + "b" * 48
    current_time = 10_000.0
    referenced = False
    fail_removal = False
    removed = []
    monkeypatch.setattr(storage.time, "time", lambda: current_time)

    async def runner(command):
        if command[:3] == ("docker", "volume", "ls"):
            return 0, f"{name}\n{foreign}\n", ""
        if command[:3] == ("docker", "volume", "inspect"):
            return 0, json.dumps({
                "Name": command[-1], "Driver": "local", "Options": {},
                "Labels": {"moonmind.kind": "container-job-cache",
                           "moonmind.cache_identity": identity,
                           "moonmind.deployment": "moonmind" if command[-1] == name else "other"},
                "CreatedAt": "2027-01-01T00:00:00Z",
            }), ""
        if command[:3] == ("docker", "ps", "--all"):
            return 0, "active" if referenced else "", ""
        if command[:3] == ("docker", "volume", "rm"):
            assert command == ("docker", "volume", "rm", name)
            if fail_removal:
                return 1, "", "volume in use"
            removed.append(name)
        return 0, "", ""

    config = DockerStorageMaintenanceConfig(data_path=tmp_path, versioned_cache_idle_hours=1)

    async def sweep():
        return await reclaim_docker_storage_under_pressure(
            config=config, command_runner=runner, disk_usage=lambda _: _usage(79),
        )

    await sweep()
    marker = tmp_path / ".versioned-cache-idle" / f"{name}.json"
    assert marker.exists() and removed == []
    current_time += 3601
    referenced = True
    await sweep()
    assert removed == [] and not marker.exists()
    referenced = False
    await sweep()
    assert marker.exists() and removed == []
    current_time += 3601
    fail_removal = True
    result = await sweep()
    assert removed == [] and marker.exists()
    assert result.errors
    fail_removal = False
    result = await sweep()
    assert removed == [name] and not marker.exists()
    assert result.to_dict()["versionedCachesRemoved"] == 1


@pytest.mark.asyncio
async def test_idle_sweep_rotates_past_512_active_early_names(tmp_path, monkeypatch):
    from moonmind.workflows.temporal.runtime import docker_storage_maintenance as storage

    ids = [f"{i:048x}" for i in range(513)]
    names = [f"moonmind-versioned-cache-{i}" for i in ids]
    inspected = []
    removed = []
    current_time = 10000.0
    monkeypatch.setattr(storage.time, "time", lambda: current_time)

    async def run(label, command):
        if command[1:3] == ("volume", "ls"):
            return 0, "\n".join(names), ""
        if command[1:3] == ("volume", "inspect"):
            name = command[-1]
            inspected.append(name)
            return 0, json.dumps({"Name": name, "Driver": "local", "Options": {}, "CreatedAt": "t0", "Labels": {
                "moonmind.kind": "container-job-cache", "moonmind.deployment": "moonmind", "moonmind.cache_identity": name[-48:] + "0" * 16}}), ""
        if command[1:3] == ("ps", "--all"):
            return 0, "" if f"volume={names[-1]}" in command else "active", ""
        if command[1:3] == ("volume", "rm"):
            removed.append(command[-1])
            return 0, "", ""
        raise AssertionError(command)

    config = DockerStorageMaintenanceConfig(data_path=tmp_path, versioned_cache_idle_hours=1)
    for _ in range(4):
        before = len(inspected)
        await storage._reclaim_idle_versioned_caches(config, run, "docker", [])
        assert len(inspected) - before <= 512
        current_time += 3601
    assert names[-1] in inspected
    assert removed == [names[-1]]
