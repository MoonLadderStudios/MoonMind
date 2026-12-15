"""MoonMind's own identity on an Omnigent server that requires a login.

Omnigent gives one configured client short-lived tokens for a non-admin
principal and offers no refresh token, so each process keeps one token here and
asks for the next. The grant is limited to ten requests a minute per address,
which is why the token is shared instead of requested per client.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from collections.abc import AsyncGenerator, Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

MACHINE_CLIENT_ID = "moonmind"
_GRANT_TIMEOUT_SECONDS = 10.0
_MAX_RENEWAL_MARGIN_SECONDS = 300.0
# Keeps a refusal that a new token cannot fix below the grant's rate limit.
_REPEAT_SECONDS = 10.0


def machine_client_secret_file() -> Path:
    """Return the secret's path on the volume the API and workers share."""

    return Path.cwd() / "var" / "secrets" / "omnigent-machine-client-secret"


class OmnigentMachineTokenError(httpx.HTTPError):
    """Omnigent issued no machine token, for the reason the message names."""


@dataclass(frozen=True, slots=True)
class _IssuedToken:
    value: str
    issued_at: float
    lifetime: float

    @property
    def renew_at(self) -> float:
        margin = min(_MAX_RENEWAL_MARGIN_SECONDS, self.lifetime / 2)
        return self.expires_at - margin

    @property
    def expires_at(self) -> float:
        return self.issued_at + self.lifetime


class OmnigentMachineToken(httpx.Auth):
    """The process's current machine token, usable as ``httpx`` authentication.

    Grants run on one private thread, so callers on any event loop share a
    request and a cancelled caller does not cancel it for the others.
    """

    def __init__(
        self,
        *,
        server_url: str,
        principal: str,
        secret_file: Path,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._url = f"{server_url.rstrip('/')}/oauth/token"
        self._principal = principal
        self._secret_file = secret_file
        self._transport = transport
        self._clock = clock
        self._lock = threading.Lock()
        self._grants = ThreadPoolExecutor(1, thread_name_prefix="omnigent-token")
        self._issued: _IssuedToken | None = None
        self._pending: Future[_IssuedToken] | None = None
        self._refused_until = 0.0
        self._recent: deque[str] = deque(maxlen=4)

    async def current(self) -> str:
        """Return a valid token, renewing it before it expires."""

        with self._lock:
            held = self._issued
            if held is not None and self._clock() < held.renew_at:
                return held.value
            grant = self._request_grant()
        try:
            return await self._result(grant)
        except httpx.HTTPError:
            if held is not None and self._clock() < held.expires_at:
                return held.value
            raise

    async def replace(self, refused: str) -> str:
        """Return the token to use after Omnigent answered ``refused`` with 401.

        The same value comes back when it was only just issued: another token
        would be refused too, and the caller should report the refusal.
        """

        with self._lock:
            held = self._issued
            if held is not None:
                if held.value != refused:
                    return held.value
                if self._clock() < held.issued_at + _REPEAT_SECONDS:
                    return refused
            grant = self._request_grant()
        return await self._result(grant)

    def recent_values(self) -> tuple[str, ...]:
        """Return the latest issued values, for redaction."""

        with self._lock:
            return tuple(self._recent)

    async def async_auth_flow(
        self, request: httpx.Request
    ) -> AsyncGenerator[httpx.Request, httpx.Response]:
        token = await self.current()
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code != 401:
            return
        # Omnigent checks identity before it acts, so nothing happened yet and
        # sending the request again cannot repeat an effect.
        replacement = await self.replace(token)
        if replacement != token:
            request.headers["Authorization"] = f"Bearer {replacement}"
            yield request

    @staticmethod
    async def _result(grant: Future[_IssuedToken]) -> str:
        return (await asyncio.shield(asyncio.wrap_future(grant))).value

    def _request_grant(self) -> Future[_IssuedToken]:
        """Join the running grant or recent refusal, or start one (lock held)."""

        pending = self._pending
        if pending is None or (pending.done() and self._clock() >= self._refused_until):
            pending = self._pending = self._grants.submit(self._grant)
        return pending

    def _grant(self) -> _IssuedToken:
        requested_at = self._clock()
        try:
            value, lifetime = self._exchange()
        except OmnigentMachineTokenError as exc:
            with self._lock:
                self._refused_until = self._clock() + _REPEAT_SECONDS
            logger.warning("%s", exc)
            raise
        issued = _IssuedToken(value, requested_at, lifetime)
        with self._lock:
            self._issued = issued
            self._recent.append(value)
        return issued

    def _exchange(self) -> tuple[str, float]:
        try:
            secret = self._secret_file.read_text(encoding="utf-8").strip()
        except OSError:
            secret = ""
        if not secret:
            raise OmnigentMachineTokenError(
                f"MoonMind has no machine-client secret for {self._principal!r} at "
                f"{self._secret_file}. The omnigent-machine-client-init service "
                "creates it when the stack starts."
            )
        with httpx.Client(
            timeout=_GRANT_TIMEOUT_SECONDS, transport=self._transport
        ) as client:
            response = client.post(
                self._url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": MACHINE_CLIENT_ID,
                    "client_secret": secret,
                },
            )
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            body = {}
        if response.status_code != 200:
            raise OmnigentMachineTokenError(
                self._refusal(response.status_code, body.get("error"))
            )
        value, lifetime = body.get("access_token"), body.get("expires_in")
        if (
            not isinstance(value, str)
            or not value
            or not isinstance(lifetime, (int, float))
            or lifetime <= 0
        ):
            raise OmnigentMachineTokenError(
                f"Omnigent's token answer for {self._principal!r} is unusable."
            )
        return value, float(lifetime)

    def _refusal(self, status: int, error: object) -> str:
        """Explain a refusal from its status and OAuth code, never its body."""

        refused = f"Omnigent refused a machine token for {self._principal!r}"
        if error == "unauthorized_client":
            return (
                f"{refused} because it is an administrator. Make it an ordinary "
                "account. If it already is one, Omnigent could not read its "
                "accounts; its log has the error."
            )
        if error == "unsupported_grant_type":
            # An administrator at startup gets the same answer as no client.
            return (
                f"{refused}. Omnigent turns the machine client off when that "
                "account is an administrator at startup: make it an ordinary "
                "account and restart Omnigent. Otherwise Omnigent started without "
                "the client. Its startup log says which."
            )
        if error == "invalid_client":
            return (
                f"{refused} because the client secret does not match. The stored "
                "digest depends on Omnigent's cookie secret, so recreate the "
                "stack after changing either."
            )
        if status == 429:
            return f"{refused}: too many requests in one minute."
        return f"{refused}: HTTP {status}."


@lru_cache(maxsize=8)
def machine_token_source(
    server_url: str, principal: str, secret_file: Path
) -> OmnigentMachineToken:
    """Return this process's one token source for a server and principal."""

    return OmnigentMachineToken(
        server_url=server_url, principal=principal, secret_file=secret_file
    )


async def bearer_token(credential: str | OmnigentMachineToken) -> str:
    """Return the value to send now for either kind of Omnigent credential."""

    if isinstance(credential, str):
        return credential
    return await credential.current()


__all__ = [
    "MACHINE_CLIENT_ID",
    "OmnigentMachineToken",
    "OmnigentMachineTokenError",
    "bearer_token",
    "machine_client_secret_file",
    "machine_token_source",
]
