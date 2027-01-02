"""Synthetic HTTP/browser rehearsal; production admission stays disabled."""

import httpx
import pytest
from fastapi import FastAPI

from api_service.api.routers.omnigent_sign_in import build_sign_in_router
from api_service.services.omnigent_session_bridge import SessionBridge


@pytest.mark.asyncio
async def test_disabled_route_and_denied_transport_never_forward_credentials():
    calls = []

    async def transport(request):
        calls.append(request)
        raise AssertionError("must not reach upstream")

    bridge = SessionBridge(
        "http://omnigent:8000", "test_session", transport=httpx.MockTransport(transport)
    )
    app = FastAPI()
    app.include_router(build_sign_in_router(ready=lambda: False, bridge=lambda: bridge))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        assert (await client.get("/auth/sign-in")).status_code == 503
        assert (
            await client.post(
                "/api/v1/auth/login", data={"username": "a", "password": "b"}
            )
        ).status_code == 503
    assert not calls

    app = FastAPI()
    app.include_router(build_sign_in_router(ready=lambda: True, bridge=lambda: bridge))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        response = await client.post(
            "/api/v1/auth/login",
            headers={"Origin": "https://evil.example"},
            data={"username": "a", "password": "b"},
        )
        assert response.status_code == 403
        response = await client.post(
            "/api/v1/auth/login",
            headers={"Authorization": "Bearer rejected"},
            data={"username": "a", "password": "b"},
        )
        assert response.status_code == 401
    assert not calls


@pytest.mark.asyncio
async def test_two_browser_sessions_only_relay_cookie_and_do_not_share_identity():
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/auth/login":
            import json

            who = json.loads(request.content)["username"]
            return httpx.Response(
                200,
                json={"token": "forbidden"},
                headers={
                    "Set-Cookie": f"test_session={who}; Path=/; HttpOnly; SameSite=Lax"
                },
            )
        if request.url.path == "/auth/me":
            cookie = request.headers.get("Cookie")
            if cookie == "test_session=alice":
                return httpx.Response(
                    200, json={"id": "alice", "created_at": 1, "is_admin": True}
                )
            if cookie == "test_session=bob":
                return httpx.Response(
                    200, json={"id": "bob", "created_at": 1, "is_admin": False}
                )
            return httpx.Response(401)
        return httpx.Response(
            204,
            headers={
                "Set-Cookie": "test_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            },
        )

    bridge = SessionBridge(
        "http://omnigent:8000", "test_session", transport=httpx.MockTransport(handler)
    )

    async def owner(identity):
        return {"alice": "owner-alice", "bob": "owner-bob"}[identity.upstream_id]

    app = FastAPI()
    app.include_router(
        build_sign_in_router(ready=lambda: True, bridge=lambda: bridge, owner=owner)
    )
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as alice,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as bob,
    ):
        page = await alice.get("/auth/sign-in")
        assert page.status_code == 200 and 'type="password"' in page.text
        assert (await bob.get("/api/v1/auth/session")).status_code == 401
        response = await alice.post(
            "/api/v1/auth/login", data={"username": "alice", "password": "a"}
        )
        assert response.status_code == 303 and response.headers["location"] == "/"
        assert "forbidden" not in response.text
        assert "HttpOnly" in response.headers["set-cookie"]
        await bob.post("/api/v1/auth/login", data={"username": "bob", "password": "b"})
        assert (await alice.get("/api/v1/auth/session")).json() == {
            "ownerId": "owner-alice",
            "isAdmin": True,
        }
        assert (await bob.get("/api/v1/auth/session")).json() == {
            "ownerId": "owner-bob",
            "isAdmin": False,
        }
        response = await alice.post("/api/v1/auth/logout")
        assert response.status_code == 303
        assert (await alice.get("/api/v1/auth/session")).status_code == 401
        assert (await bob.get("/api/v1/auth/session")).json()["ownerId"] == "owner-bob"
    assert all("authorization" not in call.headers for call in calls)


def test_instance_operations_require_fresh_admin_in_login_mode(monkeypatch):
    from api_service.api.instance_access import is_instance_operator
    from moonmind.security import operator_admission as security

    monkeypatch.setattr(security, "SIGN_IN_AVAILABLE", True)
    monkeypatch.setenv("OMNIGENT_AUTH_ENABLED", "1")
    assert not is_instance_operator(security.OperatorAdmission(via="loopback"))
    assert is_instance_operator(
        security.OperatorAdmission(via="loopback", is_admin=True)
    )
    monkeypatch.setattr(security, "SIGN_IN_AVAILABLE", False)
    assert is_instance_operator(security.OperatorAdmission(via="loopback"))
