"""How MoonMind gets, renews and provisions its Omnigent machine identity."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import stat
import subprocess
import threading
from pathlib import Path
from urllib.parse import parse_qs

import aiohttp
import httpx
import pytest
import yaml
from aiohttp import web
from aiohttp.test_utils import TestServer

from moonmind.omnigent import machine_client, machine_client_init
from moonmind.omnigent.machine_client import (
    OmnigentMachineToken,
    OmnigentMachineTokenError,
    bearer_token,
)
from moonmind.omnigent.settings import (
    resolved_api_token,
    resolved_expected_host_owner,
    resolved_host_runner_token,
)
from moonmind.workflows.adapters.omnigent_client import (
    OmnigentClientError,
    OmnigentHttpClient,
)

ROOT = Path(__file__).resolve().parents[3]
PRINCIPAL = "moonmind-service"
SERVER = "http://omnigent.test"
COOKIE_KEY = "ab" * 32
INIT = "omnigent-machine-client-init"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Omnigent:
    """A server that issues numbered tokens and accepts the ones still valid."""

    def __init__(self, clock: Clock, *, lifetime: float = 3600) -> None:
        self.clock = clock
        self.lifetime = lifetime
        self.grants: list[dict[str, list[str]]] = []
        self.issued: dict[str, float] = {}
        self.requests: list[tuple[str, str, bytes]] = []
        self.refusal: tuple[int, dict] | None = None
        self.down = False
        self.revoked: set[str] = set()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.release.set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        if request.url.path == "/oauth/token":
            self.grants.append(parse_qs(request.content.decode()))
            self.entered.set()
            assert self.release.wait(5)
            if self.refusal:
                return httpx.Response(self.refusal[0], json=self.refusal[1])
            value = f"issued-value-{len(self.grants)}"
            self.issued[value] = self.clock() + self.lifetime
            return httpx.Response(
                200, json={"access_token": value, "expires_in": self.lifetime}
            )
        value = request.headers.get("authorization", "").removeprefix("Bearer ")
        self.requests.append((request.method, value, request.content))
        if value in self.revoked or self.issued.get(value, 0) <= self.clock():
            return httpx.Response(401, json={"detail": f"unknown {value}"})
        if request.url.path.endswith("/stream"):
            return httpx.Response(200, text='data: {"type": "ready"}\n\n')
        return httpx.Response(200, json={"ok": True})


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def server(clock) -> Omnigent:
    return Omnigent(clock)


@pytest.fixture
def source(tmp_path, clock, server) -> OmnigentMachineToken:
    secret = tmp_path / "secret"
    secret.write_text("the-machine-secret\n")
    return OmnigentMachineToken(
        server_url=SERVER,
        principal=PRINCIPAL,
        secret_file=secret,
        transport=httpx.MockTransport(server),
        clock=clock,
    )


def client_for(source, server, **options) -> OmnigentHttpClient:
    return OmnigentHttpClient(
        base_url=SERVER,
        api_token=source,
        transport=httpx.MockTransport(server),
        **options,
    )


@pytest.mark.asyncio
async def test_concurrent_clients_share_one_grant(source, server) -> None:
    server.release.clear()
    calls = [
        asyncio.create_task(client_for(source, server).get_session("s"))
        for _ in range(8)
    ]
    await asyncio.to_thread(server.entered.wait, 5)
    server.release.set()
    await asyncio.gather(*calls)
    assert server.grants == [
        {
            "grant_type": ["client_credentials"],
            "client_id": ["moonmind"],
            "client_secret": ["the-machine-secret"],
        }
    ]
    assert {value for _method, value, _body in server.requests} == {"issued-value-1"}


@pytest.mark.asyncio
async def test_a_cancelled_caller_does_not_cancel_the_shared_grant(
    source, server
) -> None:
    server.release.clear()
    cancelled = asyncio.create_task(source.current())
    waiting = asyncio.create_task(source.current())
    await asyncio.to_thread(server.entered.wait, 5)
    cancelled.cancel()
    await asyncio.sleep(0)
    server.release.set()
    assert await waiting == "issued-value-1"
    assert len(server.grants) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lifetime", "still_fresh", "renewed"), [(3600, 3299, 3301), (20, 9, 11)]
)
async def test_one_client_renews_before_expiry(
    source, server, clock, lifetime, still_fresh, renewed
) -> None:
    server.lifetime = lifetime
    client = client_for(source, server)
    started = clock.now
    for elapsed in (0, still_fresh, renewed):
        clock.now = started + elapsed
        await client.get_session("s")
    assert [value for _method, value, _body in server.requests] == [
        "issued-value-1",
        "issued-value-1",
        "issued-value-2",
    ]


@pytest.mark.asyncio
async def test_a_failed_early_renewal_keeps_the_token_until_it_expires(
    source, server, clock
) -> None:
    await source.current()
    clock.now += 3400
    server.refusal = (503, {})
    assert await source.current() == "issued-value-1"
    clock.now += 201
    with pytest.raises(OmnigentMachineTokenError, match="HTTP 503"):
        await source.current()
    server.refusal = None
    clock.now += 11
    assert (await source.current()).startswith("issued-value-")


@pytest.mark.asyncio
async def test_a_refused_token_is_replaced_and_the_request_resent_once(
    source, server, clock
) -> None:
    client = client_for(source, server)
    await source.current()
    clock.now += 60
    server.revoked.add("issued-value-1")
    assert await client.create_session({"title": "kept"}) == {"ok": True}
    assert [(method, value) for method, value, _body in server.requests] == [
        ("POST", "issued-value-1"),
        ("POST", "issued-value-2"),
    ]
    assert [json.loads(body) for *_rest, body in server.requests] == [
        {"title": "kept"}
    ] * 2


@pytest.mark.asyncio
async def test_a_refusal_a_new_token_cannot_fix_costs_no_extra_grants(
    source, server, clock
) -> None:
    """Omnigent allows ten grants a minute, so a loop would hide the cause."""

    client = client_for(source, server)
    await source.current()
    clock.now += 60
    server.revoked.update(f"issued-value-{n}" for n in range(1, 10))
    for _ in range(5):
        with pytest.raises(OmnigentClientError) as refused:
            await client.get_session("s")
        assert refused.value.status_code == 401
    assert len(server.grants) == 2


@pytest.mark.asyncio
async def test_an_event_stream_reconnects_with_a_new_token(
    source, server, clock
) -> None:
    client = client_for(source, server)
    for _ in range(2):
        assert [event async for event in client.stream_events("s")] == [
            {"type": "ready"}
        ]
        clock.now += 3601
    assert [value for _method, value, _body in server.requests] == [
        "issued-value-1",
        "issued-value-2",
    ]


@pytest.mark.asyncio
async def test_a_server_restart_during_renewal_is_waited_out(
    source, server, monkeypatch
) -> None:
    from moonmind.workflows.adapters import omnigent_client

    monkeypatch.setattr(omnigent_client, "_CONNECT_OUTAGE_RETRY_INTERVAL_SECONDS", 0.05)
    server.down = True
    client = client_for(source, server, connect_outage_grace_seconds=10)
    call = asyncio.create_task(client.get_session("s"))
    await asyncio.sleep(0.2)
    assert not call.done()
    server.down = False
    assert await call == {"ok": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "error", "named"),
    [
        # An administrator at startup, then one promoted later.
        (400, "unsupported_grant_type", "administrator"),
        (400, "unauthorized_client", "administrator"),
        (401, "invalid_client", "cookie secret"),
        (429, "slow_down", "too many"),
    ],
)
async def test_a_refused_grant_names_its_cause_without_the_secret(
    source, server, caplog, status, error, named
) -> None:
    server.refusal = (status, {"error": error, "error_description": "secret-echo"})
    client = client_for(source, server)
    for _ in range(3):
        with pytest.raises(OmnigentClientError) as refused:
            await client.list_agents()
        assert named in str(refused.value)
        assert PRINCIPAL in str(refused.value)
        assert refused.value.failure_class == "integration_error"
    assert named in caplog.text
    for text in (caplog.text, str(refused.value), str(refused.value.diagnostics())):
        assert "secret-echo" not in text
        assert "the-machine-secret" not in text
    assert len(server.grants) == 1
    assert server.requests == []


@pytest.mark.asyncio
async def test_a_missing_secret_is_named(tmp_path, server) -> None:
    source = OmnigentMachineToken(
        server_url=SERVER,
        principal=PRINCIPAL,
        secret_file=tmp_path / "absent",
        transport=httpx.MockTransport(server),
    )
    with pytest.raises(OmnigentMachineTokenError, match="omnigent-machine-client-init"):
        await source.current()
    assert server.grants == []


@pytest.mark.asyncio
async def test_a_renewed_token_is_redacted_from_server_errors(
    source, server, clock
) -> None:
    client = client_for(source, server)
    await client.get_session("s")
    clock.now += 3601
    server.revoked.add("issued-value-2")
    with pytest.raises(OmnigentClientError) as refused:
        await client.get_session("s")
    assert "issued-value-2" not in json.dumps(refused.value.diagnostics())
    assert "[REDACTED]" in json.dumps(refused.value.diagnostics())


# -- settings ---------------------------------------------------------------


@pytest.fixture
def workdir(tmp_path, monkeypatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.asyncio
async def test_an_explicit_token_wins_and_asks_for_no_grant(workdir) -> None:
    env = {
        "OMNIGENT_SERVER_URL": SERVER,
        "OMNIGENT_MACHINE_SUB": PRINCIPAL,
        "OMNIGENT_API_TOKEN": " static ",
        "MOONMIND_OMNIGENT_EXPECTED_HOST_OWNER": "someone",
    }
    assert resolved_api_token(env=env) == "static"
    assert await bearer_token(resolved_api_token(env=env)) == "static"
    assert resolved_host_runner_token(env=env) == ""
    assert resolved_expected_host_owner(env=env) == "someone"


def test_the_machine_identity_supplies_every_credential_and_the_owner() -> None:
    env = {
        "OMNIGENT_SERVER_URL": SERVER,
        "OMNIGENT_MACHINE_SUB": PRINCIPAL,
        "OMNIGENT_AUTH_ENABLED": "1",
        # Every .env copied from the template carries this value.
        "MOONMIND_OMNIGENT_EXPECTED_HOST_OWNER": "local",
    }
    token = resolved_api_token(env=env)
    assert isinstance(token, OmnigentMachineToken)
    # One source per process, or each request would cost a grant.
    assert resolved_api_token(env=dict(env)) is token
    assert resolved_host_runner_token(env=env) is token
    assert resolved_expected_host_owner(env=env) == PRINCIPAL
    env["OMNIGENT_HOST_RUNNER_TOKEN"] = "explicit-host"
    assert resolved_host_runner_token(env=env) == "explicit-host"


@pytest.mark.parametrize(
    "auth",
    [
        {"OMNIGENT_AUTH_ENABLED": "0"},
        {"OMNIGENT_AUTH_ENABLED": ""},
        {"OMNIGENT_AUTH_ENABLED": "1", "OMNIGENT_AUTH_PROVIDER": "header"},
        {"OMNIGENT_AUTH_ENABLED": "1", "OMNIGENT_OIDC_ISSUER": "https://idp.test"},
    ],
)
def test_without_omnigent_accounts_nothing_changes(auth) -> None:
    env = {
        "OMNIGENT_SERVER_URL": SERVER,
        "OMNIGENT_MACHINE_SUB": PRINCIPAL,
        "MOONMIND_OMNIGENT_EXPECTED_HOST_OWNER": "local",
        **auth,
    }
    assert resolved_api_token(env=env) == ""
    assert resolved_host_runner_token(env=env) == ""
    assert resolved_expected_host_owner(env=env) == "local"


# -- callers with their own transport ---------------------------------------


@pytest.mark.asyncio
async def test_the_chat_facade_and_relay_replace_a_refused_token(
    source, server, clock, monkeypatch
) -> None:
    from api_service.api.routers import omnigent_bridge

    actions: list[tuple[str, str]] = []

    async def act(request: web.Request) -> web.StreamResponse:
        value = request.headers["Authorization"].removeprefix("Bearer ")
        upgrade = "Upgrade" in request.headers
        if value in server.revoked:
            return web.Response(status=403 if upgrade else 401)
        actions.append((value, (await request.read()).decode()))
        if not upgrade:
            return web.json_response({})
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        await socket.send_str("ready")
        return socket

    application = web.Application()
    application.router.add_route("*", "/act", act)
    monkeypatch.setattr(omnigent_bridge, "resolved_api_token", lambda: source)
    async with TestServer(application) as upstream:
        url = str(upstream.make_url("/act"))
        await source.current()
        clock.now += 60
        server.revoked.add("issued-value-1")
        async with omnigent_bridge._authenticated_upstream(
            lambda client: client.post(url, data=b"once")
        ) as answer:
            assert answer.status == 200
        clock.now += 60
        server.revoked.add("issued-value-2")
        async with omnigent_bridge._authenticated_upstream(
            lambda client: client.ws_connect(url)
        ) as socket:
            assert await socket.receive_str() == "ready"
        # A refusal a new token cannot fix is reported, not repeated.
        server.revoked.add("issued-value-3")
        with pytest.raises(aiohttp.WSServerHandshakeError):
            async with omnigent_bridge._authenticated_upstream(
                lambda client: client.ws_connect(url)
            ):
                pass
    assert actions == [("issued-value-2", "once"), ("issued-value-3", "")]
    assert len(server.grants) == 3


@pytest.mark.asyncio
async def test_native_ui_assets_use_the_machine_token(source, server) -> None:
    from api_service.api.routers.omnigent_native_ui import NativeUiUpstream

    upstream = NativeUiUpstream(
        base_url=SERVER, api_token=source, transport=httpx.MockTransport(server)
    )
    assert (await upstream.fetch("/assets/app.js")).status_code == 200
    assert server.requests == [("GET", "issued-value-1", b"")]


# -- provisioning -----------------------------------------------------------


class Stack:
    """The two volumes the one-shot step connects."""

    def __init__(self, root: Path) -> None:
        self.secret = root / "var/secrets/omnigent-machine-client-secret"
        self.data = root / "data"
        self.cookie = self.data / "artifacts/accounts-cookie-secret"
        self.handoff = self.data / "moonmind/machine-client.env"
        self.secret.parent.mkdir(parents=True)
        self.data.mkdir()

    def provision(self, **env: str) -> None:
        machine_client_init.provision(
            {
                "OMNIGENT_AUTH_ENABLED": "1",
                "OMNIGENT_MACHINE_SUB": PRINCIPAL,
                "ARTIFACT_DIR": str(self.cookie.parent),
                **env,
            },
            secret_file=self.secret,
            handoff_file=self.handoff,
        )

    def expected_digest(self, cookie_key: str) -> str:
        secret = self.secret.read_text().strip().encode()
        return hmac.new(bytes.fromhex(cookie_key), secret, hashlib.sha256).hexdigest()


@pytest.fixture
def stack(tmp_path) -> Stack:
    return Stack(tmp_path)


def test_the_secret_is_created_once_and_omnigent_gets_only_its_digest(stack) -> None:
    stack.provision()
    secret, cookie = stack.secret.read_text(), stack.cookie.read_text().strip()
    assert len(secret.strip()) >= 43
    assert len(bytes.fromhex(cookie)) == 32
    handed_over = stack.handoff.read_text()
    assert stack.expected_digest(cookie) in handed_over
    assert not [
        path
        for path in stack.data.rglob("*")
        if path.is_file() and secret.strip() in path.read_text()
    ]
    for path in (stack.secret, stack.cookie, stack.handoff):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    stack.provision()
    assert stack.secret.read_text() == secret
    assert stack.cookie.read_text().strip() == cookie
    assert stack.handoff.read_text() == handed_over


def test_concurrent_first_runs_agree_on_one_secret(stack) -> None:
    runs = [threading.Thread(target=stack.provision) for _ in range(8)]
    for run in runs:
        run.start()
    for run in runs:
        run.join()
    assert (
        stack.expected_digest(stack.cookie.read_text().strip())
        in stack.handoff.read_text()
    )


def test_a_cookie_secret_omnigent_already_uses_is_kept(stack) -> None:
    """It signs every session and every token an accounts install has issued."""

    stack.cookie.parent.mkdir()
    stack.cookie.write_text(COOKIE_KEY + "\n")
    stack.provision()
    assert stack.cookie.read_text() == COOKIE_KEY + "\n"
    assert stack.expected_digest(COOKIE_KEY) in stack.handoff.read_text()


def test_an_operator_cookie_secret_wins(stack) -> None:
    stack.provision(OMNIGENT_ACCOUNTS_COOKIE_SECRET=COOKIE_KEY)
    assert stack.expected_digest(COOKIE_KEY) in stack.handoff.read_text()
    assert not stack.cookie.exists()


@pytest.mark.parametrize(
    "inactive",
    [
        {"OMNIGENT_MACHINE_SUB": ""},
        {"OMNIGENT_AUTH_ENABLED": "0"},
        # A machine client the operator set up for their own scripts.
        {"OMNIGENT_MACHINE_CLIENT_SECRET_HASH": "0" * 64},
    ],
)
def test_an_inactive_identity_leaves_omnigent_alone(stack, inactive) -> None:
    stack.provision(**inactive)
    assert not stack.secret.exists()
    assert list(stack.data.rglob("*")) == []

    stack.provision()
    stack.provision(**inactive)
    assert not stack.handoff.exists()


def test_the_step_reports_no_secret_material(stack, monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        machine_client, "machine_client_secret_file", lambda: stack.secret
    )
    monkeypatch.setattr(machine_client_init, "HANDOFF_FILE", stack.handoff)
    for name, value in {
        "OMNIGENT_AUTH_ENABLED": "1",
        "OMNIGENT_MACHINE_SUB": PRINCIPAL,
        "ARTIFACT_DIR": str(stack.cookie.parent),
    }.items():
        monkeypatch.setenv(name, value)
    for name in (
        "OMNIGENT_AUTH_PROVIDER",
        "OMNIGENT_OIDC_ISSUER",
        "OMNIGENT_ACCOUNTS_COOKIE_SECRET",
        "OMNIGENT_MACHINE_CLIENT_ID",
        "OMNIGENT_MACHINE_CLIENT_SECRET_HASH",
    ):
        monkeypatch.delenv(name, raising=False)
    machine_client_init.main()
    output = "".join(capsys.readouterr())
    assert PRINCIPAL in output
    cookie = stack.cookie.read_text().strip()
    for value in (
        stack.secret.read_text().strip(),
        cookie,
        stack.expected_digest(cookie),
    ):
        assert value not in output


# -- Compose ----------------------------------------------------------------


@pytest.fixture
def compose() -> dict:
    return yaml.safe_load((ROOT / "docker-compose.yaml").read_text())["services"]


def start_omnigent(compose, tmp_path, handoff: Path, **env: str) -> dict[str, str]:
    """Run the real start command with the image's entrypoint replaced."""

    entrypoint = tmp_path / "entrypoint.py"
    entrypoint.write_text("import json, os; print(json.dumps(dict(os.environ)))")
    command = [
        part.replace("$$", "$")
        .replace(str(machine_client_init.HANDOFF_FILE), str(handoff))
        .replace("/app/entrypoint.py", str(entrypoint))
        for part in compose["omnigent"]["command"]
    ]
    result = subprocess.run(
        command,
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", **env},
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def test_omnigent_starts_with_the_handed_over_client(compose, tmp_path, stack) -> None:
    stack.provision()
    started = start_omnigent(compose, tmp_path, stack.handoff)
    assert started["OMNIGENT_MACHINE_CLIENT_ID"] == "moonmind"
    assert started["OMNIGENT_MACHINE_SUB"] == PRINCIPAL
    assert started["OMNIGENT_MACHINE_CLIENT_SECRET_HASH"] == stack.expected_digest(
        stack.cookie.read_text().strip()
    )


def test_omnigent_starts_unchanged_without_a_machine_identity(
    compose, tmp_path, stack
) -> None:
    started = start_omnigent(compose, tmp_path, stack.handoff)
    assert not [name for name in started if name.startswith("OMNIGENT_MACHINE_")]


def test_compose_keeps_the_secret_from_omnigent_and_the_identity_off(compose) -> None:
    init = compose[INIT]
    mounted = {
        name: [str(volume) for volume in compose[name].get("volumes", [])]
        for name in ("omnigent", "omnigent-agent-init", INIT)
    }
    assert "moonmind_secrets:/app/var/secrets" in mounted[INIT]
    assert "omnigent-data:/data" in mounted[INIT]
    for name in ("omnigent", "omnigent-agent-init"):
        assert not [v for v in mounted[name] if "moonmind_secrets" in v]
    assert init["restart"] == "no"
    assert compose["omnigent"]["depends_on"][INIT] == {
        "condition": "service_completed_successfully"
    }
    # Every process that calls Omnigent, or decides who it calls as, agrees.
    callers = [
        name
        for name, service in compose.items()
        if any("OMNIGENT_SERVER_URL=" in str(e) for e in service.get("environment", []))
    ]
    assert len(callers) == 4
    for name in (*callers, INIT):
        environment = compose[name]["environment"]
        assert "OMNIGENT_MACHINE_SUB=${OMNIGENT_MACHINE_SUB:-}" in environment
        assert "OMNIGENT_AUTH_ENABLED=${OMNIGENT_AUTH_ENABLED:-0}" in environment
        assert "OMNIGENT_AUTH_PROVIDER=${OMNIGENT_AUTH_PROVIDER:-}" in environment
    # The digest must not reach `docker inspect` or rendered Compose output.
    assert "MACHINE_CLIENT_SECRET_HASH=" not in json.dumps(compose)
