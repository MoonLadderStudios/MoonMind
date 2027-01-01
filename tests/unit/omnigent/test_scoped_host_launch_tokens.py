"""The staged external-host token contract, without enabling login."""

import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest

from moonmind.omnigent.host_services.scoped_tokens import (
    HostLaunchTokenService,
    ScopedHostAuthenticationError,
)

NOW = int(datetime(2026, 12, 31, tzinfo=UTC).timestamp())
MACHINE = "backend-machine-token"


@pytest.mark.asyncio
async def test_reference_contract_is_scoped_and_replacement_is_explicit():
    host = uuid4().hex
    calls = []

    def respond(request):
        assert request.headers["Authorization"] == f"Bearer {MACHINE}"
        calls.append((request.method, request.url.path))
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.url.path == "/v1/hosts":
            assert json.loads(request.content) == {"host_id": host, "name": "host-name"}
            return httpx.Response(201, json={"host_id": host, "name": "host-name", "token": "launch-secret", "expires_at": NOW + 60})
        assert request.url.path == f"/v1/hosts/{host}/token"
        return httpx.Response(200, json={"host_id": host, "name": "host-name", "token": "replacement-secret", "expires_at": NOW + 120})

    service = HostLaunchTokenService(server_url="http://test", backend_credential=MACHINE, transport=httpx.MockTransport(respond), clock=lambda: NOW)
    first = await service.issue(host, "host-name")
    replacement = await service.replace_stopped_host(host, "host-name")
    assert first.value == "launch-secret"
    assert replacement.value == "replacement-secret"
    assert first.expires_at < replacement.expires_at
    assert "launch-secret" not in repr(first)
    await service.revoke(host)
    assert calls == [("POST", "/v1/hosts"), ("POST", f"/v1/hosts/{host}/token"), ("DELETE", f"/v1/hosts/{host}/token")]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["pin-method-not-allowed", "already-registered", "wrong-host", "wrong-name", "expired", "shared-token", "malformed"])
async def test_issue_refuses_bad_contract_without_fallback(failure):
    host = uuid4().hex
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if failure == "pin-method-not-allowed":
            # The current pinned Omnigent has GET /v1/hosts only.
            return httpx.Response(405, json={"detail": "Method Not Allowed"})
        if failure == "already-registered":
            return httpx.Response(409)
        data = {"host_id": host, "name": "host-name", "token": "launch-secret", "expires_at": NOW + 60}
        if failure == "wrong-host":
            data["host_id"] = uuid4().hex
        if failure == "wrong-name":
            data["name"] = "unrelated"
        if failure == "expired":
            data["expires_at"] = NOW
        if failure == "shared-token":
            data["token"] = MACHINE
        if failure == "malformed":
            data.pop("token")
        return httpx.Response(201, json=data)

    service = HostLaunchTokenService(server_url="http://test", backend_credential=MACHINE, transport=httpx.MockTransport(respond), clock=lambda: NOW)
    with pytest.raises(ScopedHostAuthenticationError) as exc:
        await service.issue(host, "host-name")
    assert MACHINE not in str(exc.value)
    assert "launch-secret" not in str(exc.value)
    assert calls == ["/v1/hosts"]

@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", [
    "not-qualified", "pin", "success", "docker-failure", "failed-retry",
    "conflict-live", "conflict-wrong-name", "conflict-missing-id",
    "conflict-local-host", "conflict-local-volume", "conflict-daemon",
])
async def test_scoped_launch_never_writes_machine_credential(monkeypatch, tmp_path, scenario):
    monkeypatch.setenv("WORKFLOW_WORKSPACE_ROOT", str(tmp_path))
    from moonmind.omnigent.host_ports import (
        HostLaunchSpec, expected_omnigent_host_id, host_correlation_identity,
    )
    from moonmind.omnigent.host_services.launcher import DockerOmnigentHostLauncher
    from moonmind.omnigent.host_services.runtime_scripts import OmnigentRuntimeScriptService
    from moonmind.omnigent.harness_platform.host_classes import HostClass, get_launch_policy
    from moonmind.omnigent.harness_platform.failures import HarnessPlatformError

    lease = "host-lease:test-scoped"
    host = expected_omnigent_host_id(lease, 2)
    name = host_correlation_identity(lease)
    network_calls = []
    failed = False
    registered = scenario.startswith("conflict-")
    def respond(request):
        nonlocal registered
        network_calls.append((request.method, request.url.path))
        assert request.headers["Authorization"] == f"Bearer {MACHINE}"
        if scenario == "pin":
            return httpx.Response(405)
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.method == "GET":
            if scenario == "conflict-missing-id":
                return httpx.Response(404)
            return httpx.Response(200, json={
                "host_id": host, "name": "other" if scenario == "conflict-wrong-name" else name,
                "status": "online" if scenario == "conflict-live" else "offline",
            })
        replacement = request.url.path.endswith("/token")
        if not replacement and registered:
            return httpx.Response(409)
        registered = True
        return httpx.Response(200 if replacement else 201, json={
            "host_id": host, "name": name,
            "token": "replacement-token" if replacement else "host-only-token",
            "expires_at": NOW + 60,
        })
    service = HostLaunchTokenService(
        server_url="http://test", backend_credential=MACHINE,
        transport=httpx.MockTransport(respond), clock=lambda: NOW,
    )
    docker_calls = []
    class Backend:
        async def run(self, argv, **kwargs):
            nonlocal failed
            docker_calls.append((argv, kwargs))
            if argv[2:3] == ["inspect"] and argv[1] in ("container", "volume"):
                if scenario == "conflict-daemon":
                    return 1, "", "cannot connect to Docker daemon"
                if (scenario == "conflict-local-host" and argv[1] == "container"
                    or scenario == "conflict-local-volume" and argv[1] == "volume"):
                    return 0, argv[-1], ""
                return 1, "", f"no such {argv[1]}"
            if scenario in {"docker-failure", "failed-retry"} and not failed and argv[:2] == ["docker", "start"]:
                failed = True
                raise RuntimeError("start failed")
            return 0, "container-id" if argv[1] == "create" else "", ""
    launcher = DockerOmnigentHostLauncher(
        backend=Backend(), runtime_scripts=OmnigentRuntimeScriptService(),
        server_url="http://omnigent:8000", host_api_token=MACHINE,
        scoped_host_tokens=None if scenario == "not-qualified" else service,
    )
    old_attachment = launcher.control_attachment(lease)
    monkeypatch.setattr("moonmind.omnigent.host_services.launcher.login_mode_enabled", lambda: True)
    scoped_attachment = launcher.control_attachment(lease)
    assert old_attachment != scoped_attachment
    host_class = HostClass.model_validate({
        "hostClassId": "omnigent-opencode", "version": 1,
        "imageRef": "ghcr.io/example/opencode@sha256:" + "f" * 64,
        "omnigentVersion": "0.11.0", "omnigentBuildDigest": "sha256:" + "1" * 64,
        "architectures": ["linux/amd64"], "declaredHarnessImplementations": [],
        "integrationModes": ["native-server"], "materializerRefs": ["opencode-auth-json@1"],
        "features": {"readOnlyRoot": True},
        "runtime": {"uid": 1000, "gid": 1000, "home": "/home/app"},
    })
    spec = HostLaunchSpec.model_validate({
        "executionPlanRef": "plan:one", "stepExecutionId": "step-1",
        "runtimeBindingId": "binding-1", "hostLeaseRef": lease,
        "hostLeaseGeneration": 2, "expectedOmnigentHostId": host,
        "hostClassRef": host_class.ref, "imageRef": host_class.imageRef,
        "serverEndpointRef": "default", "serverUrl": "http://omnigent:8000",
        "networkRef": "moonmind_default", "limits": {"cpuMillis": 2000},
        "runtime": {}, "correlationName": name,
        "workspaceAttachment": {"kind": "bind", "sourceRef": "/tmp/workspace",
            "targetPath": "/workspaces/run", "accessMode": "read-write"},
        "skillAttachment": {"kind": "bind", "sourceRef": "/tmp/skills",
            "targetPath": "/opt/moonmind-skills", "accessMode": "read-only"},
        "controlAttachment": scoped_attachment,
        "stateAttachment": {"kind": "volume", "sourceRef": "mm-host-state",
            "targetPath": "/home/app/.omnigent", "accessMode": "read-write"},
        "labels": {},
    })
    async def launch():
        return await launcher.launch(
            spec=spec, host_class=host_class,
            launch_policy=get_launch_policy("omnigent-on-demand@1"),
            credential_handles=[],
        )
    if scenario == "failed-retry":
        from moonmind.omnigent.host_services.scoped_tokens import scoped_host_launch_fence

        with scoped_host_launch_fence(lease):
            with pytest.raises(HarnessPlatformError, match="already in progress"):
                await launch()
        assert not network_calls and not docker_calls
    if scenario in {"not-qualified", "pin"}:
        with pytest.raises(HarnessPlatformError, match="scoped host authentication"):
            await launch()
        assert not docker_calls
        assert network_calls == ([] if scenario == "not-qualified" else [("POST", "/v1/hosts")])
        return
    if scenario.startswith("conflict-"):
        with pytest.raises(HarnessPlatformError, match="scoped host authentication"):
            await launch()
        assert network_calls == [
            ("POST", "/v1/hosts"), ("GET", f"/v1/hosts/{host}"),
        ]
        assert all(argv[2:3] == ["inspect"] for argv, _ in docker_calls)
        return
    if scenario in {"docker-failure", "failed-retry"}:
        with pytest.raises(RuntimeError, match="start failed"):
            await launch()
        assert network_calls[-1] == ("DELETE", f"/v1/hosts/{host}/token")
        if scenario == "failed-retry":
            result = await launch()
            assert "replacement-token" not in repr(result)
            assert network_calls == [
                ("POST", "/v1/hosts"), ("DELETE", f"/v1/hosts/{host}/token"),
                ("POST", "/v1/hosts"), ("GET", f"/v1/hosts/{host}"),
                ("POST", f"/v1/hosts/{host}/token"),
            ]
    else:
        result = await launch()
        assert "host-only-token" not in repr(result)
        assert network_calls == [("POST", "/v1/hosts")]
    assert MACHINE not in repr(docker_calls)
    assert all("host-only-token" not in repr(argv) for argv, _ in docker_calls)
    tokens = [kwargs["input_bytes"] for _, kwargs in docker_calls if kwargs.get("input_bytes")]
    assert tokens == ([b"host-only-token", b"replacement-token"] if scenario == "failed-retry" else [b"host-only-token"])
    create = next(argv for argv, _ in docker_calls if argv[:2] == ["docker", "create"])
    assert f"OMNIGENT_HOST_ID={host}" in create
    assert any("host-token" in arg for arg in create)
    assert all(old_attachment["sourceRef"] not in arg for arg in create)


@pytest.mark.asyncio
async def test_fenced_cleanup_revokes_scoped_generation_not_legacy_or_successor(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKFLOW_WORKSPACE_ROOT", str(tmp_path))
    from moonmind.omnigent.host_ports import expected_omnigent_host_id
    from moonmind.omnigent.host_services.cleanup import DockerOmnigentHostCleanupService
    from moonmind.omnigent.host_services.scoped_tokens import scoped_control_volume_name
    from moonmind.omnigent.harness_platform.failures import HarnessPlatformError

    lease = "host-lease:cleanup"
    requests = []
    def respond(request):
        requests.append((request.method, request.url.path))
        return httpx.Response(204)
    service = HostLaunchTokenService(
        server_url="http://test", backend_credential=MACHINE,
        transport=httpx.MockTransport(respond),
    )
    class Backend:
        generation = 2
        async def run(self, argv, **kwargs):
            if argv[1:3] == ["container", "inspect"]:
                return 0, f"{lease}|{self.generation}", ""
            if argv[1:3] == ["volume", "inspect"]:
                return 1, "", "No such volume"
            return 0, "", ""
    backend = Backend()
    cleanup = DockerOmnigentHostCleanupService(backend, scoped_host_tokens=service)
    async def execute(control):
        return await cleanup.cleanup(
            container_name="host", host_lease_ref=lease, host_lease_generation=2,
            state_volume_ref="state", control_volume_ref=control,
        )
    await execute("legacy-control")
    assert not requests
    backend.generation = 3
    with pytest.raises(HarnessPlatformError, match="stale owner"):
        await execute(scoped_control_volume_name(lease))
    assert not requests
    backend.generation = 2
    await execute(scoped_control_volume_name(lease))
    assert requests == [("DELETE", f"/v1/hosts/{expected_omnigent_host_id(lease, 2)}/token")]
