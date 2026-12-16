"""MoonMind's Omnigent requests under a client-credentials machine token.

Omnigent confines a machine token to a short path list. These tests send every
request MoonMind can make through the pinned server's own token check, so a new
client method or chat route outside that list fails here.
"""

from __future__ import annotations

import importlib
import inspect
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import jwt
import pytest
from starlette.requests import HTTPConnection

from api_service.api.routers.omnigent_bridge import MACHINE_TOKEN_REFUSED_WEBSOCKETS
from moonmind.omnigent.harness_platform.catalog_service import (
    InMemoryHarnessCatalogRepository,
    OmnigentHarnessCatalogService,
)
from moonmind.omnigent.harness_platform.failures import HarnessPlatformError
from moonmind.omnigent.host_services import upstream_probes
from moonmind.omnigent.host_services.registration import OmnigentHostRegistrationService
from moonmind.omnigent.native_ui_compat import (
    _PINNED_HTTP_ROUTES,
    _WEBSOCKET_ROUTES,
    DISPOSITION_SERVED,
    classify_native_ui_http,
    classify_native_ui_websocket,
    upstream_http_path,
    upstream_websocket_path,
)
from moonmind.omnigent.settings import resolved_machine_principal
from moonmind.workflows.adapters.omnigent_client import OmnigentHttpClient

_ROOT = Path(__file__).resolve().parents[3]
_PINNED = _ROOT / "omnigent"
_PRINCIPAL = "moonmind-service"
_COOKIE_KEY = b"k" * 32
# Routes the pinned server answers without an identity. Everything else needs
# one, so a path missing here is checked against the token rather than skipped.
_UNAUTHENTICATED = frozenset({"/", "/health", "/v1/info", "/api/version"})

_HOST = {
    "host_id": "1" * 32,
    "name": "mm-host",
    "owner": _PRINCIPAL,
    "status": "online",
    "configured_harnesses": {"codex-native": True},
}

# Every public client operation, so a new one cannot skip the check.
_CLIENT_CALLS: dict[str, tuple[tuple, dict]] = {
    "list_agents": ((), {}),
    "list_harnesses": ((), {}),
    "supports_session_process_home": ((), {}),
    "get_version": ((), {}),
    "get_host": (("h",), {}),
    "get_host_model_options": (("h", "codex-native"), {}),
    "list_hosts": ((), {}),
    "create_agent_bundle": ((), {"filename": "a.tgz", "content": b"x"}),
    "list_sessions": ((), {"agent_id": "a", "after": "s"}),
    "create_session": (({},), {}),
    "fork_session": (("s", {}), {}),
    "update_session": (("s", {}), {}),
    "launch_runner": (("h",), {"session_id": "s", "workspace": "/w"}),
    "get_session": (("s",), {}),
    "list_session_child_sessions": (("s",), {}),
    "list_session_items": (("s",), {"after": "i"}),
    "post_event": (("s", {"type": "message"}), {}),
    "stream_events": (("s",), {}),
    "resolve_elicitation": (("s", "e", {}), {}),
    "list_changed_files": (("s",), {}),
    "list_workspace_files": (("s",), {}),
    "get_workspace_file": (("s", "a.py"), {}),
    "get_workspace_diff": (("s", "a.py"), {}),
    "list_session_files": (("s",), {}),
    "get_session_file_content": (("s", "f"), {}),
    "interrupt": (("s",), {}),
    "stop_session": (("s",), {}),
    "delete_session": (("s",), {}),
}
# MoonMind never requests these paths, which the pinned server does not serve.
_UNUSED_CLIENT_OPERATIONS = {
    "get_agent",
    "detect_host_credentials",
    "store_host_credential",
    "install_host_harness",
}


@pytest.fixture
def pinned(monkeypatch):
    """Import the pinned server's own modules without leaking them to others."""

    assert (
        _PINNED / "omnigent/server/auth.py"
    ).is_file(), "initialize the pinned Omnigent submodule"

    def loaded() -> dict:
        return {
            name: module
            for name, module in sys.modules.items()
            if name.partition(".")[0] == "omnigent"
        }

    before = loaded()
    for name in before:
        del sys.modules[name]
    monkeypatch.syspath_prepend(str(_PINNED))
    try:
        yield SimpleNamespace(
            auth=importlib.import_module("omnigent.server.auth"),
            accounts=importlib.import_module("omnigent.server.accounts_config"),
            plugins=importlib.import_module("omnigent.harness_plugins"),
        )
    finally:
        for name in loaded():
            del sys.modules[name]
        sys.modules.update(before)


class _PinnedGate:
    """Answer requests after the pinned server's real identity check."""

    def __init__(self, pinned, *, responses: dict | None = None) -> None:
        self._provider = pinned.auth.UnifiedAuthProvider(
            source="accounts",
            accounts_config=pinned.accounts.AccountsConfig(
                cookie_secret=_COOKIE_KEY,
                session_ttl_hours=8,
                base_url="http://omnigent.test",
                init_admin_password=None,
                invite_ttl_seconds=60,
                magic_ttl_seconds=60,
            ),
        )
        self._responses = responses or {}
        self.requests: list[tuple[str, str, int]] = []

    @staticmethod
    def token(*, machine: bool) -> str:
        now = int(time.time())
        claims = {"sub": _PRINCIPAL, "iat": now, "exp": now + 600}
        # The claim the client-credentials grant adds, and a static bearer lacks.
        return jwt.encode(
            claims | ({"scope": "sessions"} if machine else {}),
            _COOKIE_KEY,
            algorithm="HS256",
        )

    def admits(self, path: str, headers: httpx.Headers, kind: str = "http") -> bool:
        connection = HTTPConnection(
            {
                "type": kind,
                "scheme": "http",
                "server": ("omnigent.test", 80),
                "path": path,
                "query_string": b"",
                "headers": [(k.lower(), v) for k, v in headers.raw],
            }
        )
        # The bearer check itself. ``get_user_id`` wraps it with account lookups
        # that need the server's database packages, which MoonMind lacks.
        return (
            path in _UNAUTHENTICATED
            or self._provider._check_cookie(connection) == _PRINCIPAL
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        status = 200 if self.admits(path, request.headers) else 401
        self.requests.append((request.method, path, status))
        if status != 200:
            return httpx.Response(status, json={"detail": "Not authenticated"})
        if path in self._responses:
            return httpx.Response(200, json=self._responses[path])
        if path.endswith("/stream"):
            return httpx.Response(200, text="data: [DONE]\n\n")
        if "/diff/" in path or "/filesystem/" in path or path.endswith("/content"):
            return httpx.Response(200, content=b"text")
        return httpx.Response(
            200,
            json={
                "data": [],
                "hosts": [],
                "version": "0.22.0",
                "session_process_home": True,
            },
        )

    def client(self, *, machine: bool, **kwargs) -> OmnigentHttpClient:
        return OmnigentHttpClient(
            base_url="http://omnigent.test",
            api_token=self.token(machine=machine),
            transport=httpx.MockTransport(self),
            **({"machine_principal": _PRINCIPAL} if machine else {}),
            **kwargs,
        )


async def _call(client: OmnigentHttpClient, name: str) -> None:
    args, kwargs = _CLIENT_CALLS[name]
    result = getattr(client, name)(*args, **kwargs)
    if inspect.isasyncgen(result):
        async for _ in result:
            pass
    else:
        await result


def test_every_client_operation_is_listed() -> None:
    public = {
        name
        for name, member in inspect.getmembers(OmnigentHttpClient)
        if not name.startswith("_")
        and (inspect.iscoroutinefunction(member) or inspect.isasyncgenfunction(member))
    }
    assert public == set(_CLIENT_CALLS) | _UNUSED_CLIENT_OPERATIONS


def test_unlisted_client_operations_have_no_caller() -> None:
    sources = [
        path
        for package in ("moonmind", "api_service")
        for path in (_ROOT / package).rglob("*.py")
    ]
    for name in _UNUSED_CLIENT_OPERATIONS:
        assert not [p for p in sources if f".{name}(" in p.read_text("utf-8")]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(_CLIENT_CALLS))
async def test_client_operation_succeeds_with_a_machine_token(pinned, name) -> None:
    async def catalog() -> dict:
        return {"data": []}

    gate = _PinnedGate(pinned)
    await _call(gate.client(machine=True, harness_catalog_reader=catalog), name)
    refused = [request for request in gate.requests if request[2] != 200]
    assert not refused
    if name == "list_harnesses":
        assert not gate.requests
    else:
        assert gate.requests


def _example_path(route) -> str:
    """Fill a route pattern's groups with one concrete, matching value."""

    path = route.pattern.pattern.removeprefix("^").removesuffix("$")
    path = re.sub(r"\(\?P<\w+>(?:\[\^/\]\+|\.\+)\)", "x", path)
    assert route.pattern.match(path), path
    return path


def test_forwarded_chat_routes_accept_a_machine_token(pinned) -> None:
    gate = _PinnedGate(pinned)
    headers = httpx.Headers({"Authorization": f"Bearer {gate.token(machine=True)}"})
    checked = 0
    for route in _PINNED_HTTP_ROUTES:
        if route.disposition != DISPOSITION_SERVED:
            continue
        for method in route.methods:
            match = classify_native_ui_http(method, _example_path(route))
            assert match is not None
            assert gate.admits(upstream_http_path(match, "conv"), headers), route.name
            checked += 1
    assert checked

    refused = set()
    for route in _WEBSOCKET_ROUTES:
        match = classify_native_ui_websocket(_example_path(route))
        assert match is not None
        if not gate.admits(
            upstream_websocket_path(match, "conv"), headers, "websocket"
        ):
            refused.add(route.name)
    # The router closes exactly these before it would contact Omnigent.
    assert refused == MACHINE_TOKEN_REFUSED_WEBSOCKETS


class _ServerContainer:
    """Run the catalog probe's real code against the pinned server package."""

    def __init__(self, home: Path) -> None:
        self._home = home
        self.argv: list[str] = []

    async def __call__(self, argv, **kwargs):
        self.argv = list(argv)
        assert argv[:3] == ["docker", "exec", "omnigent-1"]
        assert argv[3] == "/opt/venv/bin/python"
        completed = subprocess.run(
            [sys.executable, *argv[4:]],
            capture_output=True,
            timeout=kwargs["timeout_seconds"],
            cwd=self._home,
            env={
                **os.environ,
                "HOME": str(self._home),
                "PYTHONPATH": str(_PINNED),
            },
        )
        return completed.returncode, completed.stdout, completed.stderr


@pytest.mark.asyncio
async def test_catalog_is_the_same_with_either_token(
    pinned, tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    gate = _PinnedGate(
        pinned,
        responses={
            "/v1/harnesses": {
                "data": pinned.plugins.harness_catalog(),
                "setup_steps": {},
            },
            "/v1/hosts": {"hosts": [_HOST]},
        },
    )

    async def catalog() -> dict:
        return await upstream_probes.read_server_harness_catalog(
            container_name="omnigent-1", run_command=_ServerContainer(tmp_path)
        )

    clients = {
        "static": gate.client(machine=False),
        "machine": gate.client(machine=True, harness_catalog_reader=catalog),
    }
    rows = {name: await client.list_harnesses() for name, client in clients.items()}
    assert rows["static"] and rows["machine"] == rows["static"]

    digests = set()
    for client in clients.values():
        service = OmnigentHarnessCatalogService(
            client=client,
            repository=InMemoryHarnessCatalogRepository(),
            endpoint_ref="default",
            omnigent_build_digest="sha256:" + "1" * 64,
        )
        snapshot = (await service.synchronize()).snapshot
        digests.add(snapshot.sourceDigest)
    assert len(digests) == 1
    assert all(status == 200 for _method, _path, status in gate.requests)


@pytest.mark.asyncio
async def test_catalog_secrets_are_redacted_with_either_token(pinned) -> None:
    payload = {
        "data": [
            {
                "id": "x",
                "label": "X",
                "api_token": "synthetic-private-value",
                "capabilities": {"auth": "own-auth"},
            }
        ]
    }

    async def catalog() -> dict:
        return payload

    gate = _PinnedGate(pinned, responses={"/v1/harnesses": payload})
    static = await gate.client(machine=False).list_harnesses()
    machine = await gate.client(
        machine=True, harness_catalog_reader=catalog
    ).list_harnesses()
    assert static == machine
    assert static[0]["api_token"] == "[REDACTED]"
    assert static[0]["capabilities"]["auth"] == "own-auth"


@pytest.mark.asyncio
async def test_host_owner_check_is_the_same_with_either_token(pinned) -> None:
    for owner, accepted in ((_PRINCIPAL, True), ("someone-else", False)):
        gate = _PinnedGate(
            pinned,
            responses={f"/v1/hosts/{_HOST['host_id']}": {**_HOST, "owner": owner}},
        )
        for machine in (False, True):
            service = OmnigentHostRegistrationService(
                client=gate.client(machine=machine), expected_owner=_PRINCIPAL
            )
            waiting = service.wait_for_registration(
                correlation_name="mm-host",
                harness_id="codex-native",
                expected_host_id=_HOST["host_id"],
            )
            if accepted:
                assert (await waiting)["harnessReady"] is True
            else:
                with pytest.raises(HarnessPlatformError, match="owner mismatch"):
                    await waiting


@pytest.mark.asyncio
@pytest.mark.parametrize("single_user", [True, False])
async def test_machine_identity_is_never_an_administrator(pinned, single_user) -> None:
    # Omnigent refuses the grant to an administrator, so asking who the caller
    # is would add nothing, and the server would refuse the question.
    gate = _PinnedGate(
        pinned,
        responses={
            "/v1/info": {"session_process_home": True, "single_user": single_user}
        },
    )
    client = gate.client(machine=True)
    assert await client.supports_session_process_home() is single_user
    assert gate.requests == [("GET", "/v1/info", 200)]


@pytest.mark.asyncio
async def test_machine_catalog_without_a_reader_fails_without_a_request(pinned) -> None:
    gate = _PinnedGate(pinned)
    with pytest.raises(Exception, match="OMNIGENT_API_TOKEN"):
        await gate.client(machine=True).list_harnesses()
    assert not gate.requests


@pytest.mark.parametrize(
    "env,expected",
    [
        ({}, ""),
        ({"OMNIGENT_API_TOKEN": "static"}, ""),
        ({"OMNIGENT_MACHINE_SUB": " moonmind-service "}, "moonmind-service"),
        # An explicit token names the caller, whatever the bundled server has.
        ({"OMNIGENT_MACHINE_SUB": "svc", "OMNIGENT_API_TOKEN": "static"}, ""),
        ({"OMNIGENT_MACHINE_SUB": "svc", "OMNIGENT_API_TOKEN": " "}, "svc"),
    ],
)
def test_machine_principal_comes_from_configuration(env, expected) -> None:
    assert resolved_machine_principal(env=env) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,stdout,message",
    [
        (1, b"", "ImportError: gone"),
        (0, b"not json", "invalid"),
        (0, b"[]", "invalid"),
        (0, b'{"data": {}}', "invalid"),
    ],
)
async def test_catalog_probe_failure_is_typed(code, stdout, message) -> None:
    async def run(_argv, **_kwargs):
        return code, stdout, b"Traceback\nImportError: gone\n"

    with pytest.raises(HarnessPlatformError, match=message) as caught:
        await upstream_probes.read_server_harness_catalog(
            container_name="omnigent-1", run_command=run
        )
    assert caught.value.code == "OMNIGENT_HARNESS_CATALOG_UNAVAILABLE"


@pytest.mark.asyncio
async def test_catalog_probe_needs_one_running_server() -> None:
    async def run(*_args, **_kwargs):
        raise AssertionError("no container to run in")

    with pytest.raises(HarnessPlatformError, match="OMNIGENT_API_TOKEN"):
        await upstream_probes.read_server_harness_catalog(
            container_name=None, run_command=run
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("machine", [True, False])
async def test_production_catalog_uses_the_source_its_token_allows(
    pinned, monkeypatch, machine
) -> None:
    from moonmind.omnigent import production

    gate = _PinnedGate(pinned, responses={"/v1/harnesses": {"data": [{"id": "http"}]}})
    for name, value in {
        "MOONMIND_OMNIGENT_GENERIC_HOST_ENABLED": "true",
        "OMNIGENT_SERVER_URL": "http://omnigent.test",
        "MOONMIND_OMNIGENT_HOST_SERVER_URL": "http://omnigent.test",
        "MOONMIND_OMNIGENT_EXPECTED_HOST_OWNER": _PRINCIPAL,
    }.items():
        monkeypatch.setenv(name, value)
    if machine:
        monkeypatch.setenv("OMNIGENT_MACHINE_SUB", _PRINCIPAL)
        monkeypatch.delenv("OMNIGENT_API_TOKEN", raising=False)
    else:
        monkeypatch.delenv("OMNIGENT_MACHINE_SUB", raising=False)
        monkeypatch.setenv("OMNIGENT_API_TOKEN", gate.token(machine=False))

    async def container(_env):
        return "omnigent-1"

    async def catalog(*, container_name):
        assert container_name == "omnigent-1"
        return {"data": [{"id": "container"}]}

    monkeypatch.setattr(
        production,
        "resolve_deployed_server_build_digest",
        lambda: "sha256:" + "1" * 64,
    )
    monkeypatch.setattr(production, "running_server_container_id", container)
    monkeypatch.setattr(production, "read_server_harness_catalog", catalog)
    async with httpx.AsyncClient(transport=httpx.MockTransport(gate)) as pooled:
        monkeypatch.setattr(
            production,
            "omnigent_transport_pool",
            lambda: SimpleNamespace(client=lambda: pooled),
        )
        services = production.build_generic_omnigent_execution_services(
            session_factory=lambda: None, artifact_gateway=object(), run_store=object()
        )
        rows = await services.catalog_service._client.list_harnesses()
    assert rows == [{"id": "container" if machine else "http"}]
    assert gate.requests == ([] if machine else [("GET", "/v1/harnesses", 200)])


@pytest.mark.asyncio
async def test_process_home_refusal_names_the_machine_principal(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from api_service.services import omnigent_execution_plan_service as plans
    from moonmind.omnigent.harness_platform.materializers import (
        ProviderConfigurationHandoffUnavailable,
    )
    from moonmind.provider_profiles import claude_configuration

    monkeypatch.setattr(
        claude_configuration, "process_home_configuration", lambda _config: {"x": 1}
    )
    monkeypatch.setattr(
        OmnigentHttpClient,
        "_request",
        AsyncMock(return_value={"session_process_home": True, "single_user": False}),
    )
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "http://omnigent.test")
    monkeypatch.setenv("OMNIGENT_MACHINE_SUB", _PRINCIPAL)
    monkeypatch.delenv("OMNIGENT_API_TOKEN", raising=False)
    with pytest.raises(ProviderConfigurationHandoffUnavailable, match=_PRINCIPAL):
        await plans._require_process_home_server(
            {"primary-model": SimpleNamespace(claudeConfiguration={"a": 1})}
        )
