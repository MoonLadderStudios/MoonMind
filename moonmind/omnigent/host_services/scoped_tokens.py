"""Backend-only transport for external Omnigent host launch credentials.

This contract is staged until the deployed upstream supports it AND confines
runner credentials. It is never enabled by the mere presence of an endpoint.
"""

from __future__ import annotations

import hashlib
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from moonmind.omnigent.machine_client import OmnigentMachineToken, bearer_token


def scoped_control_volume_name(host_lease_ref: str) -> str:
    identity = f"scoped\0{host_lease_ref}"
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
    return f"mm-omnigent-control-{digest}"


class ScopedHostAuthenticationError(RuntimeError):
    """Scoped host authentication failed; never substitute a backend token."""


class ScopedHostRegistrationConflict(ScopedHostAuthenticationError):
    """The registration exists; it is not, by itself, replacement authority."""


@contextmanager
def scoped_host_launch_fence(host_lease_ref: str) -> Iterator[None]:
    """Serialize scoped launch and cleanup across workers on the shared store.

    Lock the lease, not the generation, because Docker container names are
    lease-derived. The nonblocking OS lock releases on process death; leave
    the empty file in place so overlapping processes always lock the same inode.
    """
    import fcntl

    digest = hashlib.sha256(host_lease_ref.encode()).hexdigest()
    root = Path(os.getenv("WORKFLOW_WORKSPACE_ROOT", "/work/agent_jobs")) / "scoped_host_launch_locks"
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(root / digest, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError:
        raise ScopedHostAuthenticationError(
            "scoped host authentication launch fence unavailable"
        ) from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ScopedHostAuthenticationError(
                "scoped host authentication launch or cleanup already in progress"
            ) from None
        yield
    finally:
        os.close(fd)


@dataclass(frozen=True)
class HostLaunchToken:
    host_id: str
    name: str
    value: str = field(repr=False)
    expires_at: int


class HostLaunchTokenService:
    """Issue and revoke exact-host tokens using only backend authority.

    Unlike general metadata transport, issuance handles a confidential
    response: its body never enters a diagnostic or runtime binding. The
    connected host renews its own lease via the upstream tunnel. Rotation is
    explicit for a stopped host; a conflicting registration is not authority
    to rotate or revoke another live launch.
    """

    def __init__(
        self,
        *,
        server_url: str,
        backend_credential: str | OmnigentMachineToken,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        parsed = urlsplit(server_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("host credential endpoint must be credential-free HTTP(S)")
        self._url = server_url.rstrip("/")
        self._credential = backend_credential
        self._transport = transport
        self._clock = clock

    @property
    def server_url(self) -> str:
        return self._url

    async def _request(
        self, method: str, path: str, body: dict[str, str] | None = None
    ) -> tuple[httpx.Response, str]:
        try:
            backend = await bearer_token(self._credential)
            if not backend:
                raise ScopedHostAuthenticationError("host registration requires backend authentication")
            async with httpx.AsyncClient(
                transport=self._transport, timeout=15.0, follow_redirects=False
            ) as client:
                response = await client.request(
                    method, self._url + path, json=body,
                    headers={"Authorization": f"Bearer {backend}"},
                )
        except httpx.HTTPError:
            raise ScopedHostAuthenticationError(
                "scoped host authentication transport unavailable"
            ) from None
        return response, backend

    async def _issue(
        self, path: str, host_id: str, name: str, body: dict[str, str] | None
    ) -> HostLaunchToken:
        response, backend = await self._request("POST", path, body)
        if path == "/v1/hosts" and response.status_code == 409:
            raise ScopedHostRegistrationConflict(
                "scoped host authentication issuance failed (HTTP 409)"
            )
        if response.status_code not in (200, 201):
            raise ScopedHostAuthenticationError(
                f"scoped host authentication issuance failed (HTTP {response.status_code})"
            )
        try:
            data = response.json()
            token, expires = data["token"], data["expires_at"]
            recent = (
                self._credential.recent_values()
                if isinstance(self._credential, OmnigentMachineToken) else ()
            )
            if (
                UUID(data["host_id"]).hex != UUID(host_id).hex
                or data["name"] != name
                or not isinstance(token, str)
                or not token
                or token != token.strip()
                or token in (backend, *recent)
                or type(expires) is not int
                or expires <= self._clock()
            ):
                raise ValueError
        except (TypeError, ValueError, KeyError, AttributeError):
            raise ScopedHostAuthenticationError(
                "scoped host authentication returned invalid credential evidence"
            ) from None
        return HostLaunchToken(UUID(host_id).hex, name, token, expires)

    async def issue(self, host_id: str, name: str) -> HostLaunchToken:
        host_id = UUID(host_id).hex
        return await self._issue(
            "/v1/hosts", host_id, name, {"host_id": host_id, "name": name}
        )

    async def verify_stopped_registration(self, host_id: str, name: str) -> None:
        """Read the exact offline registration, never fall back to a name lookup.

        The replacement endpoint separately checks ownership using the backend
        credential; a 409 for the name alone must never rotate another host.
        """
        host_id = UUID(host_id).hex
        response, _ = await self._request("GET", f"/v1/hosts/{host_id}")
        try:
            if response.status_code != 200:
                raise ValueError
            data = response.json()
            if (
                UUID(data.get("host_id") or data["id"]).hex != host_id
                or data["name"] != name
                or data["status"] != "offline"
            ):
                raise ValueError
        except (TypeError, ValueError, KeyError, AttributeError):
            raise ScopedHostAuthenticationError(
                "scoped host authentication cannot verify the exact stopped registration"
            ) from None

    async def replace_stopped_host(self, host_id: str, name: str) -> HostLaunchToken:
        """Request replacement after the lifecycle owner verified the old host stopped."""
        host_id = UUID(host_id).hex
        return await self._issue(f"/v1/hosts/{host_id}/token", host_id, name, None)

    async def revoke(self, host_id: str) -> None:
        host_id = UUID(host_id).hex
        response, _ = await self._request("DELETE", f"/v1/hosts/{host_id}/token")
        if response.status_code not in (204, 404):
            raise ScopedHostAuthenticationError(
                f"scoped host authentication revocation failed (HTTP {response.status_code})"
            )
