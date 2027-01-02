"""Adapter policy/hardening coverage for MoonLadderStudios/MoonMind#3254."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from unittest.mock import AsyncMock

import pytest

from moonmind.config.container_backend_settings import (
    CACHE_SOURCES_ENV_KEY,
    ContainerBackendReadinessError,
    resolve_container_backend_settings,
)
from moonmind.schemas.container_job_models import (
    AuxiliaryOutcome,
    ContainerJobActivityRequest,
    ContainerJobBackendError,
    ContainerJobFailureClass,
)
from moonmind.security.egress import (
    CONTROL_PLANE_NETWORK_REF,
    DEFAULT_EGRESS_PROFILE,
    EGRESS_FILE_DIGESTS,
    EGRESS_NETWORK_REF,
    ENFORCER_IMPLEMENTATION,
    OMNIGENT_EGRESS_NETWORK_REF,
    PROXY_URL,
)
from moonmind.security.egress_conformance_evidence import (
    parse_and_verify_conformance_evidence,
    verify_evidence_digest,
)
from moonmind.workflows.temporal.container_job_backend import (
    LABEL_BACKEND_REF,
    LABEL_CORRELATION,
    LABEL_EXPIRES_AT,
    LABEL_OBJECT_KIND,
    LABEL_OWNERSHIP,
    LABEL_OWNERSHIP_SCHEMA,
    OWNERSHIP_SCHEMA_VERSION,
    ContainerJobBackend,
    DockerContainerJobBackend,
    FilesystemCapacityAdmissionLock,
)
from moonmind.workflows.temporal.container_image_acquisition import (
    ImageAcquisitionError,
)

JOB_ID = "container-job:0123456789abcdef0123456789abcdef"


def _expected_applied_rule_digest() -> str:
    applied = {
        "profileDigest": DEFAULT_EGRESS_PROFILE.digest,
        "configDigest": "sha256:"
        + hashlib.sha256(
            json.dumps(
                EGRESS_FILE_DIGESTS, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest(),
        "gatewayImageDigest": "sha256:gateway-image",
        "internal": True,
        "ipv6": False,
        "idleSeconds": DEFAULT_EGRESS_PROFILE.idle_seconds,
        "gatewayNetworks": sorted(
            {
                EGRESS_NETWORK_REF,
                "moonmind_sandbox-egress-network",
                OMNIGENT_EGRESS_NETWORK_REF,
                CONTROL_PLANE_NETWORK_REF,
            }
        ),
        "enforcer": ENFORCER_IMPLEMENTATION,
    }
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(applied, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )


def _request(tmp_path, **spec_overrides) -> ContainerJobActivityRequest:
    spec = {
        "image": "python:3.13",
        "workspaceRef": {"kind": "sandbox", "workspaceId": "art_workspace"},
        "command": ["python", "-V"],
        "resources": {"cpuMillis": 1000, "memoryMiB": 512},
        "timeoutSeconds": 60,
    }
    spec.update(spec_overrides)
    payload = {
        "jobId": JOB_ID,
        "ownershipToken": f"{JOB_ID}:v1",
        "request": {
            "idempotencyKey": "issue-3254",
            "source": {"source": "workflow", "workflowId": "mm:3254"},
            "spec": spec,
        },
        "resolvedWorkspaceRef": str(tmp_path / "art_workspace"),
        "resolvedImageRef": "sha256:" + "a" * 64,
    }
    return ContainerJobActivityRequest.model_validate(payload)


def _recording_runner(commands, *, ownership: bytes | None = None, missing=True):
    async def runner(args):
        args = tuple(args)
        commands.append(args)
        if args[:3] == ("inspect", "--format", "{{json .Config.Labels}}"):
            if ownership is None:
                return (1, b"", b"no such container") if missing else (0, b"", b"")
            return 0, b'{"moonmind.ownership":"' + ownership + b'"}', b""
        if args[0] == "version":
            return 0, b"27.0.0", b""
        return 0, b"", b""

    return runner


def test_production_backend_satisfies_protocol() -> None:
    assert isinstance(
        DockerContainerJobBackend(workspace_root="/tmp"), ContainerJobBackend
    )


@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform == "win32", reason="test Docker CLI uses a POSIX executable"
)
async def test_pull_progress_is_durable_and_projected_before_command_finishes(
    tmp_path,
) -> None:
    docker = tmp_path / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        "import time\n"
        "print('Layer downloading password=private-example', flush=True)\n"
        "time.sleep(0.5)\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    published = asyncio.Event()
    outputs: list[bytes] = []
    projected: list[str | None] = []

    async def publish(_request, _name, data):
        outputs.append(data)
        (tmp_path / "pull.txt").write_bytes(data)
        published.set()
        return "artifact://image-pull"

    async def project(request):
        projected.append(request.logs_ref)

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        docker_binary=str(docker),
        evidence_publisher=publish,
        projection_writer=project,
    )
    task = asyncio.create_task(backend._pull_image(_request(tmp_path), "python:3.13"))
    try:
        await asyncio.wait_for(published.wait(), timeout=3)
        assert (
            not task.done()
        ), "cold acquisition must publish progress while still pulling"
        assert projected == ["artifact://image-pull"]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert b"downloading" in (tmp_path / "pull.txt").read_bytes()
    assert all(b"private-example" not in data and len(data) <= 8192 for data in outputs)


@pytest.mark.asyncio
async def test_readiness_fails_when_disabled_or_unreachable(tmp_path) -> None:
    disabled = resolve_container_backend_settings(
        {"MOONMIND_CONTAINER_BACKEND_ENABLED": "false"}
    )
    backend = DockerContainerJobBackend(workspace_root=tmp_path, settings=disabled)
    with pytest.raises(ContainerBackendReadinessError):
        await backend.check_readiness()

    async def failing_runner(args):
        return 1, b"", b"cannot connect to the Docker daemon"

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=failing_runner
    )
    with pytest.raises(ContainerBackendReadinessError):
        await backend.check_readiness()


@pytest.mark.asyncio
async def test_pull_denial_preserves_diagnostics_without_assuming_image_exists(
    tmp_path,
):
    raw = b"Error response from daemon: denied: requested access to the resource is denied"
    reports = []

    async def runner(_args):
        return 1, b"", raw

    async def publish(_request, _name, data):
        reports.append(data)
        return "artifact://pull-diagnostics"

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=runner,
        evidence_publisher=publish,
    )
    with pytest.raises(ImageAcquisitionError) as caught:
        await backend._pull_image(_request(tmp_path), "ghcr.io/org/unpublished:1")
    assert caught.value.failure_class == ContainerJobFailureClass.IMAGE_PULL_AUTH_FAILED
    assert caught.value.diagnostics_ref == "artifact://pull-diagnostics"
    assert raw in reports[0]
    assert "publication" in str(caught.value)
    assert "permissions" in str(caught.value)


@pytest.mark.asyncio
async def test_authenticated_denial_does_not_claim_anonymous_pull_or_missing_credentials(tmp_path):
    async def runner(_args):
        return 1, b"", b"denied: requested access to the resource is denied"
    backend = DockerContainerJobBackend(workspace_root=tmp_path, command_runner=runner)
    with pytest.raises(ImageAcquisitionError) as caught:
        await backend._pull_image(
            _request(tmp_path),
            "ghcr.io/org/unpublished:1",
            image_source_ref="render",
            direct_reference=True,
            auth_dir=tmp_path / "auth",
        )
    message = str(caught.value)
    assert caught.value.failure_class == ContainerJobFailureClass.IMAGE_PULL_AUTH_FAILED
    assert "anonymous" not in message
    assert "no deployment GitHub credential" not in message
    assert "publication" in message


@pytest.mark.asyncio
async def test_readiness_passes_when_endpoint_reachable(tmp_path) -> None:
    commands: list[tuple[str, ...]] = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=_recording_runner(commands)
    )
    await backend.check_readiness()
    assert ("version", "--format", "{{.Server.Version}}") in commands


@pytest.mark.asyncio
async def test_readiness_requires_volume_subpath_capable_daemon(tmp_path) -> None:
    async def old_daemon(args):
        assert args[0] == "version"
        return 0, b"25.0.5", b""

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        workspace_volume_name="agent_workspaces",
        command_runner=old_daemon,
    )

    with pytest.raises(ContainerBackendReadinessError, match="26 or newer"):
        await backend.check_readiness()


@pytest.mark.asyncio
async def test_readiness_accepts_volume_subpath_capable_daemon(tmp_path) -> None:
    commands: list[tuple[str, ...]] = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        workspace_volume_name="agent_workspaces",
        command_runner=_recording_runner(commands),
    )

    await backend.check_readiness()


@pytest.mark.asyncio
async def test_create_applies_hardening_shm_pids_and_labels(tmp_path) -> None:
    (tmp_path / "art_workspace").mkdir()
    commands: list[tuple[str, ...]] = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=_recording_runner(commands)
    )
    await backend.create_container(_request(tmp_path))
    create = next(c for c in commands if c[0] == "create")
    # Shared hardening flags from structured_container_security_args().
    assert "--privileged=false" in create
    assert "--cap-drop" in create and "ALL" in create
    assert "no-new-privileges" in create
    assert "--shm-size" in create
    assert "--pids-limit" in create
    # Immutable ownership/correlation/expiry labels.
    joined = " ".join(create)
    assert f"{LABEL_OWNERSHIP}={JOB_ID}:v1" in joined
    assert f"{LABEL_CORRELATION}=mm:3254" in joined
    assert f"{LABEL_EXPIRES_AT}=" in joined
    assert f"{LABEL_OBJECT_KIND}=container" in joined
    assert f"{LABEL_BACKEND_REF}=system" in joined
    assert f"{LABEL_OWNERSHIP_SCHEMA}={OWNERSHIP_SCHEMA_VERSION}" in joined


@pytest.mark.asyncio
@pytest.mark.parametrize("read_only", [None, False, True])
async def test_historical_activity_preserves_workspace_access_at_launch(
    tmp_path, read_only
):
    """Missing access flags retain the persisted v1 request and writable mount."""
    (tmp_path / "art_workspace").mkdir()
    commands = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=_recording_runner(commands)
    )
    historical_payload = _request(tmp_path).model_dump(
        mode="json", by_alias=True, exclude_none=True
    )
    historical_payload["request"]["spec"].pop("workspaceReadOnly", None)
    if read_only is not None:
        historical_payload["request"]["spec"]["workspaceReadOnly"] = read_only
    request = ContainerJobActivityRequest.model_validate(historical_payload)
    assert (
        request.model_dump(mode="json", by_alias=True, exclude_none=True)
        == historical_payload
    )
    await backend.create_container(request)
    created = next(command for command in commands if command[0] == "create")
    mount = created[created.index("--mount") + 1]
    assert mount.endswith(",readonly") is bool(read_only)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_database", [False, True])
async def test_scanner_writes_only_job_owned_outputs_and_scratch(
    tmp_path, with_database
):
    from moonmind.security.repository_scanners import RepositoryScan, build_scanner_job

    (tmp_path / "art_workspace").mkdir()
    scan = RepositoryScan(
        scanner="trivy",
        outputDirectory="artifacts/trivy",
        trivyScanners=["vuln"] if with_database else ["misconfig"],
        databaseCacheRef="scanner-db" if with_database else None,
        databaseDigest="a" * 64 if with_database else None,
    )
    commands = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=_recording_runner(commands)
    )
    backend._settings = resolve_container_backend_settings(
        {
            CACHE_SOURCES_ENV_KEY: json.dumps(
                [
                    {
                        "cacheRef": "scanner-db",
                        "volumeName": "scanner-db",
                        "target": "/opt/moonmind-scanner-db",
                        "readOnly": True,
                    }
                ]
            )
        }
    )
    await backend.create_container(
        _request(tmp_path, image=None, **build_scanner_job(scan))
    )
    created = next(command for command in commands if command[0] == "create")
    assert "--read-only" in created
    # Docker refuses a tmpfs over the job-owned /tmp mount.
    assert "--tmpfs" not in created
    mounts = [created[i + 1] for i, arg in enumerate(created) if arg == "--mount"]
    writable = sorted(
        m.split("dst=", 1)[1].split(",", 1)[0]
        for m in mounts
        if not m.endswith(",readonly")
    )
    assert writable == ["/outputs", "/tmp"]
    # Opengrep's packaged release executes a child extracted into /tmp.
    assert not any("noexec" in m for m in mounts)
    assert next(m for m in mounts if "dst=/inputs/source" in m).endswith(",readonly")


@pytest.mark.asyncio
async def test_bridge_launch_requires_attestation_and_uses_restricted_network(
    tmp_path,
) -> None:
    (tmp_path / "art_workspace").mkdir()
    commands: list[tuple[str, ...]] = []

    async def runner(args):
        args = tuple(args)
        commands.append(args)
        if args[:2] == ("network", "inspect"):
            return 0, b'{"Internal":true,"EnableIPv6":false}', b""
        if (
            args[0] == "inspect"
            and "NetworkSettings.Networks" in args[2]
            and args[-1] != DEFAULT_EGRESS_PROFILE.gateway_ref
        ):
            payload = {
                "labels": {
                    "moonmind.egress.profile": DEFAULT_EGRESS_PROFILE.ref,
                    "moonmind.egress.profile_digest": DEFAULT_EGRESS_PROFILE.digest,
                    "moonmind.egress.applied_rule_digest": (
                        _expected_applied_rule_digest()
                    ),
                },
                "networks": {
                    EGRESS_NETWORK_REF: {
                        "NetworkID": "restricted-network-id",
                        "EndpointID": "recovered-endpoint-id",
                        "IPAddress": "172.31.0.7",
                    }
                },
                "imageRef": "sha256:" + "a" * 64,
                "image": "sha256:" + "a" * 64,
            }
            return 0, json.dumps(payload).encode(), b""
        if args[0] == "inspect" and "NetworkSettings.Networks" in args[2]:
            payload = {
                "labels": {
                    "moonmind.egress.enforcer": ENFORCER_IMPLEMENTATION,
                },
                "networks": {
                    EGRESS_NETWORK_REF: {},
                    "moonmind_sandbox-egress-network": {},
                    OMNIGENT_EGRESS_NETWORK_REF: {},
                    CONTROL_PLANE_NETWORK_REF: {},
                },
                "image": "sha256:gateway-image",
                "health": "healthy",
            }
            return 0, json.dumps(payload).encode(), b""
        if args[:2] == ("exec", DEFAULT_EGRESS_PROFILE.gateway_ref):
            if args[2] == "tail":
                return 0, b"", b""
            if args[2] == "sha256sum":
                return (
                    0,
                    "".join(
                        f"{EGRESS_FILE_DIGESTS[p.rsplit('/', 1)[-1]].removeprefix('sha256:')}  {p}\n"
                        for p in args[3:]
                    ).encode(),
                    b"",
                )
            return 0, b"", b""
        if args[:3] == ("image", "inspect", "--format"):
            return 0, b'"amd64"', b""
        return await _recording_runner(commands)(args)

    backend = DockerContainerJobBackend(workspace_root=tmp_path, command_runner=runner)
    await backend.create_container(_request(tmp_path, networkMode="bridge"))

    create = next(command for command in commands if command[0] == "create")
    assert create[create.index("--network") + 1] == EGRESS_NETWORK_REF
    assert f"HTTPS_PROXY={PROXY_URL}" in create
    assert "NO_PROXY=" in create
    assert f"moonmind.egress.profile={DEFAULT_EGRESS_PROFILE.ref}" in create


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "finish_timing", ["running", "after_start", "before_retry", "dead_before_retry"]
)
@pytest.mark.parametrize("exit_code", [0, 7])
async def test_bridge_start_publishes_exact_running_attachment_authority(
    tmp_path,
    finish_timing,
    exit_code,
) -> None:
    (tmp_path / "art_workspace").mkdir()
    commands: list[tuple[str, ...]] = []
    published: list[tuple[str, bytes]] = []
    lock = AsyncMock()
    lock.acquire.return_value = object()
    workload_image = "sha256:" + "a" * 64
    finished = finish_timing != "running"
    terminal_status = "dead" if finish_timing == "dead_before_retry" else "exited"
    completed_before_start = finish_timing in {"before_retry", "dead_before_retry"}
    container_exists = False

    async def publish(_request, name, data):
        published.append((name, bytes(data)))
        return f"artifact:{name}:{len(published)}"

    async def runner(args):
        nonlocal container_exists
        args = tuple(args)
        commands.append(args)
        if args[0] == "create":
            container_exists = True
            return 0, b"", b""
        if args[:3] == ("inspect", "--format", "{{json .State}}"):
            return (
                0,
                json.dumps(
                    {
                        "Running": False,
                        "ExitCode": exit_code,
                        "StartedAt": "2026-09-28T22:00:00Z",
                        "FinishedAt": "2026-09-28T22:00:01Z",
                    }
                ).encode(),
                b"",
            )
        if args[:3] == ("inspect", "--format", "{{json .Config.Labels}}"):
            if container_exists:
                return (
                    0,
                    json.dumps({LABEL_OWNERSHIP: request.ownership_token}).encode(),
                    b"",
                )
            return 1, b"", b"no such container"
        if args[:2] == ("network", "inspect"):
            return 0, b'{"Internal":true,"EnableIPv6":false}', b""
        if args[0] == "inspect" and args[-1] == DEFAULT_EGRESS_PROFILE.gateway_ref:
            payload = {
                "labels": {
                    "moonmind.egress.enforcer": ENFORCER_IMPLEMENTATION,
                },
                "networks": {
                    EGRESS_NETWORK_REF: {},
                    "moonmind_sandbox-egress-network": {},
                    OMNIGENT_EGRESS_NETWORK_REF: {},
                    CONTROL_PLANE_NETWORK_REF: {},
                },
                "image": "sha256:gateway-image",
                "health": "healthy",
            }
            return 0, json.dumps(payload).encode(), b""
        if args[:3] == (
            "exec",
            DEFAULT_EGRESS_PROFILE.gateway_ref,
            "sha256sum",
        ):
            return (
                0,
                "".join(
                    f"{EGRESS_FILE_DIGESTS[p.rsplit('/', 1)[-1]].removeprefix('sha256:')}  {p}\n"
                    for p in args[3:]
                ).encode(),
                b"",
            )
        if args[:3] == ("exec", DEFAULT_EGRESS_PROFILE.gateway_ref, "cat"):
            return 0, b"", b""
        if args[0] == "inspect" and "NetworkSettings.Networks" in args[2]:
            preliminary = json.loads(published[0][1])
            payload = {
                "labels": {
                    "moonmind.egress.profile": DEFAULT_EGRESS_PROFILE.ref,
                    "moonmind.egress.profile_digest": DEFAULT_EGRESS_PROFILE.digest,
                    "moonmind.egress.applied_rule_digest": preliminary["attestation"][
                        "appliedRuleDigest"
                    ],
                },
                "networks": {
                    EGRESS_NETWORK_REF: {
                        "NetworkID": "restricted-network-id",
                        "EndpointID": "" if finished else "container-job-endpoint-id",
                        "IPAddress": "" if finished else "172.31.0.7",
                    }
                },
                "state": {
                    "Status": terminal_status if finished else "running",
                    "Running": not finished,
                    "StartedAt": "2026-09-28T22:00:00Z",
                    "FinishedAt": "2026-09-28T22:00:01Z",
                },
                "networkMode": EGRESS_NETWORK_REF,
                "imageRef": workload_image,
                "image": workload_image,
            }
            return 0, json.dumps(payload).encode(), b""
        if args[:3] == ("image", "inspect", "--format"):
            return 0, b'"amd64"', b""
        if args[:2] == ("info", "--format"):
            # MoonLadderStudios/MoonMind#3881: the shared machine budget is
            # probed from memory *and* CPU, not memory alone.
            return 0, f"{8 * 1024**3}\t8".encode(), b""
        if args[:2] == ("ps", "--all"):
            if completed_before_start:
                return 0, f"{backend._name(request)}\t{terminal_status}\n".encode(), b""
            return 0, b"", b""
        return 0, b"", b""

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=runner,
        evidence_publisher=publish,
        capacity_lock=lock,
    )
    request = _request(tmp_path, networkMode="bridge")

    created = await backend.create_container(request)
    request.container_ref = created.container_ref
    request.egress_attestation_ref = created.diagnostics_ref
    started = await backend.start_container(request)

    assert created.diagnostics_ref == f"artifact:{JOB_ID}-egress-attestation.json:1"
    assert started.diagnostics_ref == f"artifact:{JOB_ID}-egress-attestation.json:2"
    evidence = parse_and_verify_conformance_evidence(
        published[-1][1], location="container-job-running-authority-test"
    )
    assert evidence["conformanceRow"] == "generic_container_job"
    assert evidence["evidenceStage"] == ("finished" if finished else "running")
    assert evidence["attachmentIdentity"] == created.container_ref
    assert evidence["networkIdentity"] == "restricted-network-id"
    assert evidence["endpointIdentity"] == (
        None if finished else "container-job-endpoint-id"
    )
    assert evidence["workloadImageDigest"] == "sha256:" + "a" * 64
    assert evidence["workloadImageRef"] == "sha256:" + "a" * 64
    assert evidence["architecture"] == "amd64"
    assert evidence["cleanupResult"] == "pending"
    assert evidence["reconciliationResult"] == (
        "recovered" if completed_before_start else "not_required"
    )
    assert evidence["deniedConnectionCount"] == (None if finished else 0)
    assert started.running is (not finished)
    assert not any(cmd[0] == "rm" for cmd in commands)
    assert sum(cmd[0] == "start" for cmd in commands) == (
        0 if completed_before_start else 1
    )
    assert lock.release.await_count == 1
    if finished:
        observed = await backend.observe_container(request)
        assert observed.exit_code == exit_code
        assert observed.terminal_state == ("succeeded" if exit_code == 0 else "failed")
        assert observed.duration_ms == 1000

    workload_image = "sha256:" + "c" * 64
    with pytest.raises(
        RuntimeError, match="running launch evidence could not be persisted"
    ) as raised:
        await backend.start_container(request)
    assert ("stop", "--time", "10", created.container_ref) in commands
    assert not any(cmd[0] == "rm" for cmd in commands)
    # Stop unauthorized execution, retain its logs until the workflow publishes
    # evidence, and preserve the original non-retryable launch failure.
    assert isinstance(raised.value, ContainerJobBackendError)
    assert raised.value.failure_class is ContainerJobFailureClass.LAUNCH


@pytest.mark.asyncio
async def test_bridge_launch_fails_before_create_when_network_is_not_internal(
    tmp_path,
) -> None:
    (tmp_path / "art_workspace").mkdir()
    commands: list[tuple[str, ...]] = []

    async def runner(args):
        commands.append(tuple(args))
        if args[:2] == ("network", "inspect"):
            return 0, b'{"Internal":false,"EnableIPv6":false}', b""
        return 0, b"", b""

    backend = DockerContainerJobBackend(workspace_root=tmp_path, command_runner=runner)
    with pytest.raises(RuntimeError, match="not internal"):
        await backend.create_container(_request(tmp_path, networkMode="bridge"))
    assert not any(command[0] == "create" for command in commands)


def _sole_network_inspect(address: str = "172.31.0.7") -> bytes:
    return json.dumps({EGRESS_NETWORK_REF: {"IPAddress": address}}).encode()


@pytest.mark.asyncio
async def test_runtime_egress_evidence_collects_scoped_denials(tmp_path) -> None:
    async def runner(args):
        if args[:3] == ("inspect", "--format", "{{json .NetworkSettings.Networks}}"):
            return 0, _sole_network_inspect(), b""
        if args[:3] == ("exec", DEFAULT_EGRESS_PROFILE.gateway_ref, "cat"):
            return (
                0,
                (
                    b"1 2 172.31.0.7 TCP_DENIED/403 0 CONNECT "
                    b"169.254.169.254:443/ - HIER_NONE/- text/html\n"
                ),
                b"",
            )
        raise AssertionError(args)

    backend = DockerContainerJobBackend(workspace_root=tmp_path, command_runner=runner)
    request = _request(tmp_path, networkMode="bridge")
    request.container_ref = "owned-workload"

    evidence = await backend._runtime_egress_evidence(request)

    assert evidence is not None
    assert evidence["attachmentIdentity"] == "owned-workload"
    assert evidence["attachmentAddressDigest"].startswith("sha256:")
    assert evidence["deniedConnectionCount"] == 1
    assert evidence["denialDiagnostics"] == [
        "denied 169.254.169.254:443 TCP_DENIED/403"
    ]


@pytest.mark.asyncio
async def test_runtime_egress_evidence_rejects_secondary_network(tmp_path) -> None:
    async def runner(args):
        if args[:3] == ("inspect", "--format", "{{json .NetworkSettings.Networks}}"):
            payload = {
                EGRESS_NETWORK_REF: {"IPAddress": "172.31.0.7"},
                "attacker-bridge": {"IPAddress": "10.9.9.9"},
            }
            return 0, json.dumps(payload).encode(), b""
        raise AssertionError(args)

    backend = DockerContainerJobBackend(workspace_root=tmp_path, command_runner=runner)
    request = _request(tmp_path, networkMode="bridge")
    request.container_ref = "owned-workload"

    with pytest.raises(RuntimeError, match="sole approved network"):
        await backend._runtime_egress_evidence(request)


@pytest.mark.asyncio
async def test_runtime_egress_evidence_scopes_and_counts_beyond_cap(tmp_path) -> None:
    from datetime import UTC, datetime

    # Two denials predate the container start (a prior IP holder) and must be
    # excluded; the in-lifetime denials exceed the 20-entry diagnostic cap so the
    # count must continue past it while the sample stays bounded.
    start = datetime(2026, 8, 4, 0, 0, 30, tzinfo=UTC)
    finish = datetime(2026, 8, 4, 0, 5, 0, tzinfo=UTC)
    prior = start.timestamp() - 120
    in_window = start.timestamp() + 5
    prior_lines = [
        f"{prior} 2 172.31.0.7 TCP_DENIED/403 0 CONNECT prior.invalid:443/ "
        "- HIER_NONE/- text/html"
        for _ in range(2)
    ]
    window_lines = [
        f"{in_window} 2 172.31.0.7 TCP_DENIED/403 0 CONNECT "
        f"blocked{index}.invalid:443/ - HIER_NONE/- text/html"
        for index in range(25)
    ]
    later_unrelated_lines = [
        f"{in_window + 30} 2 172.31.0.99 TCP_DENIED/403 0 CONNECT "
        f"noise{index}.invalid:443/ - HIER_NONE/- text/html"
        for index in range(600)
    ]
    access_log = (
        "\n".join(prior_lines + window_lines + later_unrelated_lines) + "\n"
    ).encode()

    async def runner(args):
        if args[:3] == ("inspect", "--format", "{{json .NetworkSettings.Networks}}"):
            return 0, _sole_network_inspect(), b""
        if args[:3] == ("exec", DEFAULT_EGRESS_PROFILE.gateway_ref, "cat"):
            return 0, access_log, b""
        raise AssertionError(args)

    backend = DockerContainerJobBackend(workspace_root=tmp_path, command_runner=runner)
    request = _request(tmp_path, networkMode="bridge")
    request.container_ref = "owned-workload"
    request.started_at = start
    request.finished_at = finish

    evidence = await backend._runtime_egress_evidence(request)

    assert evidence is not None
    # Prior-holder denials excluded; all 25 in-lifetime denials counted; sample
    # capped at 20.
    assert evidence["deniedConnectionCount"] == 25
    assert len(evidence["denialDiagnostics"]) == 20
    assert all("prior.invalid" not in item for item in evidence["denialDiagnostics"])


@pytest.mark.asyncio
async def test_cleanup_publishes_observed_terminal_egress_evidence(tmp_path) -> None:
    published: list[tuple[str, dict]] = []

    async def runner(args):
        if args[:2] == ("ps", "-aq"):
            return 0, b"", b""
        raise AssertionError(args)

    async def publish(_request, name, data):
        published.append((name, json.loads(data)))
        return f"artifact:{name}"

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=runner, evidence_publisher=publish
    )
    request = _request(tmp_path, networkMode="bridge")
    request.container_ref = "owned-workload"
    request.publication = AuxiliaryOutcome(
        state="succeeded", diagnosticsRef="artifact:runtime-diagnostics"
    )
    request.egress_attestation_ref = "artifact:launch-attestation"

    result = await backend.cleanup(request)

    assert result.diagnostics_ref == f"artifact:{JOB_ID}-egress-lifecycle.json"
    assert result.cleanup_succeeded is True
    assert len(published) == 1
    name, evidence = published[0]
    assert name == f"{JOB_ID}-egress-lifecycle.json"
    # The lifecycle artifact is digest-bound so a resolver can re-verify it after
    # the workload is gone (MoonLadderStudios/MoonMind#3625). Verify and strip the
    # digest, then assert the exact terminal body it commits to.
    verify_evidence_digest(evidence)
    assert {
        key: value for key, value in evidence.items() if key != "evidenceDigest"
    } == {
        "cleanupResult": "succeeded",
        "launchAttestationRef": "artifact:launch-attestation",
        "profileDigest": DEFAULT_EGRESS_PROFILE.digest,
        "profileRef": DEFAULT_EGRESS_PROFILE.ref,
        "reconciliationResult": "succeeded",
        "runtimeDiagnosticsRef": "artifact:runtime-diagnostics",
        "schemaVersion": 1,
        "workloadAttachmentIdentity": "owned-workload",
    }


@pytest.mark.asyncio
async def test_cleanup_durably_publishes_failed_reconciliation(tmp_path) -> None:
    published: list[tuple[str, dict]] = []

    async def runner(args):
        if args[:2] == ("ps", "-aq"):
            return 0, b"still-attached\n", b""
        raise AssertionError(args)

    async def publish(_request, name, data):
        published.append((name, json.loads(data)))
        return f"artifact:{name}"

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=runner, evidence_publisher=publish
    )
    request = _request(tmp_path, networkMode="bridge")
    request.container_ref = "owned-workload"
    request.publication = AuxiliaryOutcome(
        state="succeeded", diagnosticsRef="artifact:runtime-diagnostics"
    )

    result = await backend.cleanup(request)

    assert result.cleanup_succeeded is False
    assert result.diagnostics_ref == f"artifact:{JOB_ID}-egress-lifecycle.json"
    assert published[0][1]["cleanupResult"] == "failed"
    assert published[0][1]["reconciliationResult"] == "failed"
    assert published[0][1]["failureCode"] == "attachment_still_present"


@pytest.mark.asyncio
async def test_cleanup_publishes_partial_setup_outcome_without_container_ref(
    tmp_path,
) -> None:
    published: list[dict] = []

    async def runner(args):
        assert args[:2] == ("ps", "-aq")
        return 0, b"", b""

    async def publish(_request, _name, data):
        published.append(json.loads(data))
        return "artifact:partial-setup-lifecycle"

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=runner, evidence_publisher=publish
    )
    request = _request(tmp_path, networkMode="bridge")

    result = await backend.cleanup(request)

    assert result.cleanup_succeeded is True
    assert result.diagnostics_ref == "artifact:partial-setup-lifecycle"
    assert published[0]["workloadAttachmentIdentity"].startswith(
        "moonmind-container-job-"
    )


@pytest.mark.asyncio
async def test_create_mounts_authorized_workspace_volume_subpath(tmp_path) -> None:
    workspace = tmp_path / "temporal_sandbox" / "run-1" / "repo"
    workspace.mkdir(parents=True)
    commands: list[tuple[str, ...]] = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        workspace_volume_name="agent_workspaces",
        command_runner=_recording_runner(commands),
    )
    request = _request(
        tmp_path,
        workspaceRef={"kind": "sandbox", "workspaceId": "run-1"},
    )
    resolved = await backend.resolve_workspace(request)
    request.resolved_workspace_ref = resolved.resolved_workspace_ref
    request.resolved_workspace_volume_name = resolved.resolved_workspace_volume_name
    request.resolved_workspace_volume_subpath = (
        resolved.resolved_workspace_volume_subpath
    )

    await backend.create_container(request)

    create = next(command for command in commands if command[0] == "create")
    mount = create[create.index("--mount") + 1]
    assert mount == (
        "type=volume,src=agent_workspaces,dst=/workspace,"
        "volume-subpath=temporal_sandbox/run-1/repo"
    )
    assert str(workspace) not in mount


@pytest.mark.asyncio
async def test_create_reconstructs_volume_mount_for_pre_volume_activity_shape(
    tmp_path,
) -> None:
    workspace = tmp_path / "temporal_sandbox" / "run-1" / "repo"
    workspace.mkdir(parents=True)
    commands: list[tuple[str, ...]] = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        workspace_volume_name="agent_workspaces",
        command_runner=_recording_runner(commands),
    )
    request = _request(
        tmp_path,
        workspaceRef={"kind": "sandbox", "workspaceId": "run-1"},
    )
    request.resolved_workspace_ref = str(workspace)

    await backend.create_container(request)

    create = next(command for command in commands if command[0] == "create")
    mount = create[create.index("--mount") + 1]
    assert mount == (
        "type=volume,src=agent_workspaces,dst=/workspace,"
        "volume-subpath=temporal_sandbox/run-1/repo"
    )
    assert str(workspace) not in mount


def test_workspace_volume_name_is_validated(tmp_path) -> None:
    with pytest.raises(ValueError, match="workspace_volume_name"):
        DockerContainerJobBackend(
            workspace_root=tmp_path,
            workspace_volume_name="bad,volume",
        )


@pytest.mark.asyncio
async def test_create_rejects_untrusted_workspace_volume_metadata(tmp_path) -> None:
    workspace = tmp_path / "temporal_sandbox" / "run-1" / "repo"
    workspace.mkdir(parents=True)
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        workspace_volume_name="agent_workspaces",
        command_runner=_recording_runner([]),
    )
    request = _request(tmp_path)
    request.resolved_workspace_ref = str(workspace)
    request.resolved_workspace_volume_name = "other_volume"
    request.resolved_workspace_volume_subpath = "temporal_sandbox/run-1/repo"

    with pytest.raises(RuntimeError, match="not deployment-authorized"):
        await backend.create_container(request)


@pytest.mark.asyncio
async def test_remove_is_idempotent_when_owned_container_is_absent(tmp_path) -> None:
    commands: list[tuple[str, ...]] = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=_recording_runner(commands, missing=True),
    )

    await backend.remove_container(_request(tmp_path))

    assert not any(command[0] == "rm" for command in commands)


@pytest.mark.asyncio
async def test_remove_refuses_replacement_with_mismatched_ownership(tmp_path) -> None:
    commands: list[tuple[str, ...]] = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=_recording_runner(
            commands, ownership=b"container-job:ffffffffffffffffffffffffffffffff:v1"
        ),
    )

    with pytest.raises(RuntimeError, match="ownership mismatch"):
        await backend.remove_container(_request(tmp_path))

    assert not any(command[0] == "rm" for command in commands)


@pytest.mark.parametrize("operation", ["stop_container", "remove_container"])
@pytest.mark.asyncio
async def test_an_unreachable_daemon_is_not_a_vanished_container(
    tmp_path, operation: str
) -> None:
    """Only a confirmed not-found answer is absence.

    ``stop`` reports the container is no longer running and ``remove`` releases
    its machine accounting, both on the strength of this one read. A daemon
    connection failure or timeout proves neither, so it fails closed instead of
    reading as a container that is already gone.
    """

    commands: list[tuple[str, ...]] = []

    async def runner(args):
        args = tuple(args)
        commands.append(args)
        if args[:3] == ("inspect", "--format", "{{json .Config.Labels}}"):
            return (
                1,
                b"",
                b"Cannot connect to the Docker daemon at "
                b"unix:///var/run/docker.sock. Is the docker daemon running?",
            )
        return 0, b"", b""

    backend = DockerContainerJobBackend(workspace_root=tmp_path, command_runner=runner)

    with pytest.raises(ContainerJobBackendError) as raised:
        await getattr(backend, operation)(_request(tmp_path))

    assert raised.value.failure_class is ContainerJobFailureClass.INFRASTRUCTURE
    assert not any(command[0] in {"stop", "rm"} for command in commands)


@pytest.mark.asyncio
async def test_stop_refuses_replacement_with_mismatched_ownership(tmp_path) -> None:
    commands: list[tuple[str, ...]] = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=_recording_runner(
            commands, ownership=b"container-job:ffffffffffffffffffffffffffffffff:v1"
        ),
    )

    with pytest.raises(RuntimeError, match="ownership mismatch"):
        await backend.stop_container(_request(tmp_path))

    assert not any(command[0] == "stop" for command in commands)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop_outcome",
    [
        "success",
        "nonzero",
        "exception",
        "already_stopped",
        "kill_failure",
        "replacement",
        "kill_response_lost",
        "inspect_unavailable",
    ],
)
async def test_unattested_launch_confirms_owned_shutdown(tmp_path, stop_outcome):
    from temporalio.exceptions import ApplicationError

    from moonmind.workflows.temporal.activity_runtime import (
        TemporalAgentRuntimeActivities,
    )

    commands = []
    running = True
    stop_attempted = False
    request = _request(tmp_path, networkMode="bridge")
    lock = AsyncMock()
    lock.acquire.return_value = object()

    async def runner(args):
        nonlocal running, stop_attempted
        args = tuple(args)
        commands.append(args)
        if args[:2] == ("ps", "--all"):
            return 0, b"", b""
        if args[:2] == ("info", "--format"):
            return 0, f"{8 * 1024**3}\t8".encode(), b""
        if args[:2] == ("network", "inspect"):
            # Exercise an actual launch-authority rejection, not a mocked result.
            return 0, b'{"Internal":false,"EnableIPv6":false}', b""
        if args[:3] == ("inspect", "--format", "{{json .Config.Labels}}"):
            owner = (
                "replacement"
                if stop_attempted and stop_outcome == "replacement"
                else request.ownership_token
            )
            return 0, json.dumps({LABEL_OWNERSHIP: owner}).encode(), b""
        if args[:3] == ("inspect", "--format", "{{.State.Running}}"):
            if stop_outcome == "inspect_unavailable":
                return 1, b"", b"state unavailable"
            return 0, b"true" if running else b"false", b""
        if args[0] == "stop":
            stop_attempted = True
            if stop_outcome in {"success", "already_stopped"}:
                running = False
            if stop_outcome == "success":
                return 0, b"", b""
            if stop_outcome == "exception":
                raise TimeoutError("stop response lost")
            return 1, b"", b"stop failed"
        if args[0] == "kill":
            if stop_outcome == "kill_failure":
                return 1, b"", b"kill failed"
            running = False
            if stop_outcome == "kill_response_lost":
                raise TimeoutError("kill response lost")
            return 0, b"", b""
        return 0, b"", b""

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=runner, capacity_lock=lock
    )
    request.container_ref = backend._name(request)
    activities = TemporalAgentRuntimeActivities(container_job_backend=backend)
    with pytest.raises(ApplicationError) as raised:
        await activities._container_job_call(
            "start_container", request.model_dump(mode="json", by_alias=True)
        )
    unconfirmed = stop_outcome in {"kill_failure", "replacement"}
    assert raised.value.non_retryable is (not unconfirmed)
    assert raised.value.type == ("infrastructure" if unconfirmed else "launch")
    assert running is unconfirmed
    assert any(command[0] == "kill" for command in commands) == (
        stop_outcome
        in {
            "nonzero",
            "exception",
            "kill_failure",
            "kill_response_lost",
            "inspect_unavailable",
        }
    )
    assert not any(command[0] == "rm" for command in commands)
    cause = raised.value
    errors = []
    while cause is not None:
        errors.append(str(cause))
        cause = cause.__cause__ or cause.__context__
    assert any("network is not internal" in error for error in errors)


@pytest.mark.asyncio
async def test_create_realizes_a_caller_supplied_device_request(tmp_path) -> None:
    """The canonical container-job path realizes ``resources.gpu`` itself."""

    (tmp_path / "art_workspace").mkdir()
    commands: list[tuple[str, ...]] = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=_recording_runner(commands)
    )

    await backend.create_container(
        _request(
            tmp_path,
            resources={
                "cpuMillis": 1000,
                "memoryMiB": 512,
                "gpu": {"vendor": "nvidia", "count": 2},
            },
        )
    )

    create = next(c for c in commands if c[0] == "create")
    assert create[create.index("--gpus") + 1] == "2"


@pytest.mark.asyncio
async def test_create_omits_a_device_request_for_a_cpu_only_job(tmp_path) -> None:
    (tmp_path / "art_workspace").mkdir()
    commands: list[tuple[str, ...]] = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=_recording_runner(commands)
    )

    await backend.create_container(_request(tmp_path))

    create = next(c for c in commands if c[0] == "create")
    assert "--gpus" not in create


@pytest.mark.asyncio
async def test_create_rejects_a_device_count_above_the_deployment_ceiling(
    tmp_path,
) -> None:
    (tmp_path / "art_workspace").mkdir()
    bounded = resolve_container_backend_settings(
        {"MOONMIND_CONTAINER_BACKEND_MAX_GPU_COUNT": "1"}
    )
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        settings=bounded,
        command_runner=_recording_runner([]),
    )

    for requested in (2, "all"):
        with pytest.raises(RuntimeError, match="ceiling"):
            await backend.create_container(
                _request(
                    tmp_path,
                    resources={
                        "cpuMillis": 1000,
                        "memoryMiB": 512,
                        "gpu": {"vendor": "nvidia", "count": requested},
                    },
                )
            )


@pytest.mark.asyncio
async def test_create_refuses_every_device_request_when_the_ceiling_is_zero(
    tmp_path,
) -> None:
    (tmp_path / "art_workspace").mkdir()
    refused = resolve_container_backend_settings(
        {"MOONMIND_CONTAINER_BACKEND_MAX_GPU_COUNT": "0"}
    )
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        settings=refused,
        command_runner=_recording_runner([]),
    )

    with pytest.raises(RuntimeError, match="ceiling"):
        await backend.create_container(
            _request(
                tmp_path,
                resources={
                    "cpuMillis": 1000,
                    "memoryMiB": 512,
                    "gpu": {"vendor": "nvidia", "count": 1},
                },
            )
        )


@pytest.mark.asyncio
async def test_create_admits_a_device_request_when_no_ceiling_is_configured(
    tmp_path,
) -> None:
    """The omitted ceiling and its documented default exercise the same path."""

    (tmp_path / "art_workspace").mkdir()
    commands: list[tuple[str, ...]] = []
    default = resolve_container_backend_settings({})
    assert default.max_gpu_count is None
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        settings=default,
        command_runner=_recording_runner(commands),
    )

    await backend.create_container(
        _request(
            tmp_path,
            resources={
                "cpuMillis": 1000,
                "memoryMiB": 512,
                "gpu": {"vendor": "nvidia", "count": "all"},
            },
        )
    )

    create = next(c for c in commands if c[0] == "create")
    assert create[create.index("--gpus") + 1] == "all"


@pytest.mark.asyncio
async def test_create_rejects_resources_above_deployment_ceiling(tmp_path) -> None:
    (tmp_path / "art_workspace").mkdir()
    tiny = resolve_container_backend_settings(
        {"MOONMIND_CONTAINER_BACKEND_MAX_CPU_MILLIS": "500"}
    )
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        settings=tiny,
        command_runner=_recording_runner([]),
    )
    with pytest.raises(RuntimeError, match="ceiling"):
        await backend.create_container(_request(tmp_path))


@pytest.mark.asyncio
async def test_create_preserves_the_callers_shared_memory_request(tmp_path) -> None:
    """The caller owns shmSize once the deployment ceiling has admitted it."""

    (tmp_path / "art_workspace").mkdir()
    commands: list[tuple[str, ...]] = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=_recording_runner(commands),
    )

    await backend.create_container(
        _request(
            tmp_path,
            resources={"cpuMillis": 1000, "memoryMiB": 512, "shmSize": "8g"},
        )
    )

    create = next(c for c in commands if c[0] == "create")
    assert create[create.index("--shm-size") + 1] == "8g"


@pytest.mark.asyncio
async def test_create_applies_the_deployment_shared_memory_default(tmp_path) -> None:
    (tmp_path / "art_workspace").mkdir()
    commands: list[tuple[str, ...]] = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=_recording_runner(commands),
    )

    await backend.create_container(_request(tmp_path))

    create = next(c for c in commands if c[0] == "create")
    assert create[create.index("--shm-size") + 1] == "64m"


@pytest.mark.asyncio
async def test_create_rejects_shared_memory_above_deployment_ceiling(
    tmp_path,
) -> None:
    """Refused, never clamped: the realized value must match the request."""

    (tmp_path / "art_workspace").mkdir()
    bounded = resolve_container_backend_settings(
        {"MOONMIND_CONTAINER_BACKEND_MAX_SHM_SIZE_MIB": "1024"}
    )
    commands: list[tuple[str, ...]] = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        settings=bounded,
        command_runner=_recording_runner(commands),
    )

    with pytest.raises(RuntimeError, match="shmSize=8g exceeds the deployment ceiling"):
        await backend.create_container(
            _request(
                tmp_path,
                resources={"cpuMillis": 1000, "memoryMiB": 512, "shmSize": "8g"},
            )
        )
    assert not [c for c in commands if c[0] == "create"]


@pytest.mark.asyncio
async def test_capacity_lock_is_mutually_exclusive_across_workers(
    tmp_path,
) -> None:
    first = FilesystemCapacityAdmissionLock(tmp_path / "capacity")
    second = FilesystemCapacityAdmissionLock(tmp_path / "capacity")
    first_lease = await first.acquire("system", wait_seconds=0.5, poll_seconds=0.01)

    second_acquire = asyncio.create_task(
        second.acquire("system", wait_seconds=0.5, poll_seconds=0.01)
    )
    await asyncio.sleep(0.05)
    assert not second_acquire.done()

    await first.release(first_lease)
    second_lease = await asyncio.wait_for(second_acquire, timeout=0.5)
    await second.release(second_lease)


@pytest.mark.asyncio
async def test_start_waits_for_a_free_job_slot_when_full(
    tmp_path,
) -> None:
    """A full job count parks the job in the durable wait, never in a pool."""

    lock = AsyncMock()
    lock.acquire.return_value = object()
    commands: list[tuple[str, ...]] = []

    async def runner(args):
        args = tuple(args)
        commands.append(args)
        if args[0] == "ps":
            # Another job holds the only configured slot.
            return 0, b"moonmind-container-job-other\trunning\n", b""
        return 0, b"", b""

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=runner,
        capacity_lock=lock,
    )
    request = _request(
        tmp_path,
        resources={
            "cpuMillis": 1000,
            "memoryMiB": 4096,
            "pids": 512,
        },
    )
    request.wait_for_capacity = True

    result = await backend.start_container(request)

    assert result.capacity_wait == (
        "Waiting for a container-job slot. The configured limit is 1."
    )
    assert not any(command[0] == "start" for command in commands)
    lock.acquire.assert_awaited_once()
    lock.release.assert_awaited_once_with(lock.acquire.return_value)


@pytest.mark.asyncio
async def test_start_refuses_a_full_slot_without_wait_when_not_waitable(
    tmp_path,
) -> None:
    lock = AsyncMock()
    lock.acquire.return_value = object()

    async def runner(args):
        args = tuple(args)
        if args[0] == "ps":
            return 0, b"moonmind-container-job-other\trunning\n", b""
        return 0, b"", b""

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=runner,
        capacity_lock=lock,
    )
    request = _request(tmp_path)
    request.wait_for_capacity = False

    with pytest.raises(ContainerJobBackendError) as raised:
        await backend.start_container(request)

    assert (
        raised.value.failure_class is ContainerJobFailureClass.RESOURCE_LIMIT_EXCEEDED
    )
    assert "container-job slot" in str(raised.value)


@pytest.mark.asyncio
async def test_start_retry_reuses_its_own_running_slot(
    tmp_path,
) -> None:
    """A retry never acquires a second slot for the same job."""

    from moonmind.workflows.temporal.container_job_backend import (
        DockerContainerJobBackend as _Backend,
    )

    lock = AsyncMock()
    lock.acquire.return_value = object()
    commands: list[tuple[str, ...]] = []

    async def runner(args):
        args = tuple(args)
        commands.append(args)
        if args[0] == "ps":
            # The daemon reports this job's own running container plus another
            # holder that fills the configured count.
            own = _Backend._name(request)
            return (
                0,
                f"{own}\trunning\nmoonmind-container-job-other\trunning\n".encode(),
                b"",
            )
        return 0, b"", b""

    backend = _Backend(
        workspace_root=tmp_path,
        command_runner=runner,
        capacity_lock=lock,
    )
    request = _request(tmp_path)
    request.wait_for_capacity = True

    result = await backend.start_container(request)

    assert result.running is True
    assert any(command[0] == "start" for command in commands)


@pytest.mark.asyncio
async def test_start_serializes_and_admits_when_a_slot_is_free(
    tmp_path,
) -> None:
    lock = AsyncMock()
    lock.acquire.return_value = object()
    commands: list[tuple[str, ...]] = []

    async def runner(args):
        args = tuple(args)
        commands.append(args)
        if args[0] == "ps":
            # A stopped container holds no slot; nothing launching or running.
            return 0, b"moonmind-container-job-old\texited\n", b""
        return 0, b"", b""

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=runner,
        capacity_lock=lock,
    )
    request = _request(
        tmp_path,
        resources={
            "cpuMillis": 1000,
            "memoryMiB": 4096,
            "pids": 512,
        },
    )

    result = await backend.start_container(request)

    assert result.running is True
    assert any(command[0] == "start" for command in commands)
    lock.acquire.assert_awaited_once()
    lock.release.assert_awaited_once_with(lock.acquire.return_value)


@pytest.mark.asyncio
async def test_start_fails_closed_when_the_slot_inventory_is_unreadable(
    tmp_path,
) -> None:
    """An unreadable daemon is never an empty backend."""

    lock = AsyncMock()
    lock.acquire.return_value = object()

    async def runner(args):
        args = tuple(args)
        if args[0] == "ps":
            return 1, b"", b"connection refused"
        return 0, b"", b""

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=runner,
        capacity_lock=lock,
    )

    with pytest.raises(ContainerJobBackendError) as raised:
        await backend.start_container(_request(tmp_path))

    assert raised.value.failure_class is ContainerJobFailureClass.INFRASTRUCTURE


#: Two deployment-declared cache sources. MoonMind ships none of its own, so a
#: cache test must declare what the deployment authorizes.
PRIMARY_CACHE_REF = "build-cache"
PRIMARY_CACHE_VOLUME = "build_cache_volume"
PRIMARY_CACHE_TARGET = "/opt/project/cache"
SECONDARY_CACHE_REF = "toolchain-metadata"
SECONDARY_CACHE_VOLUME = "toolchain_metadata_volume"
SECONDARY_CACHE_TARGET = "/opt/project/metadata"

DECLARED_CACHE_SOURCES_ENV = {
    CACHE_SOURCES_ENV_KEY: json.dumps(
        [
            {
                "cacheRef": PRIMARY_CACHE_REF,
                "volumeName": PRIMARY_CACHE_VOLUME,
                "target": PRIMARY_CACHE_TARGET,
            },
            {
                "cacheRef": SECONDARY_CACHE_REF,
                "volumeName": SECONDARY_CACHE_VOLUME,
                "target": SECONDARY_CACHE_TARGET,
            },
        ]
    )
}


def _cache_backend(tmp_path, commands):
    """A backend whose deployment authorizes the two declared cache sources."""

    return DockerContainerJobBackend(
        workspace_root=tmp_path,
        settings=resolve_container_backend_settings(DECLARED_CACHE_SOURCES_ENV),
        command_runner=_recording_runner(commands),
    )


@pytest.mark.asyncio
async def test_create_mounts_deployment_authorized_cache_refs(tmp_path) -> None:
    (tmp_path / "art_workspace").mkdir()
    commands: list[tuple[str, ...]] = []
    backend = _cache_backend(tmp_path, commands)
    request = _request(
        tmp_path,
        caches=[
            {
                "cacheRef": PRIMARY_CACHE_REF,
                "target": PRIMARY_CACHE_TARGET,
                "readOnly": False,
            },
            {
                "cacheRef": SECONDARY_CACHE_REF,
                "target": SECONDARY_CACHE_TARGET,
                "readOnly": False,
            },
        ],
    )
    result = await backend.create_container(request)

    create = next(command for command in commands if command[0] == "create")
    cache_mounts = [item for item in create if item.startswith("type=volume,src=")]
    assert sorted(cache_mounts) == sorted(
        [
            f"type=volume,src={PRIMARY_CACHE_VOLUME},dst={PRIMARY_CACHE_TARGET}",
            f"type=volume,src={SECONDARY_CACHE_VOLUME},dst={SECONDARY_CACHE_TARGET}",
        ]
    )
    cache_volume_commands = [
        command for command in commands if command[:2] == ("volume", "create")
    ]
    assert len(cache_volume_commands) == 2
    assert all(
        "moonmind.kind=container-job-cache" in command
        for command in cache_volume_commands
    )
    # The owner label marks the retired per-principal volumes that hourly
    # maintenance reclaims; the deployment volume must never carry it.
    assert not any(
        item.startswith("moonmind.cache_owner=")
        for command in cache_volume_commands
        for item in command
    )
    assert result.resolved_cache_refs == (PRIMARY_CACHE_REF, SECONDARY_CACHE_REF)


@pytest.mark.asyncio
async def test_cache_volume_is_reused_across_runs(tmp_path) -> None:
    """Every run mounts the deployment's declared cache volume.

    Job principals are execution-scoped, so keying the volume by principal
    gave each run a fresh multi-gigabyte cache that was never reused and never
    removed until the shared Docker disk filled.
    """
    (tmp_path / "art_workspace").mkdir()
    first_commands: list[tuple[str, ...]] = []
    second_commands: list[tuple[str, ...]] = []
    cache = [
        {
            "cacheRef": PRIMARY_CACHE_REF,
            "target": PRIMARY_CACHE_TARGET,
            "readOnly": False,
        }
    ]
    first_request = _request(tmp_path, caches=cache)
    second_request = first_request.model_copy(
        update={
            "owner": first_request.owner.model_copy(
                update={"principal_id": "different-owner"}
            )
        }
    )

    await _cache_backend(tmp_path, first_commands).create_container(first_request)
    await _cache_backend(tmp_path, second_commands).create_container(second_request)

    expected = f"type=volume,src={PRIMARY_CACHE_VOLUME},dst={PRIMARY_CACHE_TARGET}"
    for commands in (first_commands, second_commands):
        create = next(command for command in commands if command[0] == "create")
        assert expected in create


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cache,match",
    [
        (
            {"cacheRef": "unknown", "target": "/cache", "readOnly": False},
            "not deployment-authorized",
        ),
        (
            {
                "cacheRef": PRIMARY_CACHE_REF,
                "target": "/different",
                "readOnly": False,
            },
            "requires target",
        ),
        (
            {
                "cacheRef": PRIMARY_CACHE_REF,
                "target": PRIMARY_CACHE_TARGET,
                "readOnly": True,
            },
            "requires read-write",
        ),
    ],
)
async def test_create_rejects_cache_authority_mismatch(
    tmp_path, cache: dict[str, object], match: str
) -> None:
    (tmp_path / "art_workspace").mkdir()
    backend = _cache_backend(tmp_path, [])
    with pytest.raises(RuntimeError, match=match):
        await backend.create_container(_request(tmp_path, caches=[cache]))


@pytest.mark.asyncio
async def test_create_rejects_ownership_collision(tmp_path) -> None:
    (tmp_path / "art_workspace").mkdir()
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=_recording_runner([], ownership=b"container-job:deadbeef:v1"),
    )
    with pytest.raises(RuntimeError, match="collision"):
        await backend.create_container(_request(tmp_path))


def _is_state_inspect(args: tuple[str, ...]) -> bool:
    return args[0] == "inspect" and "{{.State.Status}}" in args[2]


def _render_state(template: str, container_id: str, status: str) -> bytes:
    """Answer a state ``inspect`` the way the daemon renders its template."""

    rendered = template.replace("{{.Id}}", container_id)
    return rendered.replace("{{.State.Status}}", status).encode() + b"\n"


def _own_container_runner(commands, *, status: bytes):
    """A daemon that already holds this job's container in ``status``."""

    async def runner(args):
        args = tuple(args)
        commands.append(args)
        if args[:3] == ("inspect", "--format", "{{json .Config.Labels}}"):
            return 0, json.dumps({LABEL_OWNERSHIP: f"{JOB_ID}:v1"}).encode(), b""
        if _is_state_inspect(args):
            return 0, _render_state(args[2], "lost-attempt-id", status.decode()), b""
        if args[0] == "version":
            return 0, b"27.0.0", b""
        return 0, b"", b""

    return runner


@pytest.mark.asyncio
async def test_create_retry_replaces_its_own_never_started_container(
    tmp_path,
) -> None:
    """A worker lost after ``docker create`` must not fail the retried create."""

    (tmp_path / "art_workspace").mkdir()
    commands: list[tuple[str, ...]] = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=_own_container_runner(commands, status=b"created"),
    )

    await backend.create_container(_request(tmp_path))

    # Removal is bound to the inspected container and never forced.
    removal = commands.index(("rm", "lost-attempt-id"))
    creation = next(i for i, c in enumerate(commands) if c[0] == "create")
    assert removal < creation
    assert [c for c in commands if c[0] == "rm"] == [("rm", "lost-attempt-id")]


@pytest.mark.asyncio
@pytest.mark.parametrize("observed_id", ["lost-attempt-id", "successor-id"])
async def test_stale_create_retry_cannot_remove_a_started_successor(
    tmp_path, observed_id
) -> None:
    """Overlapping create attempts never kill the successor's workload.

    A stale attempt observes a never-started container (its predecessor's, or
    one a newer attempt has just created) and stalls. Meanwhile the newer
    attempt's container is started under the reused name. When the stale
    attempt resumes, its cleanup must leave the running successor alone, and
    its own create is refused by name.
    """

    (tmp_path / "art_workspace").mkdir()
    request = _request(tmp_path)
    name = DockerContainerJobBackend._name(request)
    daemon = {"id": observed_id, "status": "created"}
    commands: list[tuple[str, ...]] = []

    async def runner(args):
        args = tuple(args)
        commands.append(args)
        if args[:3] == ("inspect", "--format", "{{json .Config.Labels}}"):
            return 0, json.dumps({LABEL_OWNERSHIP: f"{JOB_ID}:v1"}).encode(), b""
        if _is_state_inspect(args):
            observed = _render_state(args[2], daemon["id"], daemon["status"])
            # The stale attempt stalls here; a newer attempt replaces the
            # container and the workflow starts it before this one resumes.
            daemon.update(id="successor-id", status="running")
            return 0, observed, b""
        if args[0] == "rm":
            if args[-1] not in {name, daemon["id"]}:
                return 1, b"", f"Error: No such container: {args[-1]}".encode()
            if daemon["status"] == "running" and "--force" not in args:
                return 1, b"", b"cannot remove container: container is running"
            daemon.update(id=None, status=None)
            return 0, b"", b""
        if args[0] == "create":
            if daemon["id"] is not None:
                return 125, b"", b"Conflict. The container name is already in use"
            daemon.update(id="stale-attempt-id", status="created")
            return 0, b"", b""
        if args[0] == "version":
            return 0, b"27.0.0", b""
        return 0, b"", b""

    backend = DockerContainerJobBackend(workspace_root=tmp_path, command_runner=runner)

    with pytest.raises(RuntimeError, match="docker create failed"):
        await backend.create_container(request)

    assert daemon == {"id": "successor-id", "status": "running"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [b"running", b"exited", b"paused"])
async def test_create_never_replaces_its_own_started_container(
    tmp_path, status
) -> None:
    (tmp_path / "art_workspace").mkdir()
    commands: list[tuple[str, ...]] = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=_own_container_runner(commands, status=status),
    )

    await backend.create_container(_request(tmp_path))

    assert not [c for c in commands if c[0] == "rm"]


@pytest.mark.asyncio
async def test_reconcile_reattaches_only_matching_ownership(tmp_path) -> None:
    commands: list[tuple[str, ...]] = []

    async def runner(args):
        args = tuple(args)
        commands.append(args)
        if args[:3] == ("inspect", "--format", "{{json .Config.Labels}}"):
            return 0, json.dumps({LABEL_OWNERSHIP: f"{JOB_ID}:v1"}).encode(), b""
        if args[:2] == ("inspect", "--format"):
            return 0, b"true", b""
        return 0, b"", b""

    backend = DockerContainerJobBackend(workspace_root=tmp_path, command_runner=runner)
    result = await backend.reconcile_container(_request(tmp_path))
    assert result.container_ref is not None
    assert result.running is True


@pytest.mark.asyncio
async def test_secret_ref_requires_job_authority(tmp_path) -> None:
    (tmp_path / "art_workspace").mkdir()
    commands: list[tuple[str, ...]] = []
    resolver = AsyncMock(return_value="s3cr3t-value")
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=_recording_runner(commands),
        secret_resolver=resolver,
    )
    request = _request(
        tmp_path,
        environment=[{"name": "API_TOKEN", "secretRef": "db://api-token"}],
    )
    # A reference without an admitted workload credential slot never resolves
    # and never reaches a container.
    with pytest.raises(
        ContainerJobBackendError, match="no admitted credential slot"
    ) as denied:
        await backend.create_container(request)
    assert denied.value.failure_class is ContainerJobFailureClass.AUTHORIZATION
    resolver.assert_not_awaited()
    assert not any(command[0] == "create" for command in commands)


@pytest.mark.asyncio
async def test_secret_ref_without_resolver_fails_fast(tmp_path) -> None:
    (tmp_path / "art_workspace").mkdir()
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=_recording_runner([])
    )
    request = _request(
        tmp_path,
        environment=[{"name": "API_TOKEN", "secretRef": "db://api-token"}],
    )
    with pytest.raises(RuntimeError, match="secret"):
        await backend.create_container(request)


@pytest.mark.parametrize(
    "bad_args",
    [
        ["create", "--privileged"],
        ["create", "--privileged=true"],
        ["create", "--pid", "host"],
        ["create", "--ipc=host"],
        ["create", "--userns=host"],
        ["create", "--device", "/dev/kmsg"],
        ["create", "--add-host", "metadata.internal:169.254.169.254"],
        ["create", "--dns", "8.8.8.8"],
        ["create", "--dns-search=internal"],
        ["create", "--sysctl", "net.ipv4.ip_forward=1"],
        ["create", "--cap-add", "NET_ADMIN"],
        ["create", "--mount", "type=bind,src=/var/run/docker.sock,dst=/x"],
        ["create", "--mount", "type=bind,src=/var/lib/docker,dst=/x"],
    ],
)
def test_final_launch_boundary_rejects_forbidden_args(bad_args) -> None:
    with pytest.raises(RuntimeError):
        DockerContainerJobBackend._reject_forbidden_launch_args(bad_args)


def test_final_launch_boundary_allows_hardened_baseline() -> None:
    # The safe hardened baseline must not trip the forbidden-flag check.
    DockerContainerJobBackend._reject_forbidden_launch_args(
        [
            "create",
            "--privileged=false",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--network",
            "none",
            "--mount",
            "type=bind,src=/work/agent_jobs/ws,dst=/workspace",
        ],
        expected_network="none",
    )


@pytest.mark.parametrize(
    "network_args",
    [
        [],
        ["--network", "host"],
        ["--network=bridge"],
        ["--network", "none", "--network", "attacker-network"],
    ],
)
def test_final_launch_boundary_rejects_missing_or_caller_selected_networks(
    network_args,
) -> None:
    with pytest.raises(RuntimeError, match="unapproved network"):
        DockerContainerJobBackend._reject_forbidden_launch_args(
            ["create", *network_args], expected_network="none"
        )


@pytest.mark.asyncio
async def test_application_args_named_like_docker_flags_are_allowed(tmp_path) -> None:
    (tmp_path / "art_workspace").mkdir()
    commands: list[tuple[str, ...]] = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=_recording_runner(commands)
    )
    await backend.create_container(
        _request(tmp_path, command=["pytest", "--device", "cpu", "--pid", "42"])
    )
    assert any(command[0] == "create" for command in commands)


@pytest.mark.asyncio
async def test_publish_evidence_bounds_captured_output(tmp_path) -> None:
    small = resolve_container_backend_settings(
        {"MOONMIND_CONTAINER_BACKEND_MAX_OUTPUT_BYTES": "1024"}
    )
    captured: dict[str, bytes] = {}

    async def runner(args):
        if args[0] == "logs":
            return 0, b"x" * 5000, b""
        return 0, b"", b""

    async def publish(request, name, payload):
        captured[name] = payload
        return "art:logs"

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        settings=small,
        command_runner=runner,
        evidence_publisher=publish,
    )
    request = _request(tmp_path)
    # Log capture requires an actual container reference; a deterministic name
    # alone is not authority that a container was ever created.
    request.container_ref = "moonmind-container-job-bounded"
    result = await backend.publish_evidence(request)
    assert result.logs_ref == "art:logs"
    payload = captured[f"{JOB_ID}-logs.txt"]
    assert payload.startswith(b"[truncated]\n")
    assert len(payload) <= 1024 + len(b"[truncated]\n")
    # Deterministic per-stream artifacts are published alongside the combined log.
    assert f"{JOB_ID}-stdout.txt" in captured
    assert f"{JOB_ID}-stderr.txt" in captured


@pytest.mark.asyncio
async def test_create_failure_does_not_expose_resolved_workspace(tmp_path) -> None:
    workspace = tmp_path / "art_workspace"
    workspace.mkdir()

    async def runner(args):
        if args[:3] == ("inspect", "--format", "{{json .Config.Labels}}"):
            return 1, b"", b"Error: No such object: moonmind-container-job"
        if args[0] == "create":
            return 1, b"", f"invalid bind src={workspace}".encode()
        return 0, b"", b""

    backend = DockerContainerJobBackend(workspace_root=tmp_path, command_runner=runner)
    with pytest.raises(RuntimeError) as excinfo:
        await backend.create_container(_request(tmp_path))
    assert str(workspace) not in str(excinfo.value)


@pytest.mark.asyncio
async def test_cleanup_retries_transient_credential_removal(tmp_path, monkeypatch):
    published: list[dict] = []

    async def runner(args):
        if args[:2] == ("ps", "-aq"):
            return 0, b"", b""
        raise AssertionError(args)

    async def publish(_request, _name, data):
        published.append(json.loads(data))
        return "artifact:lifecycle"

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=runner, evidence_publisher=publish
    )
    request = _request(tmp_path, networkMode="bridge")
    request.container_ref = "owned-workload"

    attempts = {"count": 0}
    real_remove = backend._remove_auth_dir

    def flaky_remove(auth_dir, *, best_effort):
        attempts["count"] += 1
        if attempts["count"] < 3 and not best_effort:
            raise OSError("transient")
        return real_remove(auth_dir, best_effort=best_effort)

    monkeypatch.setattr(backend, "_remove_auth_dir", flaky_remove)

    result = await backend.cleanup(request)

    # The bounded in-Activity retry recovers the transient failure so credentials
    # do not remain on disk and the terminal result reports success.
    assert attempts["count"] == 3
    assert result.cleanup_succeeded is True
    assert published[0]["cleanupResult"] == "succeeded"
    assert "failureCode" not in published[0]


@pytest.mark.asyncio
async def test_cleanup_reports_failure_after_exhausting_credential_retries(
    tmp_path, monkeypatch
):
    published: list[dict] = []

    async def runner(args):
        if args[:2] == ("ps", "-aq"):
            return 0, b"", b""
        raise AssertionError(args)

    async def publish(_request, _name, data):
        published.append(json.loads(data))
        return "artifact:lifecycle"

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=runner, evidence_publisher=publish
    )
    request = _request(tmp_path, networkMode="bridge")
    request.container_ref = "owned-workload"

    def always_fail(_auth_dir, *, best_effort):
        if not best_effort:
            raise OSError("persistent")

    monkeypatch.setattr(backend, "_remove_auth_dir", always_fail)

    result = await backend.cleanup(request)

    # A persistent failure still publishes durable lifecycle evidence rather than
    # discarding it, and surfaces the credential-cleanup failure code.
    assert result.cleanup_succeeded is False
    assert published[0]["cleanupResult"] == "failed"
    assert published[0]["failureCode"] == "credential_cleanup_failed"


@pytest.mark.asyncio
async def test_publish_diagnostics_preserves_refs_when_egress_evidence_fails(tmp_path):
    published: dict[str, bytes] = {}

    async def runner(args):
        # The attachment inspection fails, which previously propagated and
        # discarded the already-uploaded logs and outputs.
        if args[:3] == ("inspect", "--format", "{{json .NetworkSettings.Networks}}"):
            return 1, b"", b"no such container"
        raise AssertionError(args)

    async def publish(_request, name, data):
        published[name] = data
        return f"artifact:{name}"

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=runner, evidence_publisher=publish
    )
    request = _request(tmp_path, networkMode="bridge")
    request.container_ref = "owned-workload"

    diagnostics_ref = await backend._publish_runtime_diagnostics(
        request,
        logs_ref="artifact:logs",
        stdout_ref="artifact:stdout",
        stderr_ref="artifact:stderr",
        manifest=[],
    )

    assert diagnostics_ref == f"artifact:{JOB_ID}-diagnostics.json"
    body = json.loads(published[f"{JOB_ID}-diagnostics.json"])
    assert body["logsRef"] == "artifact:logs"
    assert body["egressEvidence"]["state"] == "unavailable"


@pytest.mark.asyncio
async def test_reconcile_recovers_launch_attestation_for_bridge(tmp_path):
    published: list[tuple[str, dict]] = []

    async def runner(args):
        args = tuple(args)
        if args[:3] == ("inspect", "--format", "{{json .Config.Labels}}"):
            return 0, json.dumps({LABEL_OWNERSHIP: f"{JOB_ID}:v1"}).encode(), b""
        if args[:3] == ("inspect", "--format", "{{.State.Running}}"):
            return 0, b"true", b""
        if args[:2] == ("network", "inspect"):
            return 0, b'{"Internal":true,"EnableIPv6":false}', b""
        if (
            args[0] == "inspect"
            and "NetworkSettings.Networks" in args[2]
            and args[-1] != DEFAULT_EGRESS_PROFILE.gateway_ref
        ):
            payload = {
                "labels": {
                    "moonmind.egress.profile": DEFAULT_EGRESS_PROFILE.ref,
                    "moonmind.egress.profile_digest": DEFAULT_EGRESS_PROFILE.digest,
                    "moonmind.egress.applied_rule_digest": (
                        _expected_applied_rule_digest()
                    ),
                },
                "networks": {
                    EGRESS_NETWORK_REF: {
                        "NetworkID": "restricted-network-id",
                        "EndpointID": "recovered-endpoint-id",
                        "IPAddress": "172.31.0.7",
                    }
                },
                "imageRef": "sha256:" + "a" * 64,
                "image": "sha256:" + "a" * 64,
            }
            return 0, json.dumps(payload).encode(), b""
        if args[0] == "inspect" and "NetworkSettings.Networks" in args[2]:
            payload = {
                "labels": {
                    "moonmind.egress.enforcer": ENFORCER_IMPLEMENTATION,
                },
                "networks": {
                    EGRESS_NETWORK_REF: {},
                    "moonmind_sandbox-egress-network": {},
                    OMNIGENT_EGRESS_NETWORK_REF: {},
                    CONTROL_PLANE_NETWORK_REF: {},
                },
                "image": "sha256:gateway-image",
                "health": "healthy",
            }
            return 0, json.dumps(payload).encode(), b""
        if args[:2] == ("exec", DEFAULT_EGRESS_PROFILE.gateway_ref):
            if args[2] == "tail":
                return 0, b"", b""
            if args[2] == "sha256sum":
                return (
                    0,
                    "".join(
                        f"{EGRESS_FILE_DIGESTS[p.rsplit('/', 1)[-1]].removeprefix('sha256:')}  {p}\n"
                        for p in args[3:]
                    ).encode(),
                    b"",
                )
            return 0, b"", b""
        if args[:3] == ("image", "inspect", "--format"):
            return 0, b'"amd64"', b""
        return 0, b"", b""

    async def publish(_request, name, data):
        published.append((name, json.loads(data)))
        return f"artifact:{name}"

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=runner, evidence_publisher=publish
    )
    result = await backend.reconcile_container(_request(tmp_path, networkMode="bridge"))

    # A reconciled bridge container republishes launch attestation evidence so its
    # durable reference is not lost when the create step is skipped.
    assert result.container_ref is not None
    assert result.diagnostics_ref == f"artifact:{JOB_ID}-egress-attestation.json"
    assert published[0][1]["reconciliationResult"] == "recovered"
    assert published[0][1]["evidenceStage"] == "running"
    assert published[0][1]["networkIdentity"] == "restricted-network-id"


@pytest.mark.asyncio
def test_automatic_resource_accounting_is_gone_not_disabled(tmp_path) -> None:
    """New workflows depend on ordinary Docker execution and explicit settings."""

    backend = DockerContainerJobBackend(workspace_root=tmp_path)
    for gone in (
        "_machine_capacity",
        "_cpu_pool",
        "_machine_budget",
        "_owned_inventory",
        "_shared_cpu",
        "_cpu_limit",
        "_machine_reservation",
        "_reserve_machine_capacity",
        "_record_machine_capacity",
        "_release_machine_capacity",
    ):
        assert not hasattr(backend, gone), gone
    assert backend._settings.max_active_jobs >= 1
    assert "Waiting for a container-job slot" in backend._slot_wait_message()


@pytest.mark.asyncio
async def test_create_applies_explicit_cpu_memory_and_pid_limits(tmp_path):
    """Fixed limits reach Docker verbatim; there is no pool to subtract from."""

    (tmp_path / "art_workspace").mkdir()
    commands = []
    record = _recording_runner(commands)

    async def runner(args):
        return await record(args)

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=runner,
    )
    await backend.create_container(
        _request(
            tmp_path,
            resources={"cpuMillis": 2000, "memoryMiB": 4096, "pids": 512},
        )
    )
    create = next(c for c in commands if c[0] == "create")
    assert create[create.index("--cpus") + 1] == "2.0"
    assert create[create.index("--memory") + 1] == "4096m"
    assert create[create.index("--pids-limit") + 1] == "512"
    assert "--cgroup-parent" not in create


def _python_test_resources(memory_env: dict[str, str]) -> dict:
    from moonmind.container_job_cli import python_test_submission

    agent_env = {
        "MOONMIND_AGENT_RUN_ID": "mm:run-1",
        "MOONMIND_RUNTIME_ID": "codex_cli",
        "MOONMIND_CONTAINER_JOBS_SESSION_ID": "sess-1",
    }
    return python_test_submission([], env={**agent_env, **memory_env})["spec"][
        "resources"
    ]


@pytest.mark.asyncio
async def test_selected_python_test_size_agrees_across_admission_record_and_docker(
    tmp_path,
):
    """A small-host deployment resizes the built-in request instead of rejecting it."""

    (tmp_path / "art_workspace").mkdir()
    commands: list = []
    small_host = resolve_container_backend_settings(
        {
            "MOONMIND_CONTAINER_BACKEND_MAX_MEMORY_MIB": "2048",
            "MOONMIND_PYTHON_TEST_MEMORY_MIB": "2048",
        }
    )
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        settings=small_host,
        command_runner=_recording_runner(commands),
    )
    resources = _python_test_resources({"MOONMIND_PYTHON_TEST_MEMORY_MIB": "2048"})

    result = await backend.create_container(_request(tmp_path, resources=resources))

    create = next(c for c in commands if c[0] == "create")
    assert create[create.index("--memory") + 1] == "2048m"
    assert create[create.index("--cpus") + 1] == "2.0"
    assert create[create.index("--pids-limit") + 1] == "512"
    assert result.resolved_resources is not None
    assert result.resolved_resources.memory_mib == 2048
    assert result.resolved_resources.cpu_millis == 2000
    assert result.resolved_resources.pids == 512


@pytest.mark.asyncio
async def test_default_python_test_size_is_rejected_not_clamped_under_a_lower_ceiling(
    tmp_path,
):
    """Lowering only the ceiling refuses the 4096 MiB request with a named reason."""

    (tmp_path / "art_workspace").mkdir()
    commands: list = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        settings=resolve_container_backend_settings(
            {"MOONMIND_CONTAINER_BACKEND_MAX_MEMORY_MIB": "2048"}
        ),
        command_runner=_recording_runner(commands),
    )
    resources = _python_test_resources({})
    assert resources["memoryMiB"] == 4096

    with pytest.raises(ContainerJobBackendError) as raised:
        await backend.create_container(_request(tmp_path, resources=resources))

    assert raised.value.failure_class is ContainerJobFailureClass.RESOURCE_LIMIT_EXCEEDED
    assert "memoryMiB=4096 exceeds the deployment ceiling 2048" in str(raised.value)
    # No container was created, so nothing ran with a changed or missing limit.
    assert not any(c[0] in {"create", "run", "start"} for c in commands)


@pytest.mark.asyncio
async def test_create_executes_a_zero_cpu_legacy_request_through_its_successor(
    tmp_path,
):
    """MoonLadderStudios/MoonMind#4456: a zero CPU value never means unlimited CPU.

    The retired shared-pool interpretation is not re-executed and no pool is
    consulted; an already-admitted legacy request launches through its
    deterministic fixed-resource successor instead. New zero-valued jobs are
    still gated at submission (``ContainerJobService`` requires explicit
    resources for new identities).
    """

    (tmp_path / "art_workspace").mkdir()
    commands: list = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=_recording_runner(commands)
    )
    result = await backend.create_container(
        _request(tmp_path, resources={"cpuMillis": 0, "memoryMiB": 4096}),
    )
    create = next(c for c in commands if c[0] == "create")
    assert create[create.index("--cpus") + 1] == "2.0"
    assert result.resolved_resources is not None
    assert result.resolved_resources.cpu_millis == 2000
    assert result.resolved_resources.minimum_memory_mib is None


@pytest.mark.asyncio
async def test_create_executes_a_memory_range_legacy_request_through_its_successor(
    tmp_path,
):
    """MoonLadderStudios/MoonMind#4456: adaptive negotiation is retired, not re-run.

    A legacy memory range launches through its fixed-resource successor with
    the persisted ``memoryMiB`` as the single fixed limit. New jobs carrying a
    range are still gated at submission.
    """

    (tmp_path / "art_workspace").mkdir()
    commands: list = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=_recording_runner(commands)
    )
    result = await backend.create_container(
        _request(
            tmp_path,
            resources={
                "cpuMillis": 2000,
                "memoryMiB": 4096,
                "minimumMemoryMiB": 2048,
            },
        ),
    )
    create = next(c for c in commands if c[0] == "create")
    assert create[create.index("--memory") + 1] == "4096m"
    assert result.resolved_resources is not None
    assert result.resolved_resources.cpu_millis == 2000
    assert result.resolved_resources.memory_mib == 4096
    assert result.resolved_resources.minimum_memory_mib is None


@pytest.mark.asyncio
async def test_historical_resource_requests_remain_decodable():
    """Persisted zero-valued and memory-range requests still parse."""

    from moonmind.schemas.container_job_models import (
        ResourceLimits,
        is_historical_shared_or_adaptive,
    )

    historical = ResourceLimits.model_validate(
        {"cpuMillis": 0, "memoryMiB": 4096, "minimumMemoryMiB": 2048}
    )
    assert is_historical_shared_or_adaptive(historical) is True
    explicit = ResourceLimits.model_validate({"cpuMillis": 2000, "memoryMiB": 4096})
    assert is_historical_shared_or_adaptive(explicit) is False


@pytest.mark.asyncio
async def test_create_executes_a_legacy_successor_with_fixed_resources(tmp_path):
    """MoonLadderStudios/MoonMind#4456: an unstarted legacy job keeps a path.

    Reconcile found no container, so the historical request (shared-pool CPU,
    adaptive memory range) launches through its deterministic fixed-resource
    successor instead of dead-ending with a replan message. The original
    request is preserved; the successor is recorded as the resolved resources.
    """

    (tmp_path / "art_workspace").mkdir()
    commands: list = []
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=_recording_runner(commands)
    )
    request = _request(
        tmp_path,
        resources={
            "cpuMillis": 0,
            "memoryMiB": 4096,
            "minimumMemoryMiB": 2048,
            "pids": 512,
        },
    )
    result = await backend.create_container(request)

    create = next(c for c in commands if c[0] == "create")
    assert create[create.index("--cpus") + 1] == "2.0"
    assert create[create.index("--memory") + 1] == "4096m"
    assert create[create.index("--pids-limit") + 1] == "512"
    assert result.resolved_resources is not None
    assert result.resolved_resources.cpu_millis == 2000
    assert result.resolved_resources.memory_mib == 4096
    assert result.resolved_resources.minimum_memory_mib is None
    # The persisted original is never rewritten to look current.
    assert request.request.spec.resources.cpu_millis == 0
    assert request.request.spec.resources.minimum_memory_mib == 2048

    # A repeated attempt converges on the same successor launch.
    repeat_commands: list = []
    repeat_backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=_recording_runner(repeat_commands),
    )
    repeat = await repeat_backend.create_container(
        _request(
            tmp_path,
            resources={
                "cpuMillis": 0,
                "memoryMiB": 4096,
                "minimumMemoryMiB": 2048,
                "pids": 512,
            },
        )
    )
    repeat_create = next(c for c in repeat_commands if c[0] == "create")

    def _without_expiry(argv: tuple[str, ...]) -> tuple[str, ...]:
        """Drop the wall-clock expiry label; it is deployment metadata, not resources."""
        tokens = list(argv)
        kept: list[str] = []
        idx = 0
        while idx < len(tokens):
            token = tokens[idx]
            if token == "--label" and idx + 1 < len(tokens):
                nxt = tokens[idx + 1]
                if nxt.startswith(f"{LABEL_EXPIRES_AT}="):
                    idx += 2
                    continue
                kept.extend([token, nxt])
                idx += 2
                continue
            if token.startswith(f"{LABEL_EXPIRES_AT}="):
                idx += 1
                continue
            kept.append(token)
            idx += 1
        return tuple(kept)

    assert _without_expiry(repeat_create) == _without_expiry(create)
    assert repeat.resolved_resources == result.resolved_resources
    # Deterministic convergence: the resource-relevant launch flags agree.
    for flag in ("--cpus", "--memory", "--pids-limit"):
        assert repeat_create[repeat_create.index(flag) + 1] == create[create.index(flag) + 1]


@pytest.mark.asyncio
async def test_legacy_successor_beyond_the_deployment_ceiling_stays_rejected(
    tmp_path,
):
    """A successor the ceiling cannot admit still fails closed for the operator."""

    (tmp_path / "art_workspace").mkdir()
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=_recording_runner([])
    )
    with pytest.raises(ContainerJobBackendError) as raised:
        await backend.create_container(
            _request(
                tmp_path,
                resources={
                    "cpuMillis": 0,
                    "memoryMiB": 1048576,
                    "minimumMemoryMiB": 524288,
                },
            ),
        )
    assert (
        raised.value.failure_class is ContainerJobFailureClass.RESOURCE_LIMIT_EXCEEDED
    )


@pytest.mark.asyncio
async def test_legacy_successor_name_is_deterministic_and_reconcile_skips_create(
    tmp_path,
):
    """MoonLadderStudios/MoonMind#4456: duplicate retries converge on one successor."""

    import json as _json

    (tmp_path / "art_workspace").mkdir()
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=_recording_runner([])
    )
    first = _request(
        tmp_path,
        resources={
            "cpuMillis": 0,
            "memoryMiB": 4096,
            "minimumMemoryMiB": 2048,
        },
    )
    second = _request(
        tmp_path,
        resources={
            "cpuMillis": 0,
            "memoryMiB": 4096,
            "minimumMemoryMiB": 2048,
        },
    )
    assert backend._name(first) == backend._name(second)
    other = first.model_copy(
        update={"ownership_token": "container-job:ffffffffffffffffffffffffffffffff:v9"}
    )
    assert backend._name(other) != backend._name(first)

    async def owned_runner(args):
        args = tuple(args)
        if args[:3] == ("inspect", "--format", "{{json .Config.Labels}}"):
            return 0, _json.dumps({LABEL_OWNERSHIP: first.ownership_token}).encode(), b""
        if args[:2] == ("inspect", "--format"):
            return 0, b"true", b""
        return 0, b"", b""

    owned_backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=owned_runner
    )
    reconciled = await owned_backend.reconcile_container(first)
    assert reconciled.container_ref == backend._name(first)
    assert reconciled.running is True


@pytest.mark.asyncio
async def test_legacy_successor_stop_and_remove_follow_the_same_continuation(
    tmp_path,
):
    """MoonLadderStudios/MoonMind#4456: cancel/cleanup follow the successor."""

    import json as _json

    (tmp_path / "art_workspace").mkdir()
    commands: list = []

    async def lifecycle_runner(args):
        args = tuple(args)
        commands.append(args)
        if args[:3] == ("inspect", "--format", "{{json .Config.Labels}}"):
            return (
                0,
                _json.dumps(
                    {LABEL_OWNERSHIP: f"{JOB_ID}:v1"}
                ).encode(),
                b"",
            )
        if args[0] == "version":
            return 0, b"27.0.0", b""
        return 0, b"", b""

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=lifecycle_runner
    )
    request = _request(
        tmp_path,
        resources={
            "cpuMillis": 0,
            "memoryMiB": 4096,
            "minimumMemoryMiB": 2048,
        },
    )
    # Create first with no existing container visible, then stop/remove the
    # same continuation. The recording create runner reports absence so the
    # successor launches; lifecycle_runner reports ownership for stop/remove.
    create_commands: list = []
    create_backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=_recording_runner(create_commands)
    )
    created = await create_backend.create_container(request)
    assert created.container_ref == backend._name(request)
    request.container_ref = created.container_ref

    await backend.stop_container(request)
    await backend.remove_container(request)
    kinds = [c[0] for c in commands]
    assert "stop" in kinds and "rm" in kinds
    assert any(created.container_ref in c for c in commands if c[0] in {"stop", "rm"})

    async def gone_runner(args):
        args = tuple(args)
        if args[:3] == ("inspect", "--format", "{{json .Config.Labels}}"):
            return 1, b"", b"Error: No such object: moonmind-container-job"
        return 0, b"", b""

    gone_backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=gone_runner
    )
    await gone_backend.remove_container(request)


@pytest.mark.asyncio
@pytest.mark.parametrize("volume", [None, "agent_workspaces"])
async def test_resolve_external_state_never_grants_workspace_store_root(tmp_path, volume):
    backend = DockerContainerJobBackend(workspace_root=tmp_path, workspace_volume_name=volume)
    request = _request(tmp_path, workspaceRef={"kind": "external_state", "artifactRef": "."})
    with pytest.raises(RuntimeError, match="workspace is unavailable"):
        await backend.resolve_workspace(request)


@pytest.mark.asyncio
async def test_login_private_cache_is_reused_by_human_not_execution(tmp_path, monkeypatch):
    from moonmind.workflows.temporal import container_job_backend as backend_module

    monkeypatch.setattr(backend_module, "login_mode_enabled", lambda: True)
    alice = "11111111-1111-4111-8111-111111111111"
    bob = "22222222-2222-4222-8222-222222222222"
    volumes = {}

    async def runner(args):
        if args[:2] == ("volume", "create"):
            volumes.setdefault(
                args[-1], dict(args[i + 1].split("=", 1) for i, value in enumerate(args) if value == "--label")
            )
            return 0, b"", b""
        assert args[:2] == ("volume", "inspect")
        return 0, json.dumps(volumes[args[-1]]).encode(), b""

    settings = resolve_container_backend_settings(DECLARED_CACHE_SOURCES_ENV)
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, settings=settings, command_runner=runner,
    )
    cache = settings.cache_source(PRIMARY_CACHE_REF)
    request = _request(tmp_path)
    names = {}
    for owner in (alice, bob, alice):
        user_request = request.model_copy(update={"owner": request.owner.model_copy(
            update={"principal_id": owner, "principal_type": "user"}
        )})
        name = await backend._ensure_cache_volume(cache, request=user_request)
        assert name != cache.volume_name
        assert names.setdefault(owner, name) == name
    assert names[alice] != names[bob]

    async def owner_of(workflow_id, *, require_user):
        assert require_user and workflow_id == "mm:3254"
        return alice

    monkeypatch.setattr(backend_module, "workflow_owner_id", owner_of)
    assert await backend._ensure_cache_volume(cache, request=request) == names[alice]
    volumes[names[alice]] = volumes[names[bob]].copy()
    with pytest.raises(RuntimeError, match="owner cannot be verified"):
        await backend._ensure_cache_volume(cache, request=request)


@pytest.mark.asyncio
async def test_login_container_job_workspace_requires_same_owner(tmp_path, monkeypatch):
    from moonmind.workflows.temporal import container_job_backend as backend_module
    from moonmind.workflows.temporal.runtime.workspace_locators import (
        SandboxWorkspaceRecord, SandboxWorkspaceRecordStore,
    )

    alice = "11111111-1111-4111-8111-111111111111"
    bob = "22222222-2222-4222-8222-222222222222"

    async def owner_of(workflow_id, *, require_user):
        assert require_user
        return {"alice-run": alice, "bob-run": bob}[workflow_id]

    monkeypatch.setattr(backend_module, "login_mode_enabled", lambda: True)
    monkeypatch.setattr(backend_module, "workflow_owner_id", owner_of)
    commands = []
    backend = _cache_backend(tmp_path, commands)
    for owner, run in ((alice, "alice-run"), (bob, "bob-run")):
        path = tmp_path / "temporal_sandbox" / run / "repo"
        path.mkdir(parents=True)
        SandboxWorkspaceRecordStore(tmp_path).ensure(SandboxWorkspaceRecord(
            workspace_id=run, workflow_id=run, step_execution_id="s", relative_path="repo",
        ))
        request = _request(tmp_path, workspaceRef={"kind": "sandbox", "workspaceId": run, "relativePath": "repo"})
        own = request.model_copy(update={"owner": request.owner.model_copy(
            update={"principal_id": owner, "principal_type": "user"}
        )})
        resolved = await backend.resolve_workspace(own)
        assert resolved.resolved_workspace_ref == str(path)
        # Replay cannot replace the resolved path with an adjacent owner's directory.
        tampered = own.model_copy(update={"resolved_workspace_ref": str(tmp_path / "other-owner")})
        with pytest.raises(RuntimeError, match="no longer matches"):
            await backend.create_container(tampered)
        other = own.model_copy(update={"owner": own.owner.model_copy(
            update={"principal_id": bob if owner == alice else alice}
        )})
        with pytest.raises(RuntimeError, match="owner cannot be verified"):
            await backend.resolve_workspace(other)
    assert not commands


@pytest.mark.asyncio
async def test_login_cache_aliases_share_only_the_same_owners_volume(tmp_path, monkeypatch):
    from moonmind.workflows.temporal import container_job_backend as backend_module

    monkeypatch.setattr(backend_module, "login_mode_enabled", lambda: True)
    alice = "11111111-1111-4111-8111-111111111111"
    bob = "22222222-2222-4222-8222-222222222222"
    sources = [
        {"cacheRef": "scanner-feeds", "volumeName": "scanner_feeds_volume",
         "target": "/opt/moonmind-scanner-feeds", "readOnly": False},
        {"cacheRef": "scanner-db", "volumeName": "scanner_feeds_volume",
         "target": "/opt/moonmind-scanner-db", "readOnly": True},
    ]
    volumes, commands = {}, []
    legacy_runner = _recording_runner(commands)

    async def runner(args):
        if args[:2] == ("volume", "create"):
            volumes.setdefault(
                args[-1], dict(args[i + 1].split("=", 1) for i, item in enumerate(args) if item == "--label")
            )
            return 0, b"", b""
        if args[:2] == ("volume", "inspect"):
            return 0, json.dumps(volumes[args[-1]]).encode(), b""
        return await legacy_runner(args)

    settings = resolve_container_backend_settings({
        **DECLARED_CACHE_SOURCES_ENV,
        "MOONMIND_CONTAINER_BACKEND_CACHE_SOURCES": json.dumps(sources),
    })
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, settings=settings, command_runner=runner,
    )

    from moonmind.workflows.temporal.runtime.workspace_locators import (
        SandboxWorkspaceRecord, SandboxWorkspaceRecordStore,
    )

    async def owner_of(workflow_id, *, require_user):
        assert require_user
        return workflow_id

    monkeypatch.setattr(backend_module, "workflow_owner_id", owner_of)
    for owner in (alice, bob):
        path = tmp_path / "temporal_sandbox" / owner / "repo"
        path.mkdir(parents=True)
        SandboxWorkspaceRecordStore(tmp_path).ensure(SandboxWorkspaceRecord(
            workspace_id=owner, workflow_id=owner, step_execution_id="s", relative_path="repo",
        ))

    async def mount(owner, index):
        ref = sources[index]
        request = _request(tmp_path, workspaceRef={
            "kind": "sandbox", "workspaceId": owner, "relativePath": "repo",
        }, caches=[{
            "cacheRef": ref["cacheRef"], "target": ref["target"], "readOnly": ref["readOnly"],
        }])
        request = request.model_copy(update={"owner": request.owner.model_copy(
            update={"principal_id": owner, "principal_type": "user"}
        )})
        resolved = await backend.resolve_workspace(request)
        request = request.model_copy(update={"resolved_workspace_ref": resolved.resolved_workspace_ref})
        await backend.create_container(request)
        command = next(command for command in reversed(commands) if command[0] == "create")
        return next(item for item in command if item.startswith("type=volume,src="))

    alice_writer = await mount(alice, 0)
    alice_reader = await mount(alice, 1)
    bob_reader = await mount(bob, 1)
    assert alice_writer.split(",dst=")[0] == alice_reader.split(",dst=")[0]
    assert alice_reader.split(",dst=")[0] != bob_reader.split(",dst=")[0]
    assert not alice_writer.endswith(",readonly")
    assert alice_reader.endswith(",readonly") and bob_reader.endswith(",readonly")
    assert len(volumes) == 2

@pytest.mark.asyncio
async def test_versioned_cache_mount_attests_actual_daemon_attachment(tmp_path):
    (tmp_path / "art_workspace").mkdir()
    commands, volumes = [], {}
    mount_rw = True
    legacy_runner = _recording_runner(commands)
    settings = resolve_container_backend_settings({CACHE_SOURCES_ENV_KEY: json.dumps([
        {"cacheRef": PRIMARY_CACHE_REF, "volumeName": PRIMARY_CACHE_VOLUME,
         "target": PRIMARY_CACHE_TARGET, "compatibilityVersion": "tool-v1"},
    ])})
    async def runner(args):
        if args[:2] == ("volume", "create"):
            volumes.setdefault(args[-1], dict(args[i+1].split("=", 1) for i, v in enumerate(args) if v == "--label"))
            return 0, b"", b""
        if args[:2] == ("volume", "inspect"):
            if args[-1] not in volumes:
                return 1, b"", b"no such volume"
            return 0, json.dumps({"Name": args[-1], "Driver":"local", "Options":None, "Labels":volumes[args[-1]]}).encode(), b""
        if args[:3] == ("inspect", "--format", "{{json .Mounts}}"):
            return 0, json.dumps([{"Type": "volume", "Name": next(iter(volumes)),
                                 "Destination": PRIMARY_CACHE_TARGET, "RW": mount_rw}]).encode(), b""
        return await legacy_runner(args)
    backend = DockerContainerJobBackend(workspace_root=tmp_path, settings=settings, command_runner=runner)
    spec = dict(caches=[{"cacheRef": PRIMARY_CACHE_REF, "target": PRIMARY_CACHE_TARGET,
                        "compatibilityVersion": "tool-v1"}])
    first = await backend.create_container(_request(tmp_path, **spec))
    second = await backend.create_container(_request(tmp_path, **spec))
    assert len(volumes) == 1
    a, b = first.cache_observations[0], second.cache_observations[0]
    assert a.identity == b.identity
    assert a.presence == "absent" and b.presence == "present"
    assert a.mount_verified and b.mount_verified
    assert a.hit is None and b.hit is None
    with pytest.raises(RuntimeError, match="compatibility"):
        await backend.create_container(_request(tmp_path, caches=[{
            "cacheRef": PRIMARY_CACHE_REF, "target": PRIMARY_CACHE_TARGET,
            "compatibilityVersion": "tool-v2"}]))

    mount_rw = False
    with pytest.raises(RuntimeError, match="mount could not be verified"):
        await backend.create_container(_request(tmp_path, **spec))
    assert any(c[:2] == ("rm", "--force") for c in commands)
    mount_rw = True
    volumes[next(iter(volumes))]["moonmind.cache_identity"] = "foreign"
    with pytest.raises(RuntimeError, match="identity could not be verified"):
        await backend.create_container(_request(tmp_path, **spec))

@pytest.mark.asyncio
@pytest.mark.parametrize("body,valid", [
    (b'{"hits":1,"misses":0,"allocatedBytes":4096}', True),
    (b'{"hits":true,"misses":0}', False),
    (b'{"hits":1,"misses":0,"secret":"value"}', False),
    (b'{"hits":1,"misses":0}' + b" " * 4096, False),
])
async def test_cache_metrics_are_bounded_workload_claims_in_receipt(tmp_path, body, valid):
    from moonmind.schemas.container_job_models import CacheObservation

    workspace = tmp_path / "art_workspace"
    workspace.mkdir()
    (workspace / "metrics.json").write_bytes(body)
    captured = {}

    async def publish(request, name, payload):
        captured[name] = payload
        return "art:cache"

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=_recording_runner([]),
        evidence_publisher=publish,
    )
    request = _request(tmp_path, caches=[{
        "cacheRef": PRIMARY_CACHE_REF, "target": PRIMARY_CACHE_TARGET,
        "compatibilityVersion": "tool-v1", "metricsOutput": "metrics",
    }], outputs=[{"name":"metrics", "relativePath":"metrics.json"}])
    request.container_ref = "owned-workload"
    request.cache_observations = (CacheObservation(
        cacheRef=PRIMARY_CACHE_REF, target=PRIMARY_CACHE_TARGET,
        identity="a"*64, compatibilityVersion="tool-v1",
        readOnly=False, presence="present", mountVerified=True,
    ),)
    await backend.publish_evidence(request)
    observed = json.loads(captured[f"{JOB_ID}-diagnostics.json"])["cacheObservations"][0]
    assert observed["hit"] is None
    assert observed["mountVerified"] is True
    if valid:
        assert observed["workloadCounters"]["hits"] == 1
        assert observed["workloadCounters"]["allocatedBytes"] == 4096
    else:
        assert observed["workloadCounters"] is None

@pytest.mark.asyncio
async def test_versioned_cache_concurrent_jobs_share_volume_not_workspace(tmp_path):
    import asyncio
    import hashlib

    paths = [tmp_path / f"workspace-{i}" for i in range(2)]
    for path in paths:
        path.mkdir()
    volumes = {}
    attachments = {}
    receipts = {}
    state = {}
    settings = resolve_container_backend_settings({CACHE_SOURCES_ENV_KEY: json.dumps([
        {"cacheRef": PRIMARY_CACHE_REF, "volumeName": PRIMARY_CACHE_VOLUME,
         "target": PRIMARY_CACHE_TARGET, "compatibilityVersion": "tool-v1"},
    ])})

    async def daemon(args):
        if args[:2] == ("volume", "inspect"):
            if args[-1] not in volumes:
                return 1, b"", b"no such volume"
            return 0, json.dumps(volumes[args[-1]]).encode(), b""
        if args[:2] == ("volume", "create"):
            await asyncio.sleep(0.01)
            name = args[-1]
            labels = dict(args[i+1].split("=", 1) for i,v in enumerate(args) if v == "--label")
            volumes.setdefault(name, {"Name":name,"Driver":"local","Options":{},
                                      "Labels":labels,"CreatedAt":"2027-01-01"})
            return 0, b"", b""
        if args[0] == "create":
            name = args[args.index("--name")+1]
            volume = next(a.split(",")[1][4:] for a in args if a.startswith("type=volume,src=moonmind-versioned"))
            attachments[name] = volume
            return 0, b"", b""
        if args[:3] == ("inspect", "--format", "{{json .Mounts}}"):
            return 0, json.dumps([{"Type":"volume","Name":attachments[args[-1]],
                                   "Destination":PRIMARY_CACHE_TARGET,"RW":True}]).encode(), b""
        return await _recording_runner([])(args)

    async def publish(request, name, payload):
        receipts[(request.job_id, name)] = payload
        return "art:cache"

    # Two independent backend instances use the same trusted lifecycle store.
    backends = [DockerContainerJobBackend(workspace_root=tmp_path, settings=settings,
        command_runner=daemon, evidence_publisher=publish) for _ in paths]
    requests = []
    for i,path in enumerate(paths):
        request = _request(tmp_path, caches=[{
            "cacheRef":PRIMARY_CACHE_REF,"target":PRIMARY_CACHE_TARGET,
            "compatibilityVersion":"tool-v1","metricsOutput":"metrics"}],
            outputs=[{"name":"metrics","relativePath":"metrics.json"}])
        request.job_id = f"container-job:{i+1:032x}"
        request.ownership_token = request.job_id + ":v1"
        request.resolved_workspace_ref = str(path)
        requests.append(request)
    results = await asyncio.gather(*(b.create_container(r) for b,r in zip(backends,requests)))
    assert len(volumes) == 1
    assert len(attachments) == 2
    assert results[0].cache_observations[0].identity == results[1].cache_observations[0].identity
    assert {r.cache_observations[0].presence for r in results} == {"absent","present"}
    # Portable deterministic content-key fixture; the fake daemon represents
    # the backing mount. This checks the evidence path, not actual Docker I/O.
    for backend,request,result,path in zip(backends,requests,results,paths):
        request.container_ref = result.container_ref
        request.cache_observations = result.cache_observations
        cache = state.setdefault(attachments[result.container_ref], {})
        key = hashlib.sha256(b"generic-build-input").hexdigest()
        hit = key in cache
        if not hit:
            cache[key] = hashlib.pbkdf2_hmac("sha256", b"generic-build-input", b"fixture", 5000)
        (path / "metrics.json").write_text(json.dumps({"hits":int(hit),"misses":int(not hit),
                                                       "allocatedBytes":len(cache[key])}))
        await backend.publish_evidence(request)
    observations = [json.loads(receipts[(r.job_id,f"{r.job_id}-diagnostics.json")])[
                    "cacheObservations"][0] for r in requests]
    assert [o["workloadCounters"]["hits"] for o in observations] == [0,1]
    assert [o["workloadCounters"]["misses"] for o in observations] == [1,0]
    assert all(o["hit"] is None for o in observations)
    assert len(state) == 1


@pytest.mark.asyncio
async def test_nonroot_cache_initialization_uses_only_trusted_helper(tmp_path):
    commands = []
    volumes = {}
    helper = "sha256:" + "a" * 64
    settings = resolve_container_backend_settings({CACHE_SOURCES_ENV_KEY: json.dumps([{
        "cacheRef": PRIMARY_CACHE_REF, "volumeName": PRIMARY_CACHE_VOLUME, "target": PRIMARY_CACHE_TARGET,
        "compatibilityVersion": "v1", "ownerUid": 10001, "ownerGid": 10001, "initImage": helper,
    }])})
    async def runner(args):
        commands.append(args)
        if args[:2] == ("volume", "create"):
            volumes.setdefault(args[-1], dict(args[i+1].split("=",1) for i,v in enumerate(args) if v == "--label"))
        if args[:2] == ("volume", "inspect"):
            if args[-1] not in volumes:
                return 1, b"", b"no such volume"
            return 0, json.dumps({"Name": args[-1], "Driver": "local", "Labels": volumes[args[-1]]}).encode(), b""
        return 0, b"", b""
    backend = DockerContainerJobBackend(workspace_root=tmp_path, settings=settings, command_runner=runner)
    req = _request(tmp_path, caches=[{"cacheRef": PRIMARY_CACHE_REF, "target": PRIMARY_CACHE_TARGET, "compatibilityVersion": "v1"}])
    cache = settings.cache_source(PRIMARY_CACHE_REF)
    name, _ = await backend._versioned_cache_volume(cache, req, provision=True)
    run = [cmd for cmd in commands if cmd[0] == "run"]
    assert len(run) == 1
    assert run[0][-3:] == (helper, "10001:10001", "/cache-init")
    assert "--network=none" in run[0] and "--read-only" in run[0] and "--cap-drop=ALL" in run[0]
    assert "--cap-add=CHOWN" in run[0] and "--pull=never" in run[0] and "--entrypoint=/bin/chown" in run[0]
    assert run[0].count("--mount") == 1
    assert f"type=volume,src={name},dst=/cache-init,volume-nocopy" in run[0]
    from dataclasses import replace
    assert (await backend._versioned_cache_identity(replace(cache, owner_uid=10002), req))[0] != name


@pytest.mark.asyncio
async def test_cache_reconcile_missing_declaration_is_typed_denial(tmp_path):
    backend = DockerContainerJobBackend(workspace_root=tmp_path, command_runner=AsyncMock(return_value=(0,b"true",b"")), settings=resolve_container_backend_settings({}))
    req = _request(tmp_path, caches=[{"cacheRef":"no-longer-configured","target":"/cache","compatibilityVersion":"v1"}])
    from moonmind.schemas.container_job_models import ContainerJobFailureClass
    from moonmind.workflows.temporal.container_job_backend import ContainerJobBackendError
    with pytest.raises(ContainerJobBackendError) as failure:
        await backend._recover_versioned_cache_mounts(req, "owned")
    assert failure.value.failure_class == ContainerJobFailureClass.CACHE_UNAVAILABLE


@pytest.mark.parametrize("overrides", [
    {"ownerUid": 10001}, {"ownerUid": True, "initImage":"sha256:"+"a"*64},
    {"ownerUid": -1, "initImage":"sha256:"+"a"*64},
    {"ownerUid": 10001, "initImage":"alpine:latest"},
])
def test_nonroot_cache_configuration_fails_closed(overrides):
    with pytest.raises(RuntimeError, match="cache ownership"):
        resolve_container_backend_settings({CACHE_SOURCES_ENV_KEY:json.dumps([{
            "cacheRef":"cache","volumeName":"scope","target":"/cache","compatibilityVersion":"v1", **overrides,
        }])})


@pytest.mark.asyncio
async def test_nonroot_versioned_workload_requires_declared_initializer(tmp_path):
    settings = resolve_container_backend_settings({CACHE_SOURCES_ENV_KEY: json.dumps([{
        "cacheRef": PRIMARY_CACHE_REF, "volumeName": PRIMARY_CACHE_VOLUME, "target": PRIMARY_CACHE_TARGET,
        "compatibilityVersion": "v1",
    }])})
    commands = []
    record = _recording_runner(commands)
    async def runner(args):
        if args[:4] == ("image", "inspect", "--format", "{{.Config.User}}"):
            return 0, b"10001:10001", b""
        return await record(args)
    backend = DockerContainerJobBackend(workspace_root=tmp_path, settings=settings, command_runner=runner)
    with pytest.raises(ContainerJobBackendError, match="requires declared ownerUid"):
        await backend.create_container(_request(tmp_path, caches=[{"cacheRef": PRIMARY_CACHE_REF, "target": PRIMARY_CACHE_TARGET, "compatibilityVersion": "v1"}]))
    assert not any(command[0] in {"create", "start", "run"} for command in commands)
