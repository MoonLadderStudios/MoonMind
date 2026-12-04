"""The deployment update tool's controller adapter and shared Compose helpers.

The standalone deployment controller is the only updater: the tool submits to
and observes it. ``HostDockerComposeRunner`` and the desired-state, lock and
evidence helpers here serve the controller's release one-offs and ops
diagnosis.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

from moonmind.deployment_access import DeploymentAccessError, check_compose_access

from .deployment_tools import (
    DEPLOYMENT_UPDATE_TOOL_NAME,
    RELEASE_RUNNER_COMMAND_TIMEOUT_SECONDS,
)
from .deployment_controller import (
    ControllerEndpoint,
    ControllerRefresh,
    ControllerTransportError,
    DeploymentOperationError,
    controller_action_status,
    controller_not_installed_error,
    ensure_controller_capabilities,
    observe_controller_operation,
    refresh_controller_to_requested,
    resolve_controller_endpoint,
    retry_controller_operation,
    submit_controller_update,
)
from .tool_plan_contracts import ToolFailure, ToolResult

DEPLOYMENT_UPDATE_STACKS = frozenset({"moonmind"})
DEPLOYMENT_FINAL_STATUSES = frozenset({"SUCCEEDED", "FAILED", "PARTIALLY_VERIFIED"})
_REDACTED = "[REDACTED]"
_STACK_PATH_COMPONENT_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
_DOCKER_DESKTOP_HOST_MOUNT_ROOT = PurePosixPath("/run/desktop/mnt/host")
_SENSITIVE_KEY_PATTERN = re.compile(
    r"("
    r"token|secret|password|passwd|credential|authorization|"
    r"auth[_-]?header|api[_-]?key|registry[_-]?password"
    r")",
    re.IGNORECASE,
)
_SENSITIVE_VALUE_PATTERN = re.compile(
    r"(bearer\s+[A-Za-z0-9._~+/=-]+|"
    r"(?:token|password|passwd|secret)=[^ \t\n\r,;&\"']+)",
    re.IGNORECASE,
)
_COMPOSE_OPTION_FLAGS_WITH_VALUES = frozenset(
    {
        "--env-file",
        "--exit-code-from",
        "--file",
        "--format",
        "--policy",
        "--project-directory",
        "--project-name",
        "--pull",
        "--wait-timeout",
        "-f",
        "-p",
    }
)


@dataclass(frozen=True, slots=True)
class ComposeVerification:
    succeeded: bool
    updated_services: tuple[str, ...]
    running_services: tuple[Mapping[str, Any], ...]
    details: Mapping[str, Any]
    status: str | None = None


# Bounded holds taken on the stack lock by owners that are not updates. The
# availability supervisor sweeps every deployment worker on a short cycle and
# the maintenance pass reconciles retained release jobs; both share the lock
# that serializes updates. A release step must outlast the longer of them,
# because reporting "already running" for a routine observation sweep fails a
# release while nothing is being deployed.
DEPLOYMENT_AVAILABILITY_SWEEP_TIMEOUT_SECONDS = 300
DEPLOYMENT_MAINTENANCE_PASS_TIMEOUT_SECONDS = 840
DEPLOYMENT_UPDATE_LOCK_WAIT_SECONDS = (
    max(
        DEPLOYMENT_AVAILABILITY_SWEEP_TIMEOUT_SECONDS,
        DEPLOYMENT_MAINTENANCE_PASS_TIMEOUT_SECONDS,
    )
    + 60
)
_DEPLOYMENT_LOCK_POLL_SECONDS = 0.5


def _lock_unavailable(stack: str, *, retryable: bool) -> ToolFailure:
    return ToolFailure(
        error_code="DEPLOYMENT_LOCKED",
        message=f"Deployment update for stack '{stack}' is already running.",
        retryable=retryable,
        details={"stack": stack, "failureClass": "deployment_lock_unavailable"},
    )


@dataclass(frozen=True, slots=True)
class FileDeploymentUpdateLockManager:
    """Kernel-owned lock shared by every container controlling this stack.

    Process IDs and elapsed time are not ownership evidence across containers.
    The stable inode remains in place; process exit releases the kernel lease.
    """

    lock_dir: str

    async def acquire(
        self, stack: str, *, wait_seconds: float = 0.0
    ) -> "FileDeploymentUpdateLockLease":
        import fcntl
        normalized = _validate_stack_path_component(stack)
        lock_path = Path(self.lock_dir).expanduser() / f"{normalized}.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        # Contention with a bounded background owner is routine, not a running
        # update. A caller that declares a wait budget waits that owner out;
        # the default keeps the nonblocking acquire background sweeps need.
        deadline = asyncio.get_running_loop().time() + max(0.0, wait_seconds)
        while True:
            handle = lock_path.open("a+")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                handle.close()
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise _lock_unavailable(normalized, retryable=True) from exc
                await asyncio.sleep(min(_DEPLOYMENT_LOCK_POLL_SECONDS, remaining))
                continue
            break
        handle.seek(0)
        previous = handle.read()
        if previous:
            try:
                compatible = json.loads(previous).get("contract") == "moonmind.deployment-kernel-lock.v1"
            except (ValueError, AttributeError):
                compatible = False
            if not compatible:
                handle.close()
                raise ToolFailure(
                    error_code="DEPLOYMENT_LOCKED",
                    message="A legacy deployment lock remains; its original controller must release ownership before cutover.",
                    retryable=True,
                    details={"failureClass": "legacy_deployment_owner"},
                )
        handle.seek(0)
        handle.truncate()
        handle.write(json.dumps({"contract": "moonmind.deployment-kernel-lock.v1", "stack": normalized}))
        handle.flush()
        os.fsync(handle.fileno())
        return FileDeploymentUpdateLockLease(handle)


@dataclass(frozen=True, slots=True)
class FileDeploymentUpdateLockLease:
    handle: Any

    async def release(self) -> None:
        self.handle.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.release()


class InMemoryEvidenceWriter:
    """Deterministic evidence writer for hermetic execution tests."""

    def __init__(self) -> None:
        self.records: list[tuple[str, Mapping[str, Any]]] = []

    async def write(self, kind: str, payload: Mapping[str, Any]) -> str:
        record = dict(payload)
        self.records.append((kind, record))
        return _stable_ref(kind, record)


@dataclass(frozen=True, slots=True)
class FileDesiredStateStore:
    """Atomic desired-state store backed by an allowlisted deployment env file.

    The env file is the Compose-consumed desired state. A JSON sidecar preserves
    the audit fields that do not belong in process environment variables.
    """

    env_file_path: str
    json_file_path: str | None = None
    image_env_var: str = "MOONMIND_IMAGE"

    async def persist(self, payload: Mapping[str, Any]) -> str:
        record = dict(payload)
        env_path = Path(self.env_file_path).expanduser()
        json_path = (
            Path(self.json_file_path).expanduser()
            if self.json_file_path
            else env_path.with_suffix(env_path.suffix + ".json")
        )
        # The singular Omnigent release owns `OMNIGENT_*` env refs and the
        # `omnigentRelease` sidecar document independently of MoonMind image
        # authority. A plain rewrite would delete them on every MoonMind
        # update and lose the revision chain, so preserve them here; the
        # release migration remains the sole writer of those keys.
        try:
            existing_env, existing_json = _read_desired_state_files(
                env_path, json_path
            )
        except OSError:
            existing_env, existing_json = {}, {}
        preserved_env = {
            k: v
            for k, v in existing_env.items()
            if k.startswith("OMNIGENT_") and str(v or "").strip()
        }
        if isinstance(existing_json, dict) and "omnigentRelease" in existing_json:
            if "omnigentRelease" not in record:
                record["omnigentRelease"] = existing_json["omnigentRelease"]
        desired_image = _desired_deployed_image(record)
        requested_image = _desired_requested_image(record)
        run_id = str(record.get("sourceRunId") or "").strip()
        env_payload = {
            **preserved_env,
            self.image_env_var: desired_image,
            f"{self.image_env_var}_REQUESTED": requested_image,
            "MOONMIND_DEPLOYMENT_RUN_ID": run_id,
        }
        await asyncio.to_thread(
            _write_desired_state_files,
            env_path,
            json_path,
            env_payload,
            record,
        )
        return f"file:{env_path}"

    async def merge(
        self,
        *,
        env_updates: Mapping[str, Any] | None = None,
        json_updates: Mapping[str, Any] | None = None,
    ) -> str:
        """Merge keys into the desired-state files, preserving other entries.

        Unlike :meth:`persist`, which rewrites the MoonMind image authority
        from scratch, merge keeps every existing entry (including entries this
        release did not author) and only adds or replaces the supplied keys.
        Unparseable env lines are preserved verbatim so a merge never drops
        operator content it cannot understand.
        """
        env_path = Path(self.env_file_path).expanduser()
        json_path = (
            Path(self.json_file_path).expanduser()
            if self.json_file_path
            else env_path.with_suffix(env_path.suffix + ".json")
        )
        await asyncio.to_thread(
            _merge_desired_state_files,
            env_path,
            json_path,
            dict(env_updates or {}),
            dict(json_updates or {}),
        )
        return f"file:{env_path}"

    def read(self) -> tuple[Mapping[str, str], Mapping[str, Any]]:
        """Return the current desired-state env entries and JSON record."""
        env_path = Path(self.env_file_path).expanduser()
        json_path = (
            Path(self.json_file_path).expanduser()
            if self.json_file_path
            else env_path.with_suffix(env_path.suffix + ".json")
        )
        return _read_desired_state_files(env_path, json_path)


@dataclass(frozen=True, slots=True)
class TemporalDeploymentEvidenceWriter:
    """Deployment evidence writer backed by Temporal artifacts."""

    artifact_service: Any
    principal: str = "system:deployment"
    execution_ref: Mapping[str, Any] | None = None

    async def write(self, kind: str, payload: Mapping[str, Any]) -> str:
        encoded = (
            json.dumps(payload, sort_keys=True, default=str, indent=2) + "\n"
        ).encode("utf-8")
        artifact, _upload = await self.artifact_service.create(
            principal=self.principal,
            content_type="application/json",
            link=self.execution_ref,
            metadata_json={
                "artifactClass": "deployment.evidence",
                "deploymentEvidenceKind": kind,
            },
        )
        completed = await self.artifact_service.write_complete(
            artifact_id=artifact.artifact_id,
            principal=self.principal,
            payload=encoded,
            content_type="application/json",
        )
        return str(getattr(completed, "artifact_id", artifact.artifact_id))


def _is_host_absolute_path(path: Path | str) -> bool:
    """Return True for paths that are absolute on either POSIX or Windows.

    A worker running on Linux still receives Windows host paths (e.g.
    ``C:\\repo``) when the operator runs Docker Desktop on Windows. ``Path``
    parses those as relative on POSIX, so we additionally accept the
    ``<drive>:`` prefix and UNC-style ``\\\\server\\share`` forms.
    """

    text = str(path)
    if not text:
        return False
    if Path(text).is_absolute():
        return True
    if len(text) >= 2 and text[1] == ":" and text[0].isalpha():
        return True
    if text.startswith("\\\\") or text.startswith("//"):
        return True
    return False


def _is_wsl_distro_path(path: str) -> bool:
    """Return True for WSL user-distro ``/mnt/<drive>`` paths.

    Only single-letter drives qualify; longer ``/mnt/<name>`` mounts (for
    example ``/mnt/data``) are genuine Linux mounts and keep their POSIX
    namespace.
    """

    return (
        re.match(r"^/mnt/[A-Za-z](?:/.*)?$", path.strip().replace("\\", "/"))
        is not None
    )


def _read_self_container_id() -> str | None:
    """Return the container id of the running worker, if it is containerized."""

    identity = os.environ.get("HOSTNAME") or os.environ.get("CONTAINER_ID")
    if identity and identity.strip():
        return identity.strip()
    try:
        return Path("/etc/hostname").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _normalized_bind_path(path: str) -> str:
    """Compare host paths by what they address, not by their spelling."""

    text = str(path or "").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    return text.rstrip("/") or "/"


def _docker_output(
    args: Sequence[str], *, attempts: int = 1, backoff_seconds: float = 0.0
) -> str | None:
    """Run a read-only Docker query and return its stdout, or None."""

    import subprocess  # local import — only needed when evidence is consulted.
    import time

    for attempt in range(max(1, attempts)):
        try:
            result = subprocess.run(
                list(args),
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
        except (
            subprocess.TimeoutExpired,
            subprocess.CalledProcessError,
            FileNotFoundError,
            OSError,
        ):
            if attempt + 1 < max(1, attempts):
                time.sleep(backoff_seconds * (attempt + 1))
            continue
        return result.stdout
    return None


def _docker_json_lines(
    args: Sequence[str], *, attempts: int = 1, backoff_seconds: float = 0.0
) -> list[Any]:
    """Decode a Docker query that answers with one JSON document per line."""

    output = _docker_output(args, attempts=attempts, backoff_seconds=backoff_seconds)
    decoded: list[Any] = []
    for line in (output or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            decoded.append(json.loads(line))
        except ValueError:
            continue
    return decoded


def _mount_sources(mounts: Any, local_mount: str) -> list[str]:
    """Host sources a container's mount table records for ``local_mount``."""

    target = _normalized_bind_path(local_mount)
    found: list[str] = []
    for mount in mounts if isinstance(mounts, list) else []:
        if not isinstance(mount, Mapping):
            continue
        if _normalized_bind_path(str(mount.get("Destination") or "")) != target:
            continue
        source = str(mount.get("Source") or "").strip()
        if source:
            found.append(source)
    return found


def daemon_bind_source(
    local_mount: str,
    *,
    attempts: int = 1,
    backoff_seconds: float = 0.0,
) -> str | None:
    """Return the daemon-recorded host source of our own ``local_mount``.

    The worker reads the deployment checkout and its durable state through bind
    mounts the same daemon created, so that daemon's mount table is evidence of
    which host path resolves to them. Reusing the recorded source keeps new
    Compose containers on a path the daemon has already resolved, instead of
    inferring a Desktop/WSL namespace from the path's shape: the namespace that
    serves a checkout differs between Docker Desktop backends and versions, and
    a wrong guess mounts empty directories rather than failing.

    Retries with linear backoff so a transient ``docker inspect`` failure (for
    example the deployment socket proxy still starting) does not permanently
    discard the evidence. Returns ``None`` when the container identity or the
    daemon stays unreadable, leaving the caller's configured path in place.
    """

    container_id = _read_self_container_id()
    if not container_id:
        return None
    for mounts in _docker_json_lines(
        ["docker", "inspect", "--format", "{{json .Mounts}}", container_id],
        attempts=attempts,
        backoff_seconds=backoff_seconds,
    ):
        sources = _mount_sources(mounts, local_mount)
        if sources:
            return sources[0]
    return None


def installed_bind_sources(local_mount: str, *, project_name: str) -> tuple[str, ...]:
    """Return host sources this deployment's own containers use, common first.

    Docker Desktop records more than one host path for the same WSL checkout —
    the ``/mnt/<drive>`` path and a managed ``docker-desktop-bind-mounts``
    share — depending on which client created the container. Both resolve, but
    Compose hashes the bind source *string* into each container's config, so
    switching spelling mid-life recreates every service, including the socket
    proxy the updater itself talks to. The installed containers therefore
    decide: their source is proven resolvable and keeps Compose idempotent.
    """

    identifiers = (
        _docker_output(
            [
                "docker",
                "ps",
                "-q",
                "--filter",
                f"label=com.docker.compose.project={project_name}",
                # One-off containers (`compose run`, release cohorts) are
                # transient; only the installed services define the deployment.
                "--filter",
                "label=com.docker.compose.oneoff=False",
            ]
        )
        or ""
    ).split()
    if not identifiers:
        return ()
    counted: dict[str, int] = {}
    for mounts in _docker_json_lines(
        ["docker", "inspect", "--format", "{{json .Mounts}}", *identifiers]
    ):
        for source in _mount_sources(mounts, local_mount):
            counted[source] = counted.get(source, 0) + 1
    return tuple(sorted(counted, key=lambda source: (-counted[source], source)))


_host_dir_evidence_cache: dict[tuple[str, str, str], str | None] = {}


async def _resolve_host_dir_evidence(
    *, local_mount: str, project_name: str, configured: str
) -> str | None:
    """Decide, once per daemon and project, which host path Compose receives."""

    key = (
        os.environ.get("DOCKER_HOST", ""),
        _normalized_bind_path(local_mount),
        project_name,
    )
    if key not in _host_dir_evidence_cache:
        _host_dir_evidence_cache[key] = await asyncio.to_thread(
            _host_dir_evidence, local_mount, project_name, configured
        )
    return _host_dir_evidence_cache[key]


def _host_dir_evidence(
    local_mount: str, project_name: str, configured: str
) -> str | None:
    installed = installed_bind_sources(local_mount, project_name=project_name)
    if installed:
        # The configured path wins whenever the deployment proves it works, so
        # an operator's declared value is never quietly replaced by an
        # equivalent spelling.
        for source in installed:
            if _normalized_bind_path(source) == _normalized_bind_path(configured):
                return source
        return installed[0]
    return daemon_bind_source(local_mount)


def _observed_host_dir_evidence(local_mount: str, project_name: str) -> str | None:
    """Read an already-resolved decision without blocking on the daemon."""

    return _host_dir_evidence_cache.get(
        (
            os.environ.get("DOCKER_HOST", ""),
            _normalized_bind_path(local_mount),
            project_name,
        )
    )


_desktop_daemon_probe_cache: dict[str, bool | None] = {}


async def _probe_docker_desktop_daemon() -> bool | None:
    """Report whether the reachable daemon is Docker Desktop.

    Returns True for Docker Desktop, False for another daemon, and None when
    the platform cannot be established. Results are cached per ``DOCKER_HOST``
    so every Compose invocation does not re-probe. ``None`` callers keep the
    Desktop rewrite: the daemon is unreachable either way, and rewritten binds
    disable automatic host-directory creation so a misclassified source fails
    loudly instead of mounting an empty directory.
    """

    key = os.environ.get("DOCKER_HOST", "")
    if key in _desktop_daemon_probe_cache:
        return _desktop_daemon_probe_cache[key]
    result: bool | None = None
    try:
        process = await asyncio.create_subprocess_exec(
            "docker",
            "info",
            "--format",
            "{{.OperatingSystem}}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        result = None
    else:
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=10)
        except TimeoutError:
            if process.returncode is None:
                process.kill()
                await process.wait()
            result = None
        except OSError:
            result = None
        else:
            if process.returncode == 0:
                result = (
                    stdout.decode("utf-8", errors="replace").strip()
                    == "Docker Desktop"
                )
    _desktop_daemon_probe_cache[key] = result
    return result


def _docker_desktop_host_path(path: str) -> str | None:
    """Translate Windows and WSL paths into Docker Desktop's daemon namespace.

    The Linux deployment worker talks directly to the Desktop daemon. Both
    Windows drive paths (``C:\\repo``) and WSL user-distro ``/mnt/<drive>``
    paths are not the daemon's host-file mounts; they resolve to
    ``/run/desktop/mnt/host/<drive>/...``. Longer ``/mnt/<name>`` mounts
    (for example ``/mnt/data``) are genuine Linux mounts and pass through.
    """

    normalized = path.strip()
    if len(normalized) >= 2 and normalized[1] == ":" and normalized[0].isalpha():
        tail = normalized[2:].replace("\\", "/").lstrip("/")
        drive = normalized[0].lower()
        if tail:
            return str(_DOCKER_DESKTOP_HOST_MOUNT_ROOT / drive / tail)
        return str(_DOCKER_DESKTOP_HOST_MOUNT_ROOT / drive)
    unified = normalized.replace("\\", "/")
    if _is_wsl_distro_path(normalized):
        drive = unified.split("/")[2].lower()
        tail = "/".join(part for part in unified.split("/")[3:] if part)
        if tail:
            return str(_DOCKER_DESKTOP_HOST_MOUNT_ROOT / drive / tail)
        return str(_DOCKER_DESKTOP_HOST_MOUNT_ROOT / drive)
    return None


def _remap_host_compose_path(
    compose_file: Path, host_dir: Path, local_dir: Path
) -> Path | None:
    """Map an absolute host-side ``compose_file`` into the local mount.

    Preserves the subpath beneath ``host_dir`` (so
    ``/host/repo/deploy/foo.yaml`` becomes ``<local_dir>/deploy/foo.yaml``).
    Falls back to the basename when no shared prefix is present, which keeps
    the previous flat-path behavior for cases the host path is unrelated to
    the project directory.
    """

    try:
        relative = compose_file.relative_to(host_dir)
        return local_dir / relative
    except ValueError:
        pass
    host_text = str(host_dir).replace("\\", "/").rstrip("/")
    compose_text = str(compose_file).replace("\\", "/")
    if host_text and compose_text.lower().startswith(host_text.lower() + "/"):
        suffix = compose_text[len(host_text) + 1 :]
        if suffix:
            return local_dir.joinpath(*suffix.split("/"))
    return local_dir / compose_file.name


def _tail_text(payload: bytes, *, max_chars: int | None = 512) -> str:
    text = payload.decode("utf-8", errors="replace")
    if max_chars is None:
        return text
    if max_chars <= 0:
        return ""
    return text[-max_chars:]


@dataclass(frozen=True, slots=True)
class HostDockerComposeRunner:
    """Docker Compose runner for a trusted deployment-control worker.

    ``project_dir`` is the **host** filesystem path of the checkout, used as
    ``--project-directory`` so Compose resolves relative bind mounts to paths
    the host Docker daemon can see. ``local_project_dir`` is where the same
    checkout is mounted **inside** the worker container; the worker reads the
    compose file and runs the subprocess from there. When unset they collapse
    to a single value (legacy behavior used by tests on the host).
    """

    project_dir: str
    compose_file: str | None = None
    project_name: str = "moonmind"
    command_timeout_seconds: int = RELEASE_RUNNER_COMMAND_TIMEOUT_SECONDS
    local_project_dir: str | None = None
    env_file: str | None = None
    excluded_services: tuple[str, ...] = ()

    # Resolved deployment-owned overrides accompany the immutable base even
    # when its path changes for a candidate or retained release.
    override_files: tuple[str, ...] = ()

    async def capture_state(self, *, stack: str, phase: str) -> Mapping[str, Any]:
        services = await self._run_compose_json(("ps", "--format", "json"))
        images = await self._run_compose_json(("images", "--format", "json"))
        configured_services = await self._run_compose_services()
        configured_service_images = await self._run_compose_config_service_images()
        return {
            "stack": stack,
            "phase": phase,
            "projectName": self.project_name,
            "configuredServices": configured_services,
            "configuredServiceImages": configured_service_images,
            "definitionDrift": await self._installed_definition_drift(services),
            "services": services,
            "images": images,
            "capturedAt": _utc_now(),
        }

    async def _installed_definition_drift(
        self, services: Sequence[Any]
    ) -> dict[str, bool]:
        """Whether each running service's installed definition differs.

        Image equality misses a changed environment, mount, or health check,
        so compare the config hash Compose recorded on each container with the
        hash the selected release renders. Compose hashes the project
        directory *string* it rendered with, and Docker Desktop reports a
        checkout the host CLI installed as ``/Users/...`` under
        ``/host_mnt/Users/...``; rendering with any other spelling changes the
        hash of every bind-mounted service. Each container is therefore
        compared under the directory it recorded. A service whose evidence is
        unreadable is left out -- unknown, never drift -- so nothing is
        recreated on a guess.
        """
        identifiers = [
            str(entry.get("ID") or "").strip()
            for entry in services
            if isinstance(entry, Mapping)
            and str(entry.get("State") or "").strip().lower() == "running"
            and str(entry.get("ID") or "").strip()
        ]
        if not identifiers:
            return {}
        inspected = await asyncio.to_thread(
            _docker_json_lines,
            ["docker", "inspect", "--format", "{{json .Config.Labels}}", *identifiers],
        )
        installed: dict[str, list[tuple[str, str]]] = {}
        for labels in inspected:
            if not isinstance(labels, Mapping):
                continue
            if str(labels.get("com.docker.compose.oneoff") or "").lower() == "true":
                continue
            service = str(labels.get("com.docker.compose.service") or "").strip()
            config_hash = str(labels.get("com.docker.compose.config-hash") or "").strip()
            working_dir = str(
                labels.get("com.docker.compose.project.working_dir") or ""
            ).strip()
            # The Linux updater can only render a POSIX project directory; a
            # Windows spelling would resolve binds differently and fake drift.
            if not service or not config_hash or not working_dir.startswith("/"):
                continue
            installed.setdefault(working_dir, []).append((service, config_hash))
        drift: dict[str, bool] = {}
        for working_dir, containers in installed.items():
            rendered = await self._compose_config_hashes(Path(working_dir))
            if not rendered:
                continue
            for service, config_hash in containers:
                expected = rendered.get(service)
                if not expected:
                    continue
                drift[service] = drift.get(service, False) or expected != config_hash
        return drift

    async def _compose_config_hashes(self, project_dir: Path) -> Mapping[str, str] | None:
        """Per-service config hashes the release renders under ``project_dir``."""
        try:
            await self._record_daemon_host_dir()
            command = self._compose_command(
                ("docker", "compose", "config", "--hash", "*"),
                project_dir=project_dir,
            )
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=str(self._local_dir()),
                env=os.environ.copy(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, _stderr = await asyncio.wait_for(
                    process.communicate(), timeout=self.command_timeout_seconds
                )
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
                return None
        except (OSError, ToolFailure):
            return None
        if process.returncode != 0:
            return None
        hashes: dict[str, str] = {}
        for line in stdout.decode("utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) == 2:
                hashes[parts[0]] = parts[1]
        return hashes

    async def pull(
        self,
        *,
        stack: str,
        command: tuple[str, ...],
        requested_image: str,
    ) -> Mapping[str, Any]:
        return await self._run_compose_command(command, requested_image=requested_image)

    async def up(
        self,
        *,
        stack: str,
        command: tuple[str, ...],
        requested_image: str,
    ) -> Mapping[str, Any]:
        # Validate at the side-effect owner, before any Compose recreation.
        # Config rendering uses worker-visible paths; it never creates mounts.
        await self._record_daemon_host_dir()
        try:
            await asyncio.to_thread(
                check_compose_access,
                self._compose_base_command(project_dir=self._local_dir()),
                cwd=str(self._local_dir()),
                env={**os.environ, "MOONMIND_IMAGE": requested_image},
                services=_compose_up_target_services(command),
                include_dependencies="--no-deps" not in command,
                remove_orphans="--remove-orphans" in command,
            )
        except DeploymentAccessError as exc:
            raise ToolFailure(
                error_code="DEPLOYMENT_ACCESS_CHANGED",
                message=str(exc),
                retryable=False,
                details={"failureClass": "deployment_access_changed"},
            ) from exc
        return await self._run_compose_command(command, requested_image=requested_image)

    async def inspect_image(self, requested_image: str) -> Mapping[str, Any]:
        return await self._inspect_image(requested_image)

    async def verify(
        self,
        *,
        stack: str,
        requested_image: str,
        resolved_digest: str | None,
    ) -> ComposeVerification:
        target = await self._inspect_image(requested_image)
        target_id = str(target.get("Id") or "").strip()
        images = await self._run_compose_json(("images", "--format", "json"))
        services = await self._run_compose_json(("ps", "--format", "json"))
        repository, reference = _split_requested_image(requested_image)
        excluded_services = _normalized_service_names(self.excluded_services)
        # `compose images` includes stopped and one-off containers, including
        # the deliberately retained old release. Join its actual image IDs to
        # the normal running service inventory before deciding convergence.
        live_containers = {
            str(service.get("Name") or ""): str(service.get("Service") or "")
            for service in services
            if isinstance(service, Mapping) and service.get("State") == "running"
        }
        matched_images = []
        for image in images:
            if not isinstance(image, Mapping):
                continue
            image_repository = str(
                image.get("Repository") or image.get("repository") or ""
            ).strip()
            if image_repository != repository:
                continue
            service_name = live_containers.get(str(image.get("ContainerName") or ""))
            if not service_name:
                continue
            if _service_is_excluded(service_name, excluded_services):
                continue
            matched_images.append({**image, "Service": service_name})
        mismatches: list[dict[str, Any]] = []
        updated_services: list[str] = []
        for image in matched_images:
            image_id = str(
                image.get("ID")
                or image.get("Id")
                or image.get("ImageID")
                or image.get("image_id")
                or ""
            ).strip()
            service_name = str(
                image.get("Service") or image.get("Name") or image.get("Container")
                or ""
            ).strip()
            tag = str(image.get("Tag") or image.get("tag") or "").strip()
            if service_name:
                updated_services.append(service_name)
            if not target_id or not image_id or image_id != target_id:
                mismatches.append(
                    {
                        "service": service_name or None,
                        "repository": repository,
                        "tag": tag or None,
                        "imageId": image_id,
                        "expectedImageId": target_id,
                    }
                )
        succeeded = bool(matched_images) and not mismatches
        details = {
            "requestedImage": requested_image,
            "resolvedDigest": resolved_digest,
            "targetImageId": target_id or None,
            "targetRepoDigests": target.get("RepoDigests") or [],
            "matchedImageCount": len(matched_images),
            "failedChecks": mismatches,
            "requestedReference": reference,
        }
        if not matched_images:
            details["failureReason"] = (
                "No running Compose services were found for the requested image "
                f"repository {repository}."
            )
        elif mismatches:
            details["failureReason"] = (
                "One or more Compose services are not running the pulled target image."
            )
        return ComposeVerification(
            succeeded=succeeded,
            updated_services=tuple(sorted(set(updated_services))),
            running_services=tuple(
                service for service in services if isinstance(service, Mapping)
            ),
            details=details,
        )

    def _local_dir(self) -> Path:
        return Path(self.local_project_dir or self.project_dir).expanduser()

    async def _record_daemon_host_dir(self) -> str | None:
        """Resolve, once per daemon, the host path serving this checkout."""

        if not self.local_project_dir:
            return None
        return await _resolve_host_dir_evidence(
            local_mount=str(self._local_dir()),
            project_name=self.project_name,
            configured=str(self.project_dir),
        )

    def _host_dir(self) -> Path:
        # A host path this deployment demonstrably resolves outranks one
        # inferred from the configured path's shape.
        observed = (
            _observed_host_dir_evidence(str(self._local_dir()), self.project_name)
            if self.local_project_dir
            else None
        )
        if observed:
            return Path(observed)
        return Path(self.project_dir).expanduser()

    def _compose_file_path(self) -> Path:
        host_dir = self._host_dir()
        local_dir = self._local_dir()
        if self.compose_file:
            compose_file = Path(self.compose_file).expanduser()
            is_abs = _is_host_absolute_path(compose_file)
            if is_abs and not compose_file.exists():
                # Treat absolute host paths that don't exist locally as
                # host-side paths and remap them into the local mount,
                # preserving any subpath beneath ``host_dir`` so configs
                # like ``/host/repo/deploy/docker-compose.yaml`` resolve to
                # ``<local_dir>/deploy/docker-compose.yaml`` rather than
                # collapsing to the basename.
                candidate = _remap_host_compose_path(compose_file, host_dir, local_dir)
                if candidate is not None and candidate.exists():
                    compose_file = candidate
            elif not is_abs:
                compose_file = local_dir / compose_file
        else:
            compose_file = local_dir / "docker-compose.yaml"
        return compose_file

    def _compose_base_command(
        self,
        *,
        project_dir: Path | None = None,
        compose_file: Path | None = None,
        include_env_file: bool = True,
    ) -> list[str]:
        host_dir = project_dir or self._host_dir()
        if not _is_host_absolute_path(host_dir):
            raise ToolFailure(
                error_code="POLICY_VIOLATION",
                message="Deployment compose project directory must be absolute.",
                retryable=False,
                details={
                    "project_dir": str(host_dir),
                    "failureClass": "policy_violation",
                },
            )
        local_dir = self._local_dir()
        if not local_dir.exists():
            raise ToolFailure(
                error_code="POLICY_VIOLATION",
                message="Deployment compose project directory is not mounted.",
                retryable=False,
                details={
                    "project_dir": str(local_dir),
                    "failureClass": "policy_violation",
                },
            )
        compose_file = compose_file or self._compose_file_path()
        if not compose_file.exists():
            raise ToolFailure(
                error_code="POLICY_VIOLATION",
                message="Deployment compose file is not mounted.",
                retryable=False,
                details={
                    "compose_file": str(compose_file),
                    "failureClass": "policy_violation",
                },
            )
        command = [
            "docker",
            "compose",
            "--project-name",
            self.project_name,
            "--project-directory",
            str(host_dir),
            "-f",
            str(compose_file),
        ]
        if compose_file == self._compose_file_path():
            # A Windows rendered JSON file already includes these overrides.
            for override in self.override_files:
                command.extend(["-f", override])
        if include_env_file:
            # --env-file replaces Compose's implicit .env loading. Include the
            # deployment-owned configuration explicitly before the image-only
            # desired-state overlay, or unrelated auth/network values disappear.
            environment_files = [local_dir / ".env"]
            if self.env_file:
                environment_files.append(Path(self.env_file).expanduser())
            for env_file in dict.fromkeys(environment_files):
                if env_file.exists():
                    command.extend(["--env-file", str(env_file)])
        return command

    def _compose_command(
        self,
        command: Sequence[str],
        *,
        project_dir: Path | None = None,
        compose_file: Path | None = None,
        include_env_file: bool = True,
    ) -> list[str]:
        parts = list(command)
        if len(parts) < 3 or parts[0:2] != ["docker", "compose"]:
            raise ToolFailure(
                error_code="POLICY_VIOLATION",
                message="Deployment command must use docker compose.",
                retryable=False,
                details={
                    "command": parts,
                    "failureClass": "policy_violation",
                },
            )
        return [
            *self._compose_base_command(
                project_dir=project_dir,
                compose_file=compose_file,
                include_env_file=include_env_file,
            ),
            *parts[2:],
        ]

    def _requires_desktop_host_rewrite(self) -> bool:
        """Return True when the host project dir is not daemon-visible.

        Docker Desktop on Windows serves host files from
        ``/run/desktop/mnt/host/<drive>/...``. Both Windows drive-letter
        paths (``C:\\repo``) and WSL distro mounts (``/mnt/<drive>/...``)
        must be rewritten to that namespace before the daemon can mount
        them. Native Linux host paths pass through unchanged.
        """
        text = str(self.project_dir).strip()
        if len(text) >= 2 and text[1] == ":" and text[0].isalpha():
            return True
        return _is_wsl_distro_path(text)

    async def _use_desktop_host_rewrite(self) -> bool:
        """Decide whether daemon-bound Compose input needs the host rewrite.

        The daemon's recorded source for this worker's own checkout bind
        settles the question without guessing whenever it is readable. Only
        when that evidence is unavailable does the path's shape decide:
        Windows drive-letter paths are unambiguous Desktop signals. A bare
        ``/mnt/<drive>`` shape may instead be a native Linux mount, so it is
        rewritten only when the reachable daemon confirms Docker Desktop (or
        when the platform cannot be established, where rewritten binds still
        fail loudly instead of mounting empty directories). A confirmed
        non-Desktop daemon keeps the POSIX namespace untouched.

        A Windows drive-letter host directory is never usable as a Linux
        Compose ``--project-directory``: the client treats ``D:\\...`` as a
        relative path, resolving binds to
        ``/workspace/host_project/D:\\...`` and failing with ``too many
        colons``. Even when the daemon previously resolved that spelling,
        the Linux worker must render through its local checkout and map
        binds into the daemon's ``/run/desktop/mnt/host`` namespace.
        """
        if not self.local_project_dir:
            return False
        observed = await self._record_daemon_host_dir()
        effective = str(self._host_dir())
        if len(effective.strip()) >= 2 and effective.strip()[1] == ":" and effective.strip()[0].isalpha():
            # Windows effective host: Linux Compose cannot use it directly.
            return True
        if _is_wsl_distro_path(effective):
            if observed is not None:
                # The deployment proves this WSL spelling resolves (both
                # spellings resolve on Desktop, and Compose hashes the source
                # string). Keep it to avoid recreating every service,
                # including the socket proxy this updater talks to.
                return False
            if await _probe_docker_desktop_daemon() is False:
                return False
            return True
        if self._requires_desktop_host_rewrite():
            # Configured Windows/WSL with an already daemon-visible POSIX
            # effective (e.g. installed Desktop namespace): keep installed.
            if observed is not None:
                return False
            if _is_wsl_distro_path(str(self.project_dir)):
                if await _probe_docker_desktop_daemon() is False:
                    return False
            return True
        return False

    def _host_bind_source_for_local_path(self, local_source: str) -> str:
        local_dir = str(self._local_dir()).replace("\\", "/").rstrip("/")
        normalized = local_source.replace("\\", "/")
        if normalized == local_dir:
            suffix = ""
        elif normalized.startswith(local_dir + "/"):
            suffix = normalized[len(local_dir) + 1 :]
        else:
            return local_source
        # Prefer the daemon-proven host directory when available so the
        # rewritten source keeps the deployment's existing spelling family
        # (same drive/tail); fall back to the configured path for the
        # no-evidence guess. Both Windows and WSL spellings translate to
        # the same Desktop namespace for the same checkout.
        try:
            effective = str(self._host_dir())
        except Exception:
            effective = str(self.project_dir)
        host_dir = (_docker_desktop_host_path(effective) or effective).rstrip("\\/")
        if not suffix:
            return host_dir
        separator = "/" if "/" in host_dir else "\\"
        return host_dir + separator + suffix.replace("/", separator)

    def _rewrite_local_bind_sources_to_host(
        self, compose_config: Mapping[str, Any]
    ) -> dict[str, Any]:
        rewritten = dict(compose_config)
        services = rewritten.get("services")
        if not isinstance(services, Mapping):
            return rewritten
        rewritten_services: dict[str, Any] = {}
        for service_name, raw_service in services.items():
            if not isinstance(raw_service, Mapping):
                rewritten_services[str(service_name)] = raw_service
                continue
            service = dict(raw_service)
            volumes = service.get("volumes")
            if isinstance(volumes, list):
                rewritten_volumes: list[Any] = []
                for raw_volume in volumes:
                    if isinstance(raw_volume, Mapping):
                        volume = dict(raw_volume)
                        source = volume.get("source")
                        if volume.get("type") == "bind" and isinstance(source, str):
                            host_source = self._host_bind_source_for_local_path(source)
                            if host_source != source:
                                volume["source"] = host_source
                                # A missing checkout must fail before Docker can
                                # create an empty directory over image contents.
                                volume["bind"] = {
                                    **volume.get("bind", {}),
                                    "create_host_path": False,
                                }
                        rewritten_volumes.append(volume)
                    else:
                        rewritten_volumes.append(raw_volume)
                service["volumes"] = rewritten_volumes
            rewritten_services[str(service_name)] = service
        rewritten["services"] = rewritten_services
        return rewritten

    async def _write_desktop_host_resolved_compose_file(
        self, env: Mapping[str, str]
    ) -> Path:
        resolved = [
            *self._compose_base_command(project_dir=self._local_dir()),
            "config",
            "--format",
            "json",
        ]
        process = await asyncio.create_subprocess_exec(
            *resolved,
            cwd=str(self._local_dir()),
            env=dict(env),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=self.command_timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            raise ToolFailure(
                error_code="DEPLOYMENT_COMMAND_FAILED",
                message="Deployment compose config command timed out.",
                retryable=False,
                details={
                    "command": resolved,
                    "timeoutSeconds": self.command_timeout_seconds,
                    "failureClass": "compose_config_validation_failure",
                },
            ) from exc
        if process.returncode != 0:
            raise ToolFailure(
                error_code="DEPLOYMENT_COMMAND_FAILED",
                message=(
                    "Deployment compose config command failed while preparing "
                    "host-safe compose input."
                ),
                retryable=False,
                details={
                    "command": resolved,
                    "exit_code": process.returncode,
                    "stderr": _tail_text(stderr, max_chars=2000),
                    "failureClass": "compose_config_validation_failure",
                },
            )
        try:
            parsed = json.loads(stdout.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ToolFailure(
                error_code="DEPLOYMENT_COMMAND_FAILED",
                message="Deployment compose config returned invalid JSON.",
                retryable=False,
                details={
                    "command": resolved,
                    "stdout": _tail_text(stdout, max_chars=2000),
                    "stderr": _tail_text(stderr, max_chars=2000),
                    "failureClass": "compose_config_validation_failure",
                },
            ) from exc
        if not isinstance(parsed, Mapping):
            raise ToolFailure(
                error_code="DEPLOYMENT_COMMAND_FAILED",
                message="Deployment compose config returned an invalid payload.",
                retryable=False,
                details={
                    "command": resolved,
                    "stderr": _tail_text(stderr, max_chars=2000),
                    "failureClass": "compose_config_validation_failure",
                },
            )
        rewritten = self._rewrite_local_bind_sources_to_host(parsed)
        handle = tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            prefix="moonmind-compose-",
            suffix=".json",
            delete=False,
        )
        with handle:
            json.dump(rewritten, handle, separators=(",", ":"))
            handle.write("\n")
        return Path(handle.name)

    def _ensure_host_project_read_alias(self) -> None:
        """Expose the local checkout at the host path for Compose-side file reads."""

        host_dir = self._host_dir()
        local_dir = self._local_dir()
        if host_dir == local_dir:
            return
        if not host_dir.is_absolute():
            # Windows host paths are not representable as Linux filesystem
            # aliases inside the worker. They continue to rely on explicit
            # local compose-file remapping.
            return
        if host_dir.is_symlink() and not host_dir.exists():
            # Broken symlink at the alias path: clear it so the create path can
            # reinstall a valid link below.
            with contextlib.suppress(OSError):
                host_dir.unlink()
        if host_dir.exists():
            try:
                already_aliased = host_dir.resolve() == local_dir.resolve()
            except OSError:
                already_aliased = False
            if already_aliased:
                return
            raise ToolFailure(
                error_code="POLICY_VIOLATION",
                message=(
                    "Deployment compose project path already exists at the worker's "
                    "host path but does not resolve to the active checkout."
                ),
                retryable=False,
                details={
                    "project_dir": str(host_dir),
                    "local_project_dir": str(local_dir),
                    "failureClass": "policy_violation",
                },
            )
        parent = host_dir.parent
        if parent.exists() and not parent.is_dir():
            raise ToolFailure(
                error_code="POLICY_VIOLATION",
                message="Deployment compose project path parent is not a directory.",
                retryable=False,
                details={
                    "project_dir": str(host_dir),
                    "parent": str(parent),
                    "failureClass": "policy_violation",
                },
            )
        try:
            parent.mkdir(parents=True, exist_ok=True)
            host_dir.symlink_to(local_dir, target_is_directory=True)
        except FileExistsError:
            # Race: another worker installed the alias between our checks.
            return
        except OSError as exc:
            raise ToolFailure(
                error_code="POLICY_VIOLATION",
                message=(
                    "Deployment compose project directory is not readable at its "
                    "host path inside the worker."
                ),
                retryable=False,
                details={
                    "project_dir": str(host_dir),
                    "local_project_dir": str(local_dir),
                    "failureClass": "policy_violation",
                },
            ) from exc

    async def _run_compose_command(
        self,
        command: Sequence[str],
        *,
        requested_image: str | None = None,
        max_stdout_chars: int | None = 512,
        max_stderr_chars: int | None = 512,
    ) -> Mapping[str, Any]:
        await self._record_daemon_host_dir()
        self._ensure_host_project_read_alias()
        env = os.environ.copy()
        if requested_image:
            env["MOONMIND_IMAGE"] = requested_image
        temp_compose_file: Path | None = None
        if await self._use_desktop_host_rewrite():
            temp_compose_file = await self._write_desktop_host_resolved_compose_file(env)
            resolved = self._compose_command(
                command,
                project_dir=self._local_dir(),
                compose_file=temp_compose_file,
                include_env_file=False,
            )
        else:
            resolved = self._compose_command(command)
        process = await asyncio.create_subprocess_exec(
            *resolved,
            cwd=str(self._local_dir()),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=self.command_timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            raise ToolFailure(
                error_code="DEPLOYMENT_COMMAND_FAILED",
                message="Deployment compose command timed out.",
                retryable=False,
                details={
                    "command": resolved,
                    "timeoutSeconds": self.command_timeout_seconds,
                    "failureClass": "compose_config_validation_failure",
                },
            ) from exc
        finally:
            if temp_compose_file is not None:
                with contextlib.suppress(OSError):
                    temp_compose_file.unlink()
        return {
            "command": resolved,
            "exitCode": process.returncode,
            "stdout": _tail_text(stdout, max_chars=max_stdout_chars),
            "stderr": _tail_text(stderr, max_chars=max_stderr_chars),
        }

    async def _run_compose_json(self, args: Sequence[str]) -> list[Mapping[str, Any]]:
        result = await self._run_compose_command(
            ("docker", "compose", *args),
            max_stdout_chars=None,
            max_stderr_chars=2000,
        )
        _ensure_command_succeeded("config", result)
        stdout = str(result.get("stdout") or "")
        if stdout.strip():
            try:
                return _parse_json_records(stdout)
            except json.JSONDecodeError as exc:
                raise ToolFailure(
                    error_code="DEPLOYMENT_COMMAND_FAILED",
                    message="Deployment compose command returned invalid JSON.",
                    retryable=False,
                    details={
                        "phase": "config",
                        "command": result.get("command"),
                        "stdout": _tail_text(stdout.encode("utf-8"), max_chars=2000),
                        "stderr": result.get("stderr"),
                        "failureClass": "compose_config_validation_failure",
                    },
                ) from exc
        raise ToolFailure(
            error_code="DEPLOYMENT_COMMAND_FAILED",
            message="Deployment compose command returned no JSON output.",
            retryable=False,
            details={
                "phase": "config",
                "command": result.get("command"),
                "stderr": result.get("stderr"),
                "failureClass": "compose_config_validation_failure",
            },
        )

    async def _run_compose_services(self) -> tuple[str, ...]:
        result = await self._run_compose_command(
            ("docker", "compose", "config", "--services"),
            max_stdout_chars=None,
            max_stderr_chars=2000,
        )
        _ensure_command_succeeded("config", result)
        return tuple(
            line.strip()
            for line in str(result.get("stdout") or "").splitlines()
            if line.strip()
        )

    async def _run_compose_config_service_images(self) -> Mapping[str, str]:
        result = await self._run_compose_command(
            ("docker", "compose", "config", "--format", "json"),
            max_stdout_chars=None,
            max_stderr_chars=2000,
        )
        _ensure_command_succeeded("config", result)
        stdout = str(result.get("stdout") or "")
        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise ToolFailure(
                error_code="DEPLOYMENT_COMMAND_FAILED",
                message="Deployment compose config returned invalid JSON.",
                retryable=False,
                details={
                    "phase": "config",
                    "command": result.get("command"),
                    "stdout": _tail_text(stdout.encode("utf-8"), max_chars=2000),
                    "stderr": result.get("stderr"),
                    "failureClass": "compose_config_validation_failure",
                },
            ) from exc
        if not isinstance(parsed, Mapping):
            raise ToolFailure(
                error_code="DEPLOYMENT_COMMAND_FAILED",
                message="Deployment compose config returned an invalid payload.",
                retryable=False,
                details={
                    "phase": "config",
                    "command": result.get("command"),
                    "stderr": result.get("stderr"),
                    "failureClass": "compose_config_validation_failure",
                },
            )
        services = parsed.get("services")
        if not isinstance(services, Mapping):
            return {}
        configured_images: dict[str, str] = {}
        for service_name, service_config in services.items():
            if not isinstance(service_config, Mapping):
                continue
            image = str(service_config.get("image") or "").strip()
            if image:
                configured_images[str(service_name)] = image
        return configured_images

    async def _inspect_image(self, requested_image: str) -> Mapping[str, Any]:
        process = await asyncio.create_subprocess_exec(
            "docker",
            "image",
            "inspect",
            requested_image,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        if process.returncode != 0:
            raise ToolFailure(
                error_code="DEPLOYMENT_COMMAND_FAILED",
                message="Pulled deployment image could not be inspected.",
                retryable=False,
                details={
                    "requestedImage": requested_image,
                    "stderr": _tail_text(stderr),
                    "failureClass": "image_pull_failure",
                },
            )
        parsed = json.loads(stdout.decode("utf-8"))
        if not isinstance(parsed, list) or not parsed or not isinstance(parsed[0], Mapping):
            raise ToolFailure(
                error_code="DEPLOYMENT_COMMAND_FAILED",
                message="Docker image inspect returned an invalid payload.",
                retryable=False,
                details={
                    "requestedImage": requested_image,
                    "failureClass": "image_pull_failure",
                },
            )
        return dict(parsed[0])


def _compose_up_target_services(args: Sequence[str]) -> tuple[str, ...]:
    services: list[str] = []
    passthrough = False
    skip_next = False
    for raw in args[3:]:
        part = str(raw)
        if skip_next:
            skip_next = False
            continue
        if passthrough:
            services.append(part)
            continue
        if part == "--":
            passthrough = True
            continue
        if part.startswith("-"):
            # Option values (for example ``--pull never``) are not services.
            option_name = part.split("=", 1)[0]
            if option_name in _COMPOSE_OPTION_FLAGS_WITH_VALUES and "=" not in part:
                skip_next = True
            continue
        services.append(part)
    return tuple(services)


def _normalized_service_names(services: Sequence[str]) -> set[str]:
    return {
        str(service or "").strip().lower()
        for service in services
        if str(service or "").strip()
    }


def _service_is_excluded(service_name: str, excluded_services: set[str]) -> bool:
    normalized = str(service_name or "").strip().lower()
    return bool(normalized) and any(
        _service_name_matches(normalized, excluded_service)
        for excluded_service in excluded_services
    )


def _service_name_matches(value: Any, normalized_service: str) -> bool:
    candidate = str(value or "").strip().lower()
    if not candidate:
        return False
    return candidate == normalized_service or bool(
        re.search(rf"(^|[-_]){re.escape(normalized_service)}[-_]\d+$", candidate)
    )


def _compact_mapping(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if value is not None}


def _redact_sensitive(value: Any, key: str | None = None) -> Any:
    if key and _SENSITIVE_KEY_PATTERN.search(key):
        return _REDACTED
    if isinstance(value, Mapping):
        return {str(k): _redact_sensitive(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_sensitive(item, key) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_sensitive(item, key) for item in value)
    if isinstance(value, str):
        return _SENSITIVE_VALUE_PATTERN.sub(_REDACTED, value)
    return value


# Observing an installed controller's operation: bounded ordinary reads for
# at most the controller's pull and apply budgets plus margin.
CONTROLLER_OBSERVE_INTERVAL_SECONDS: float = 10
CONTROLLER_OBSERVE_TIMEOUT_SECONDS: float = 2100
_CONTROLLER_OPEN_STATUSES = frozenset({"QUEUED", "RUNNING"})


def _controller_failure(exc: DeploymentOperationError) -> ToolFailure:
    return ToolFailure(
        error_code=exc.code.upper(),
        message=exc.message,
        # An unavailable controller is retried by observing again under the
        # same identity; a refusal is a decision, not a transient failure. A
        # missing controller is not transient either: only the host command
        # installs one, so retrying would spend the whole Activity budget.
        retryable=exc.status_code == 503
        and exc.code != controller_not_installed_error().code,
        details={**exc.details, "failureClass": "deployment_controller"},
    )


def _controller_tool_result(
    operation: Mapping[str, Any],
    requested_image: str,
    *,
    refresh: ControllerRefresh | None = None,
) -> ToolResult:
    status = controller_action_status(str(operation.get("status") or ""))
    installed = operation.get("installed") if isinstance(operation.get("installed"), Mapping) else {}
    installed_image = str((installed or {}).get("image") or "") or None
    verification = [
        {"name": str(check.get("name")), "status": str(check.get("status")), "detail": check.get("detail")}
        for check in list(operation.get("verification") or [])
        if isinstance(check, Mapping)
    ]
    outputs: dict[str, Any] = {
        "owner": "controller",
        "operationId": str(operation.get("operationId") or ""),
        "status": status,
        "requestedImage": requested_image,
        "installedImage": installed_image,
        "resolvedDigest": (
            installed_image.rsplit("@", 1)[1] if installed_image and "@" in installed_image else None
        ),
        "verification": verification,
        "retryAllowed": status == "FAILED",
    }
    if refresh is not None:
        # Recovery evidence sits beside, never in place of, the original error.
        outputs["controllerRefresh"] = {
            "refreshed": refresh.refreshed,
            "detail": refresh.detail,
        }
    if status != "SUCCEEDED":
        reason = str(
            operation.get("errorSummary")
            or operation.get("supersededReason")
            or "; ".join(
                f"{check['name']}: {check['status']}"
                for check in verification
                if check["status"] != "passed"
            )
            or "The controller did not verify the requested deployment."
        )
        outputs["failure"] = {
            "class": "verification_failure" if status == "PARTIALLY_VERIFIED" else "deployment_failure",
            "reason": _redact_sensitive(reason),
            "retryable": False,
        }
    return ToolResult(
        status="COMPLETED" if status == "SUCCEEDED" else "FAILED",
        outputs=_redact_sensitive(outputs),
        progress={"percent": 100, "state": status, "message": f"Controller operation {outputs['operationId']}: {status}"},
    )


async def _execute_through_controller(
    endpoint: ControllerEndpoint,
    inputs: Mapping[str, Any],
    context: Mapping[str, Any],
) -> ToolResult:
    """Submit and observe the installed controller's operation.

    The workflow is only a submit/observe adapter: it never runs its own
    Compose mutation beside the controller. Its durable execution identity
    names the controller operation, so an activity retry reattaches and an
    exhausted operation is retried only through the controller's explicit
    Retry, not by redelivering this activity.
    """
    parsed = _parse_inputs(inputs)
    image = parsed["image"]
    requested_image = (
        f"{image['repository']}@{image['resolvedDigest']}"
        if image.get("resolvedDigest")
        else _requested_image(parsed)
    )
    identity = str(context.get("idempotency_key") or context.get("workflow_id") or "").strip()
    if not identity:
        raise ToolFailure(
            "INVALID_INPUT",
            "A controller-owned update requires a durable execution identity.",
            False,
            details={"failureClass": "invalid_input"},
        )
    operation_id = "wf-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
    refresh: ControllerRefresh | None = None
    try:
        await asyncio.to_thread(
            ensure_controller_capabilities, endpoint,
            stack=parsed["stack"], desired_image=requested_image,
        )
        operation = await asyncio.to_thread(
            submit_controller_update,
            endpoint,
            operation_id=operation_id,
            stack=parsed["stack"],
            desired_image=requested_image,
            reason=parsed["reason"] or "",
        )
        observed_id = str(operation.get("operationId") or operation_id)
        operation = await _observe_controller_operation(
            endpoint, observed_id, operation
        )
        # The installed controller applied first. A capable controller can
        # still carry a defect its requested release fixes, so its failure
        # earns one attempt by the requested release's own controller.
        if controller_action_status(str(operation.get("status") or "")) == "FAILED":
            refresh = await asyncio.to_thread(
                refresh_controller_to_requested,
                endpoint,
                stack=parsed["stack"],
                desired_image=requested_image,
            )
        if refresh is not None and refresh.refreshed:
            operation = await asyncio.to_thread(
                retry_controller_operation, endpoint, observed_id
            )
            operation = await _observe_controller_operation(
                endpoint, observed_id, operation
            )
    except DeploymentOperationError as exc:
        raise _controller_failure(exc) from None
    return _controller_tool_result(operation, requested_image, refresh=refresh)


async def _observe_controller_operation(
    endpoint: ControllerEndpoint, observed_id: str, operation: dict[str, Any]
) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + CONTROLLER_OBSERVE_TIMEOUT_SECONDS
    while controller_action_status(str(operation.get("status") or "")) in _CONTROLLER_OPEN_STATUSES:
        if loop.time() > deadline:
            raise ToolFailure(
                "DEPLOYMENT_CONTROLLER_OBSERVATION_TIMEOUT",
                f"Controller operation {observed_id} is still running; observe it in "
                "Settings Operations.",
                True,
                details={"operationId": observed_id, "failureClass": "deployment_controller"},
            )
        await asyncio.sleep(CONTROLLER_OBSERVE_INTERVAL_SECONDS)
        try:
            latest = await asyncio.to_thread(
                observe_controller_operation, endpoint, observed_id
            )
        except ControllerTransportError:
            # An observer outage is not a failed update; keep observing.
            continue
        if latest is not None:
            operation = latest
    return operation


def build_deployment_update_handler():
    async def _handler(
        inputs: Mapping[str, Any], context: Mapping[str, Any] | None = None
    ) -> ToolResult:
        endpoint = resolve_controller_endpoint()
        if endpoint is None:
            # The standalone controller is the only updater. Without one this
            # tool refuses exactly as the Operations API does.
            raise _controller_failure(controller_not_installed_error())
        return await _execute_through_controller(endpoint, inputs, dict(context or {}))

    return _handler


def register_deployment_update_tool_handler(dispatcher: Any) -> None:
    dispatcher.register_skill(
        skill_name=DEPLOYMENT_UPDATE_TOOL_NAME,
        handler=build_deployment_update_handler(),
    )


def _parse_inputs(inputs: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(inputs, Mapping):
        raise ToolFailure(
            "INVALID_INPUT",
            "Deployment inputs must be an object.",
            False,
            details={"failureClass": "invalid_input"},
        )
    forbidden = {"command", "composeFile", "hostPath", "updaterRunnerImage"}
    found_forbidden = sorted(forbidden.intersection(inputs.keys()))
    if found_forbidden:
        raise ToolFailure(
            error_code="INVALID_INPUT",
            message="Deployment update inputs contain forbidden fields.",
            retryable=False,
            details={"fields": found_forbidden, "failureClass": "invalid_input"},
        )

    image = inputs.get("image")
    if not isinstance(image, Mapping):
        raise ToolFailure(
            "INVALID_INPUT",
            "Deployment image must be an object.",
            False,
            details={"failureClass": "invalid_input"},
        )

    stack = _required_string(inputs.get("stack"), "stack")
    if stack not in DEPLOYMENT_UPDATE_STACKS:
        raise ToolFailure(
            error_code="INVALID_INPUT",
            message=f"Unsupported deployment stack '{stack}'.",
            retryable=False,
            details={
                "stack": stack,
                "allowed_stacks": sorted(DEPLOYMENT_UPDATE_STACKS),
                "failureClass": "invalid_input",
            },
        )

    parsed = {
        "stack": stack,
        "image": {
            "repository": _required_string(image.get("repository"), "image.repository"),
            "reference": _required_string(image.get("reference"), "image.reference"),
        },
        "mode": str(inputs.get("mode") or "changed_services").strip(),
        "removeOrphans": _optional_bool(inputs, "removeOrphans", default=False),
        "wait": _optional_bool(inputs, "wait", default=True),
        "reason": _optional_string(inputs.get("reason")),
    }
    resolved_digest = image.get("resolvedDigest")
    if resolved_digest is not None and str(resolved_digest).strip():
        parsed["image"]["resolvedDigest"] = str(resolved_digest).strip()
    return parsed


def _requested_image(parsed: Mapping[str, Any]) -> str:
    image = parsed["image"]
    assert isinstance(image, Mapping)
    reference = str(image["reference"])
    separator = "@" if reference.startswith("sha256:") else ":"
    return f"{image['repository']}{separator}{reference}"


def _required_string(value: Any, field_name: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ToolFailure(
            error_code="INVALID_INPUT",
            message=f"{field_name} is required.",
            retryable=False,
            details={"field": field_name, "failureClass": "invalid_input"},
        )
    return normalized


def _validate_stack_path_component(value: Any) -> str:
    normalized = _required_string(value, "stack")
    if not _STACK_PATH_COMPONENT_PATTERN.fullmatch(normalized):
        raise ToolFailure(
            error_code="INVALID_STACK_NAME",
            message=f"Invalid stack name '{normalized}'.",
            retryable=False,
            details={"stack": normalized, "failureClass": "invalid_input"},
        )
    return normalized


def _optional_string(value: Any) -> str | None:
    normalized = str(value or "").strip()
    return normalized or None


def _optional_bool(
    inputs: Mapping[str, Any], field_name: str, *, default: bool
) -> bool:
    if field_name not in inputs:
        return default
    value = inputs[field_name]
    if not isinstance(value, bool):
        raise ToolFailure(
            error_code="INVALID_INPUT",
            message=f"{field_name} must be a boolean.",
            retryable=False,
            details={
                "field": field_name,
                "value_type": type(value).__name__,
                "failureClass": "invalid_input",
            },
        )
    return value


def _ensure_command_succeeded(phase: str, result: Mapping[str, Any]) -> None:
    failure_class = _command_failure_class(phase, result)
    if not isinstance(result, Mapping):
        raise ToolFailure(
            error_code="DEPLOYMENT_COMMAND_FAILED",
            message=f"Deployment {phase} command returned an invalid result.",
            retryable=False,
            details={
                "phase": phase,
                "result_type": type(result).__name__,
                "failureClass": failure_class,
            },
        )
    for key in ("exitCode", "exit_code", "returncode"):
        if key in result:
            try:
                code = int(result[key])
            except (TypeError, ValueError) as exc:
                raise ToolFailure(
                    error_code="DEPLOYMENT_COMMAND_FAILED",
                    message=(
                        f"Deployment {phase} command returned a non-numeric exit code."
                    ),
                    retryable=False,
                    details={
                        "phase": phase,
                        "field": key,
                        "value": result[key],
                        "failureClass": failure_class,
                    },
                ) from exc
            if code != 0:
                raise ToolFailure(
                    error_code="DEPLOYMENT_COMMAND_FAILED",
                    message=f"Deployment {phase} command failed with exit code {code}.",
                    retryable=False,
                    details={
                        "phase": phase,
                        "exit_code": code,
                        "result": dict(result),
                        "failureClass": failure_class,
                    },
                )
            return
    for key in ("ok", "success", "succeeded"):
        if key in result:
            if result[key] is not True:
                raise ToolFailure(
                    error_code="DEPLOYMENT_COMMAND_FAILED",
                    message=f"Deployment {phase} command reported failure.",
                    retryable=False,
                    details={
                        "phase": phase,
                        "field": key,
                        "result": dict(result),
                        "failureClass": failure_class,
                    },
                )
            return
    status = str(result.get("status") or "").strip().lower()
    if status:
        if status not in {"completed", "succeeded", "success", "ok"}:
            raise ToolFailure(
                error_code="DEPLOYMENT_COMMAND_FAILED",
                message=f"Deployment {phase} command reported status '{status}'.",
                retryable=False,
                details={
                    "phase": phase,
                    "status": status,
                    "result": dict(result),
                    "failureClass": failure_class,
                },
            )
        return
    raise ToolFailure(
        error_code="DEPLOYMENT_COMMAND_FAILED",
        message=f"Deployment {phase} command result did not include a success signal.",
        retryable=False,
        details={
            "phase": phase,
            "result": dict(result),
            "failureClass": failure_class,
        },
    )


def _command_failure_class(phase: str, result: Mapping[str, Any] | None = None) -> str:
    stderr = (
        str(result.get("stderr") or "").lower() if isinstance(result, Mapping) else ""
    )
    if any(
        marker in stderr
        for marker in (
            "failed to connect to the docker api",
            "cannot connect to the docker daemon",
            "error during connect:",
        )
    ):
        return "runner_unavailable"
    if phase == "pull" or phase.startswith("pull "):
        return "image_pull_failure"
    if phase == "up":
        return "service_recreation_failure"
    if phase.startswith("one-shot service "):
        return "one_shot_service_failure"
    return "compose_config_validation_failure"


def _parse_json_records(payload: str) -> list[Mapping[str, Any]]:
    text = str(payload or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        records: list[Mapping[str, Any]] = []
        for line in text.splitlines():
            candidate = line.strip()
            if not candidate:
                continue
            parsed_line = json.loads(candidate)
            if isinstance(parsed_line, Mapping):
                records.append(dict(parsed_line))
        return records
    if isinstance(parsed, list):
        return [dict(item) for item in parsed if isinstance(item, Mapping)]
    if isinstance(parsed, Mapping):
        return [dict(parsed)]
    return []


def _split_requested_image(requested_image: str) -> tuple[str, str]:
    if "@" in requested_image:
        repository, reference = requested_image.rsplit("@", 1)
        return repository, reference
    repository, separator, reference = requested_image.rpartition(":")
    if not separator or "/" not in repository:
        return requested_image, ""
    return repository, reference


def _desired_requested_image(payload: Mapping[str, Any]) -> str:
    repository = _required_string(payload.get("imageRepository"), "imageRepository")
    reference = _required_string(payload.get("requestedReference"), "requestedReference")
    separator = "@" if reference.startswith("sha256:") else ":"
    return f"{repository}{separator}{reference}"


def _desired_deployed_image(payload: Mapping[str, Any]) -> str:
    repository = _required_string(payload.get("imageRepository"), "imageRepository")
    resolved_digest = str(payload.get("resolvedDigest") or "").strip()
    if resolved_digest:
        return f"{repository}@{resolved_digest}"
    return _desired_requested_image(payload)


def _env_value(value: Any) -> str:
    text = str(value or "").strip()
    return text.replace("\r", "").replace("\n", " ")


def _compose_env_value(value: Any) -> str:
    return _env_value(value).replace("\\", "\\\\").replace('"', '\\"')


def _normalize_deployment_state_file_permissions(path: Path) -> None:
    with contextlib.suppress(OSError):
        parent_stat = path.parent.stat()
        geteuid = getattr(os, "geteuid", lambda: -1)
        if hasattr(os, "chown") and geteuid() == 0:
            os.chown(path, parent_stat.st_uid, parent_stat.st_gid)
    with contextlib.suppress(OSError):
        path.chmod(0o664)


def _atomic_write_bytes(
    path: Path,
    payload: bytes,
    *,
    normalize_permissions: bool = False,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        if normalize_permissions:
            _normalize_deployment_state_file_permissions(path)
        _fsync_parent_directory(path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temp_path.unlink()


def _fsync_parent_directory(path: Path) -> None:
    if hasattr(os, "O_DIRECTORY"):
        with contextlib.suppress(OSError):
            dir_fd = os.open(str(path.parent), os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)


def _write_desired_state_files(
    env_path: Path,
    json_path: Path,
    env_payload: Mapping[str, Any],
    record: Mapping[str, Any],
) -> None:
    env_text = "".join(
        f'{key}="{_compose_env_value(value)}"\n'
        for key, value in env_payload.items()
        if _env_value(value)
    )
    _atomic_write_bytes(
        env_path,
        env_text.encode("utf-8"),
        normalize_permissions=True,
    )
    json_text = json.dumps(record, sort_keys=True, default=str, indent=2) + "\n"
    _atomic_write_bytes(
        json_path,
        json_text.encode("utf-8"),
        normalize_permissions=True,
    )


_ENV_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=\"(.*)\"$")


def _unescape_desired_state_env_value(text: str) -> str:
    """Invert :func:`_compose_env_value` for values this store wrote."""
    out: list[str] = []
    escaped = False
    for char in text:
        if escaped:
            out.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        else:
            out.append(char)
    if escaped:
        out.append("\\")
    return "".join(out)


def _parse_desired_state_env(
    text: str,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Split desired-state env text into entries and preserved lines.

    Returns ``(entries, preserved)`` where entries are ``(key, value)``
    pairs in file order (last duplicate wins) and preserved holds every
    line this store did not author (comments, blanks, unparseable lines),
    kept verbatim so merges never drop operator content.
    """
    entries: list[tuple[str, str]] = []
    seen: dict[str, int] = {}
    preserved: list[str] = []
    for line in text.splitlines():
        match = _ENV_LINE_RE.fullmatch(line.strip())
        if match is None:
            preserved.append(line)
            continue
        key = match.group(1)
        value = _unescape_desired_state_env_value(match.group(2))
        if key in seen:
            entries[seen[key]] = (key, value)
        else:
            seen[key] = len(entries)
            entries.append((key, value))
    return entries, preserved


def _read_desired_state_files(
    env_path: Path,
    json_path: Path,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Read desired-state files tolerantly; missing files read as empty."""
    try:
        env_text = env_path.expanduser().read_text(encoding="utf-8")
    except OSError:
        env_text = ""
    entries, _preserved = _parse_desired_state_env(env_text)
    try:
        record_text = json_path.expanduser().read_text(encoding="utf-8")
    except OSError:
        return dict(entries), {}
    try:
        record = json.loads(record_text)
    except ValueError:
        return dict(entries), {}
    if not isinstance(record, dict):
        return dict(entries), {}
    return dict(entries), record


def _merge_desired_state_files(
    env_path: Path,
    json_path: Path,
    env_updates: Mapping[str, Any],
    json_updates: Mapping[str, Any],
) -> None:
    """Merge updates into desired-state files, preserving other entries."""
    try:
        env_text = env_path.expanduser().read_text(encoding="utf-8")
    except OSError:
        env_text = ""
    entries, preserved = _parse_desired_state_env(env_text)
    merged = dict(entries)
    for key, value in env_updates.items():
        text = _env_value(value)
        if text:
            merged[str(key)] = text
        else:
            merged.pop(str(key), None)
    ordered = [(key, merged[key]) for key, _ in entries if key in merged]
    ordered.extend(
        (str(key), merged[str(key)])
        for key in env_updates
        if _env_value(env_updates[key]) and str(key) not in dict(entries)
    )
    lines = [f'{key}="{_compose_env_value(value)}"\n' for key, value in ordered]
    lines.extend(
        line + "\n" for line in preserved if line.strip()
    )
    _atomic_write_bytes(
        env_path.expanduser(),
        "".join(lines).encode("utf-8"),
        normalize_permissions=True,
    )
    _existing_env, record = _read_desired_state_files(env_path, json_path)
    record = {**record, **{str(k): v for k, v in json_updates.items()}}
    json_text = json.dumps(record, sort_keys=True, default=str, indent=2) + "\n"
    _atomic_write_bytes(
        json_path.expanduser(),
        json_text.encode("utf-8"),
        normalize_permissions=True,
    )


def _execution_ref_from_context(context: Mapping[str, Any]) -> Mapping[str, Any] | None:
    workflow_id = str(context.get("workflow_id") or "").strip()
    run_id = str(context.get("run_id") or "").strip()
    if not workflow_id or not run_id:
        return None
    return {
        "namespace": str(context.get("namespace") or "default"),
        "workflow_id": workflow_id,
        "run_id": run_id,
        "link_type": "deployment.evidence",
        "label": "deployment update evidence",
    }


def _stable_ref(kind: str, payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    digest = hashlib.sha256(kind.encode("utf-8") + b"\0" + encoded).hexdigest()
    return f"art:sha256:{digest}"


def _utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


__all__ = [
    "ComposeVerification",
    "DEPLOYMENT_UPDATE_STACKS",
    "FileDeploymentUpdateLockManager",
    "FileDesiredStateStore",
    "HostDockerComposeRunner",
    "InMemoryEvidenceWriter",
    "TemporalDeploymentEvidenceWriter",
    "build_deployment_update_handler",
    "register_deployment_update_tool_handler",
]
