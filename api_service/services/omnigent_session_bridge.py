"""Staged browser-session bridge to the pinned Omnigent account API.

Not a machine-token source. The live login gate remains disabled until
scoped runner authority and owner-isolated credentials are qualified.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from http.cookies import CookieError, SimpleCookie

import httpx

from moonmind.security.operator_admission import OperatorAdmissionError

_COOKIE_NAME = re.compile(r"[A-Za-z0-9_-]+")
_COOKIE_VALUE = re.compile(r"[A-Za-z0-9._~-]{1,8192}")


@dataclass(frozen=True)
class SessionIdentity:
    upstream_id: str
    created_at: int
    is_admin: bool


class SessionBridge:
    """Forward only one browser session on a fixed trusted service endpoint."""

    def __init__(
        self,
        server_url: str,
        cookie_name: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        url = httpx.URL(server_url)
        if (
            url.scheme not in {"http", "https"}
            or not url.host
            or url.path not in {"", "/"}
            or url.query
            or url.fragment
            or url.username
            or url.password
            or not _COOKIE_NAME.fullmatch(cookie_name)
        ):
            raise ValueError("invalid Omnigent session bridge configuration")
        self._base_url = str(url).rstrip("/")
        self._cookie_name = cookie_name
        self._transport = transport

    @property
    def cookie_name(self) -> str:
        return self._cookie_name

    async def _request(
        self,
        method: str,
        path: str,
        *,
        cookie: str | None = None,
        body: dict[str, str] | None = None,
    ) -> httpx.Response:
        headers = {}
        if cookie is not None:
            if not _COOKIE_VALUE.fullmatch(cookie):
                raise OperatorAdmissionError("auth_invalid")
            headers["Cookie"] = f"{self._cookie_name}={cookie}"
        try:
            # New client per call: response cookies never follow a different
            # owner's login or identity lookup. Do not follow redirects or
            # proxy credentials through process environment settings.
            async with httpx.AsyncClient(
                transport=self._transport,
                trust_env=False,
                follow_redirects=False,
                timeout=5.0,
            ) as client:
                response = await client.request(
                    method,
                    self._base_url + path,
                    headers=headers,
                    json=body,
                )
        except httpx.HTTPError:
            raise OperatorAdmissionError(
                "unavailable", "Account service unavailable"
            ) from None
        if response.status_code in (401, 403):
            raise OperatorAdmissionError("auth_invalid")
        return response

    def _session_cookie(
        self, response: httpx.Response, *, clearing: bool = False
    ) -> str:
        """Preserve the upstream cookie exactly, but never unrelated cookies."""
        found = []
        for raw in response.headers.get_list("set-cookie"):
            cookie = SimpleCookie()
            try:
                cookie.load(raw)
            except (CookieError, ValueError, TypeError):
                continue
            if set(cookie) != {self._cookie_name}:
                continue
            morsel = cookie[self._cookie_name]
            if (
                not morsel["httponly"]
                or morsel["path"] != "/"
                or morsel["domain"]
                or morsel["samesite"].lower() not in {"lax", "strict", "none"}
                or (morsel["samesite"].lower() == "none" and not morsel["secure"])
                or (not clearing and not _COOKIE_VALUE.fullmatch(morsel.value))
                or (clearing and (morsel.value or morsel["max-age"] != "0"))
            ):
                continue
            found.append(raw)
        if len(found) != 1:
            raise OperatorAdmissionError(
                "unavailable", "Invalid account-service cookie"
            )
        return found[0]

    async def login(self, username: str, password: str) -> str:
        """Return only the validated Set-Cookie, never upstream JSON/token."""
        response = await self._request(
            "POST", "/auth/login", body={"username": username, "password": password}
        )
        if response.status_code != 200:
            raise OperatorAdmissionError("unavailable", "Account sign-in unavailable")
        return self._session_cookie(response)

    async def identity(self, cookie: str | None) -> SessionIdentity:
        """Always revalidate; no local bearer, cached admin, or cookie fallback."""
        if not cookie:
            raise OperatorAdmissionError("auth_required")
        response = await self._request("GET", "/auth/me", cookie=cookie)
        if response.status_code != 200:
            raise OperatorAdmissionError("unavailable", "Account lookup unavailable")
        try:
            body = response.json()
            user_id, created_at, is_admin = (
                body["id"],
                body["created_at"],
                body["is_admin"],
            )
            if (
                type(user_id) is not str
                or not user_id
                or len(user_id) > 255
                or type(created_at) is not int
                or not 0 <= created_at < 2**63
                or type(is_admin) is not bool
            ):
                raise ValueError("invalid account identity")
            return SessionIdentity(user_id, created_at, is_admin)
        except (ValueError, TypeError, KeyError):
            raise OperatorAdmissionError(
                "unavailable", "Invalid account identity"
            ) from None

    async def logout(self, cookie: str | None) -> str:
        response = await self._request("POST", "/auth/logout", cookie=cookie)
        if response.status_code != 204:
            raise OperatorAdmissionError("unavailable", "Account sign-out unavailable")
        return self._session_cookie(response, clearing=True)
