from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parents[3]
CLEANUP_SCRIPT = REPO_ROOT / "tools" / "cleanup-docker-space.sh"
CONTAINER_PRUNE = "container prune -f --filter label=moonmind.kind"


def _bash() -> str:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("cleanup-docker-space.sh requires Bash")
    return bash


def _run_cleanup(
    tmp_path: Path,
    *args: str,
    sidecar_ids: str = "abc123def456",
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker_log = tmp_path / "docker.log"
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "${FAKE_DOCKER_LOG:?}"

if [[ "${1:-} ${2:-}" == "ps --filter" ]]; then
  printf '%s\\n' "${FAKE_SIDECAR_IDS:-}"
fi
""",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"
    env["FAKE_DOCKER_LOG"] = str(docker_log)
    env["FAKE_SIDECAR_IDS"] = sidecar_ids
    result = subprocess.run(
        [_bash(), str(CLEANUP_SCRIPT), *args],
        cwd=REPO_ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    commands = docker_log.read_text(encoding="utf-8").splitlines()
    return result, commands


def test_dry_run_is_read_only_and_does_not_launch_diagnostic_container(
    tmp_path: Path,
) -> None:
    assert os.access(CLEANUP_SCRIPT, os.X_OK)

    result, commands = _run_cleanup(tmp_path, "--dry-run")

    assert result.returncode == 0, result.stderr
    assert commands == [
        "system df",
        "ps --filter label=moonmind.kind=session-docker-sidecar --format {{.ID}}",
        (
            "exec abc123def456 docker "
            "-H unix:///var/run/moonmind-docker/docker.sock system df"
        ),
        "system df",
    ]
    assert "Would run: docker exec abc123def456 docker" in result.stdout
    assert f"Would run: docker {CONTAINER_PRUNE}" in result.stdout
    assert "Would run: docker image prune -f" in result.stdout
    assert "Would run: docker builder prune -af" in result.stdout
    assert "--dry-run" not in "\n".join(commands)
    assert all(not command.startswith("run ") for command in commands)
    assert all(" prune " not in f" {command} " for command in commands)


def test_cleanup_prunes_only_unused_sidecar_images_and_safe_host_resources(
    tmp_path: Path,
) -> None:
    result, commands = _run_cleanup(tmp_path)

    assert result.returncode == 0, result.stderr
    assert commands == [
        "system df",
        "ps --filter label=moonmind.kind=session-docker-sidecar --format {{.ID}}",
        (
            "exec abc123def456 docker "
            "-H unix:///var/run/moonmind-docker/docker.sock system df"
        ),
        (
            "exec abc123def456 docker "
            "-H unix:///var/run/moonmind-docker/docker.sock image prune -af"
        ),
        CONTAINER_PRUNE,
        "image prune -f",
        "builder prune -af",
        "system df",
    ]
    assert "volume prune" not in "\n".join(commands)
    assert all(not command.startswith("run ") for command in commands)


def test_cleanup_rejects_unexpected_sidecar_identifier(tmp_path: Path) -> None:
    result, commands = _run_cleanup(tmp_path, sidecar_ids="not-a-container-id")

    assert result.returncode == 1
    assert "refusing unexpected Docker container id" in result.stderr
    assert all(not command.startswith("exec ") for command in commands)


Labels = dict[str, str]


def _compose_labels(labels: object) -> Labels:
    if isinstance(labels, dict):
        return {str(key): str(value) for key, value in labels.items()}
    return dict(str(item).partition("=")[::2] for item in labels or ())


def _deployment_resources() -> tuple[dict[str, Labels], dict[str, Labels]]:
    """Labels the deployment project's named volumes and containers can carry.

    Compose labels every resource with its project. The container-job backend
    may also create a declared cache volume before Compose does, adding its
    own ``moonmind.kind`` labels, so every volume is given those as well.
    """
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yaml").read_text())
    project = {"com.docker.compose.project": "moonmind"}
    volumes = {
        name: {
            **project,
            "com.docker.compose.volume": name,
            "moonmind.kind": "container-job-cache",
            "moonmind.cache_ref": name,
        }
        for name in compose["volumes"]
    }
    containers = {
        name: {
            **project,
            "com.docker.compose.service": name,
            **_compose_labels(service.get("labels")),
        }
        for name, service in compose["services"].items()
    }
    return volumes, containers


def _selects(command: str, labels: Labels) -> bool:
    """Whether a prune's label filters match a resource.

    Models an older daemon, which prunes every unused volume (named ones
    included) that matches all label filters; an unfiltered prune matches
    everything.
    """
    words = command.split()
    filters = [
        value.removeprefix("label=")
        for flag, value in zip(words, words[1:])
        if flag == "--filter"
    ]
    for selector in filters:
        key, has_value, value = selector.partition("=")
        if key not in labels or (has_value and labels[key] != value):
            return False
    return True


def _prunes(commands: list[str], kind: str) -> list[str]:
    return [command for command in commands if command.startswith(f"{kind} prune")]


@pytest.mark.parametrize("dry_run", [False, True])
def test_aggressive_cleanup_never_selects_deployment_volumes_or_containers(
    tmp_path: Path, dry_run: bool
) -> None:
    args = ["--aggressive", "--dry-run"] if dry_run else ["--aggressive"]
    result, logged = _run_cleanup(tmp_path, *args)

    assert result.returncode == 0, result.stderr
    if dry_run:
        assert all(" prune " not in f" {command} " for command in logged)
        prefix = "Would run: docker "
        commands = [
            line.removeprefix(prefix)
            for line in result.stdout.splitlines()
            if line.startswith(prefix)
        ]
    else:
        commands = logged
    volume_prunes = _prunes(commands, "volume")
    container_prunes = _prunes(commands, "container")
    assert volume_prunes and container_prunes

    volumes, containers = _deployment_resources()
    assert {"postgres-data", "artifact-data", "moonmind_secrets"} <= set(volumes)
    for command in volume_prunes:
        selected = [
            name for name, labels in volumes.items() if _selects(command, labels)
        ]
        assert selected == [], f"{command!r} selects deployment volumes {selected}"
    # Removing a stopped deployment container would release its volumes.
    for command in container_prunes:
        selected = [
            name for name, labels in containers.items() if _selects(command, labels)
        ]
        assert selected == [], f"{command!r} selects deployment containers {selected}"

    # Aggressive mode still reclaims the retired per-run job caches.
    retired_cache = {
        "moonmind.kind": "container-job-cache",
        "moonmind.cache_ref": "unreal-ccache",
        "moonmind.cache_owner": "job-principal",
    }
    assert any(_selects(command, retired_cache) for command in volume_prunes)
