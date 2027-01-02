"""Two synthetic browser owners exercise the staged bridge; never enables login."""

import httpx
import pytest

from api_service.services.omnigent_session_bridge import SessionBridge, SessionIdentity
from moonmind.security.operator_admission import OperatorAdmissionError


@pytest.mark.asyncio
async def test_two_owner_sessions_and_no_cookie_jar_leak():
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path == "/auth/login":
            return httpx.Response(
                200,
                json={"token": "must-not-expose"},
                headers={
                    "set-cookie": "test_session=first; HttpOnly; Path=/; SameSite=Lax",
                },
            )
        token = request.headers.get("cookie")
        if token == "test_session=first":
            return httpx.Response(
                200, json={"id": "a", "created_at": 1, "is_admin": True}
            )
        if token == "test_session=second":
            return httpx.Response(
                200, json={"id": "b", "created_at": 2, "is_admin": False}
            )
        return httpx.Response(401)

    bridge = SessionBridge(
        "http://omnigent:8000", "test_session", transport=httpx.MockTransport(handler)
    )
    cookie = await bridge.login("alice", "password")
    assert cookie.startswith("test_session=first;")
    assert "must-not-expose" not in cookie
    assert await bridge.identity("first") == SessionIdentity("a", 1, True)
    assert await bridge.identity("second") == SessionIdentity("b", 2, False)
    with pytest.raises(OperatorAdmissionError) as exc:
        await bridge.identity(None)
    assert exc.value.http_status == 401
    assert all("authorization" not in r.headers for r in seen)
    assert seen[0].headers.get("cookie") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, payload, expected",
    [
        (401, {}, 401),
        (503, {}, 503),
        (302, {}, 503),
        (200, {"id": "a", "created_at": 1, "is_admin": "true"}, 503),
        (200, {"id": "a", "created_at": True, "is_admin": True}, 503),
    ],
)
async def test_identity_rejects_untrusted_or_unavailable_upstream(
    status, payload, expected
):
    bridge = SessionBridge(
        "http://omnigent:8000",
        "test_session",
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                status, json=payload, headers={"location": "http://external.example"}
            )
        ),
    )
    with pytest.raises(OperatorAdmissionError) as exc:
        await bridge.identity("test")
    assert exc.value.http_status == expected


@pytest.mark.asyncio
async def test_reject_cookie_injection_and_token_only_login():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"token": "not-a-session-cookie"})

    bridge = SessionBridge(
        "http://omnigent:8000", "test_session", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(OperatorAdmissionError):
        await bridge.identity("abc; other=leak")
    assert not seen
    with pytest.raises(OperatorAdmissionError) as exc:
        await bridge.login("alice", "secret")
    assert exc.value.http_status == 503


@pytest.mark.asyncio
async def test_accidental_live_toggle_cannot_return_shared_operator(monkeypatch):
    from fastapi import HTTPException, Request

    from api_service import operator_admission
    from moonmind.security import operator_admission as security

    monkeypatch.setattr(security, "SIGN_IN_AVAILABLE", True)
    monkeypatch.setenv("OMNIGENT_AUTH_ENABLED", "1")
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(b"host", b"localhost")],
            "client": ("127.0.0.1", 1234),
        }
    )
    with pytest.raises(HTTPException) as exc:
        await operator_admission.require_operator(request)
    assert exc.value.status_code == 503
