
import asyncio
import json
import time

import httpx
import pytest
from cryptography.fernet import Fernet
from unittest.mock import AsyncMock
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api_service.api.routers.proxy import router
from api_service.db.base import get_async_session
from moonmind.security.acting_owner import current_owner_id
from moonmind.security.resource_owner import OPERATOR_OWNER_ID

app = FastAPI()
app.include_router(router, prefix="/api/v1")

mock_db_session = AsyncMock()
app.dependency_overrides[get_async_session] = lambda: mock_db_session

client = TestClient(app)

@pytest.fixture
def mock_encryption(monkeypatch):
    """Bypass decryption to just return a dict payload for testing."""
    async def fake_decode(token: str):
        if token == "valid-token":
            return {
                "provider": "anthropic",
                "secret_refs": {"anthropic_api_key": "db://anthropic"},
                "exp": 9999999999
            }
        elif token == "valid-openai":
            return {
                "provider": "openai",
                "secret_refs": {"openai_api_key": "db://openai"},
                "exp": 9999999999
            }
        from fastapi import HTTPException
        raise HTTPException(status_code=401, detail="Invalid or expired proxy token")
        
    monkeypatch.setattr("api_service.api.routers.proxy._verify_and_decode_proxy_token", fake_decode)
    return fake_decode

@pytest.fixture
def mock_resolver(monkeypatch):
    async def fake_resolve(provider, refs, db):
        if provider == "anthropic":
            return "sk-ant-12345"
        elif provider == "openai":
            return "sk-opn-12345"
        raise ValueError("Resolution failed")
        
    monkeypatch.setattr("api_service.api.routers.proxy._resolve_provider_key", fake_resolve)
    return fake_resolve

@pytest.mark.parametrize("owner_id", ["6f1d8f7e-3c0e-4a53-9a51-0b9a3c1c7a11", None])
def test_proxy_resolves_the_secret_of_the_owner_in_the_token(
    monkeypatch, mock_httpx, owner_id
):
    seen = []

    async def decode(_token):
        return {"provider": "anthropic", "secret_refs": {}, "owner_id": owner_id}

    async def resolve(_provider, _refs, _db):
        seen.append(await current_owner_id())
        return "sk-ant-12345"

    monkeypatch.setattr(
        "api_service.api.routers.proxy._verify_and_decode_proxy_token", decode
    )
    monkeypatch.setattr("api_service.api.routers.proxy._resolve_provider_key", resolve)
    response = client.post(
        "/api/v1/proxy/anthropic/v1/messages",
        headers={"Authorization": "Bearer run-token"},
        json={},
    )
    assert response.status_code == 200
    # A token minted before runs had owners is the operator's.
    assert seen == [owner_id or OPERATOR_OWNER_ID]


def _route_upstream(monkeypatch, handler):
    """Send the proxy's outbound calls to an in-process upstream handler."""
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        "api_service.api.routers.proxy.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )


@pytest.fixture
def mock_httpx(monkeypatch):
    """Answer every proxied call with a fixed JSON body; return the requests seen."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json", "x-custom": "test"},
            content=b'{"success": true}',
        )

    _route_upstream(monkeypatch, handler)
    return captured

def test_proxy_missing_auth():
    resp = client.post("/api/v1/proxy/anthropic/v1/messages", json={})
    assert resp.status_code == 401
    assert "Missing proxy credential header" in resp.json()["detail"]

def test_proxy_invalid_token(mock_encryption):
    resp = client.post(
        "/api/v1/proxy/anthropic/v1/messages", 
        headers={"Authorization": "Bearer bad-token"}
    )
    assert resp.status_code == 401
    
def test_proxy_expired_token(mock_encryption):
    resp = client.post(
        "/api/v1/proxy/anthropic/v1/messages", 
        headers={"Authorization": "Bearer expired"}
    )
    assert resp.status_code == 401

def test_proxy_mismatch_provider(mock_encryption):
    resp = client.post(
        "/api/v1/proxy/openai/v1/chat/completions", 
        headers={"Authorization": "Bearer valid-token"} # This token has provider="anthropic"
    )
    assert resp.status_code == 403
    assert "provider mismatch" in resp.json()["detail"].lower()

@pytest.mark.asyncio
def test_proxy_success_anthropic(mock_encryption, mock_resolver, mock_httpx):
    resp = client.post(
        "/api/v1/proxy/anthropic/v1/messages", 
        headers={"Authorization": "Bearer valid-token", "x-my-header": "value"}
    )
    assert resp.status_code == 200
    assert resp.headers.get("x-custom") == "test"
    
@pytest.mark.asyncio
def test_proxy_success_openai(mock_encryption, mock_resolver, mock_httpx):
    resp = client.post(
        "/api/v1/proxy/openai/v1/chat/completions", 
        headers={"Authorization": "Bearer valid-openai"}
    )
    assert resp.status_code == 200


def test_proxy_keeps_ingress_and_browser_credentials_out_of_upstream(
    monkeypatch, mock_encryption, mock_resolver, mock_httpx
):
    monkeypatch.setenv("MOONMIND_PROXY_IDENTITY_HEADER", "X-Operator-Proof")
    response = client.post(
        "/api/v1/proxy/anthropic/v1/messages",
        headers={
            "Authorization": "Bearer valid-token",
            "Cookie": "ingress=session",
            "X-Moonmind-User": "ingress-assertion",
            "X-Operator-Proof": "configured-assertion",
            "X-Request-Id": "retained",
        },
    )
    assert response.status_code == 200
    upstream = {k.lower(): v for k, v in mock_httpx[-1].headers.items()}
    assert "cookie" not in upstream
    assert "authorization" not in upstream
    assert "x-moonmind-user" not in upstream
    assert "x-operator-proof" not in upstream
    assert upstream["x-api-key"] == "sk-ant-12345"
    assert upstream["x-request-id"] == "retained"


@pytest.fixture
def real_proxy_key(monkeypatch):
    """Decode proxy tokens with a real Fernet key instead of a stubbed decoder."""
    key = Fernet.generate_key().decode("utf-8")
    monkeypatch.setattr("api_service.api.routers.proxy.get_encryption_key", lambda: key)
    return Fernet(key.encode("utf-8"))


def _mint(fernet: Fernet, payload: dict) -> str:
    return "mm-proxy-token:" + fernet.encrypt(json.dumps(payload).encode("utf-8")).decode("utf-8")


@pytest.mark.parametrize(
    "exp_field",
    [
        pytest.param({}, id="missing-exp"),
        pytest.param({"exp": None}, id="null-exp"),
        pytest.param({"exp": "9999999999"}, id="string-exp"),
        pytest.param({"exp": 1}, id="past-exp"),
    ],
)
def test_proxy_rejects_real_token_without_valid_exp(real_proxy_key, exp_field):
    token = _mint(
        real_proxy_key,
        {"provider": "anthropic", "secret_refs": {"anthropic_api_key": "db://a"}, **exp_field},
    )
    resp = client.post(
        "/api/v1/proxy/anthropic/v1/messages",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 401


def test_proxy_accepts_real_token_with_future_exp(real_proxy_key):
    token = _mint(
        real_proxy_key,
        {"provider": "anthropic", "secret_refs": {}, "exp": time.time() + 600},
    )
    # A valid token gets past authentication; the provider check runs next.
    resp = client.post(
        "/api/v1/proxy/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_proxy_streams_chunked_upstream_without_buffering(
    monkeypatch, mock_encryption, mock_resolver
):
    client_has_first_chunk = asyncio.Event()
    upstream_done = False

    class ProgressiveUpstream(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal upstream_done
            yield b"event: delta\ndata: one\n\n"
            # The upstream only finishes once the caller holds the first
            # chunk, so a proxy that buffers the whole body times out here.
            await asyncio.wait_for(client_has_first_chunk.wait(), timeout=2)
            yield b"event: delta\ndata: two\n\n"
            upstream_done = True

    _route_upstream(
        monkeypatch,
        lambda request: httpx.Response(
            200,
            headers={"content-type": "text/event-stream", "transfer-encoding": "chunked"},
            stream=ProgressiveUpstream(),
        ),
    )

    start: dict = {}
    chunks: list[bytes] = []
    upstream_done_at_first_chunk: list[bool] = []
    request_delivered = False
    finished = asyncio.Event()

    async def receive():
        nonlocal request_delivered
        if not request_delivered:
            request_delivered = True
            return {"type": "http.request", "body": b"{}", "more_body": False}
        await finished.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            start.update(message)
        elif message["type"] == "http.response.body" and message.get("body"):
            if not chunks:
                upstream_done_at_first_chunk.append(upstream_done)
            chunks.append(message["body"])
            client_has_first_chunk.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/v1/proxy/anthropic/v1/messages",
        "raw_path": b"/api/v1/proxy/anthropic/v1/messages",
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"host", b"testserver"),
            (b"authorization", b"Bearer valid-token"),
            (b"content-type", b"application/json"),
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }
    try:
        await asyncio.wait_for(app(scope, receive, send), timeout=10)
    finally:
        finished.set()

    assert start["status"] == 200
    headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    assert headers["content-type"].startswith("text/event-stream")
    assert upstream_done_at_first_chunk == [False]
    assert b"".join(chunks) == b"event: delta\ndata: one\n\nevent: delta\ndata: two\n\n"
    assert upstream_done
