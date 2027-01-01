"""Staged browser sign-in endpoints. Live readiness is intentionally false."""

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.responses import JSONResponse

from api_service.operator_admission import _http_exception, _request_inputs
from api_service.services.omnigent_session_bridge import SessionBridge, SessionIdentity
from moonmind.security.operator_admission import (
    OperatorAdmissionError,
    resolve_operator_admission,
)

_SIGN_IN_HTML = """<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sign in to MoonMind</title></head><body><main>
<h1>Sign in to MoonMind</h1>
<form method="post" action="/api/v1/auth/login">
<label>Username <input name="username" autocomplete="username" required></label>
<label>Password <input type="password" name="password" autocomplete="current-password" required></label>
<button type="submit">Sign in</button></form></main></body></html>"""

_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_REJECTED_HEADERS = (
    "authorization",
    "x-moonmind-execution-fanout",
    "x-moonmind-mcp-tools",
    "x-moonmind-worker-token",
    "x-moonmind-integration-token",
)


def _not_qualified() -> bool:
    # Intentional hard gate: issue #5688 and scoped credential/runtime isolation
    # are not qualified. This cannot be enabled by an environment flag.
    return False


def _not_configured() -> SessionBridge:
    raise OperatorAdmissionError("unavailable", "Sign-in is not qualified")


async def _not_adopted(identity: SessionIdentity) -> str:
    del identity
    raise OperatorAdmissionError("unavailable", "Sign-in is not qualified")


def build_sign_in_router(
    *,
    ready: Callable[[], bool] = _not_qualified,
    bridge: Callable[[], SessionBridge] = _not_configured,
    owner: Callable[[SessionIdentity], Awaitable[str]] = _not_adopted,
) -> APIRouter:
    """Defaults are the production gate. Only isolated tests supply fixtures."""
    router = APIRouter()

    def admit(request: Request) -> None:
        try:
            resolve_operator_admission(**_request_inputs(request))
            if any(name in request.headers for name in _REJECTED_HEADERS):
                raise OperatorAdmissionError("auth_invalid")
            if not ready():
                raise OperatorAdmissionError("unavailable", "Sign-in is not qualified")
        except OperatorAdmissionError as exc:
            raise _http_exception(exc) from None

    def cookie(request: Request, upstream: SessionBridge) -> str | None:
        # Do not choose between duplicate cookies (which proxies or browsers
        # could interpret differently). Forward neither unrelated cookies nor
        # browser Authorization.
        values = [
            pair.split("=", 1)[1].strip()
            for raw in request.headers.getlist("cookie")
            for pair in raw.split(";")
            if "=" in pair and pair.split("=", 1)[0].strip() == upstream.cookie_name
        ]
        if len(values) > 1:
            raise OperatorAdmissionError("auth_invalid")
        return values[0] if values else None

    @router.get("/auth/sign-in", response_class=HTMLResponse, include_in_schema=False)
    async def login_page(request: Request) -> HTMLResponse:
        admit(request)
        return HTMLResponse(_SIGN_IN_HTML, headers=_HEADERS)

    @router.post("/api/v1/auth/login", include_in_schema=False)
    async def login(
        request: Request,
    ) -> RedirectResponse:
        admit(request)
        try:
            # Parse only after admission; never let request validation echo
            # a submitted password in an error response.
            async with request.form(max_fields=2, max_files=0) as form:
                usernames, passwords = (
                    form.getlist("username"),
                    form.getlist("password"),
                )
                if (
                    len(usernames) != 1
                    or len(passwords) != 1
                    or not isinstance(usernames[0], str)
                    or not isinstance(passwords[0], str)
                    or not 0 < len(usernames[0]) <= 255
                    or not 0 < len(passwords[0]) <= 4096
                ):
                    raise OperatorAdmissionError("auth_invalid")
                set_cookie = await bridge().login(usernames[0], passwords[0])
        except OperatorAdmissionError as exc:
            raise _http_exception(exc) from None
        return RedirectResponse(
            "/", status_code=303, headers={**_HEADERS, "Set-Cookie": set_cookie}
        )

    @router.get("/api/v1/auth/session", include_in_schema=False)
    async def session(request: Request) -> JSONResponse:
        admit(request)
        try:
            upstream = bridge()
            identity = await upstream.identity(cookie(request, upstream))
            owner_id = await owner(identity)
        except OperatorAdmissionError as exc:
            raise _http_exception(exc) from None
        return JSONResponse(
            {"ownerId": owner_id, "isAdmin": identity.is_admin}, headers=_HEADERS
        )

    @router.post("/api/v1/auth/logout", include_in_schema=False)
    async def logout(request: Request) -> RedirectResponse:
        admit(request)
        try:
            upstream = bridge()
            set_cookie = await upstream.logout(cookie(request, upstream))
        except OperatorAdmissionError as exc:
            raise _http_exception(exc) from None
        return RedirectResponse(
            "/auth/sign-in",
            status_code=303,
            headers={**_HEADERS, "Set-Cookie": set_cookie},
        )

    return router


router = build_sign_in_router()
