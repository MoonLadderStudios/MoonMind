"""Thin HTTP/SSE client for Omnigent confirmed API operations."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import os
import time
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

import httpx

from moonmind.omnigent.bridge_security import sanitize_proxy_headers
from moonmind.omnigent.failure_classification import classify_omnigent_http_status
from moonmind.omnigent.machine_client import (
    OmnigentMachineToken,
    OmnigentMachineTokenError,
)
from moonmind.utils.logging import (
    SecretRedactor,
    redact_sensitive_payload,
    redact_sensitive_text,
)

_AGENT_CATALOG_PAGE_SIZE = 1000
_MAX_AGENT_CATALOG_PAGES = 100
# Omnigent's public AuthModel wire enum, not credential contents.
_PUBLIC_HARNESS_AUTH_MODELS = frozenset(
    {"omnigent-credential", "own-auth", "session-scoped-config"}
)
_DEFAULT_REQUEST_TIMEOUT_SECONDS = 60.0
# A message event can synchronously wait for the runner's native-terminal
# bootstrap. The runner may spend 30 seconds resolving the harness version and
# another 30 seconds waiting for its loopback server; when a connect-time
# bootstrap loses that race, the serialized event ensure can repeat the same
# bounded work. Keep enough margin for both attempts so the provider returns
# its authoritative success or structured startup failure before MoonMind
# releases the on-demand host.
_DEFAULT_EVENT_TIMEOUT_SECONDS = 150.0
# Stock Omnigent mirrors at most 1 MiB of UTF-8 tool output plus a truncation
# notice (omnigent.runtime.tool_output). JSON can encode one control byte as
# six bytes; reserve bounded notice and event-envelope headroom as well.
_MAX_SSE_LINE_BYTES = 6 * (1024 * 1024 + 200) + 64 * 1024
_SSE_PROCESS_CHUNK_BYTES = 64 * 1024
# No resource read is unbounded: callers can only choose another limit.
_MAX_RESOURCE_BYTES = 10 * 1024 * 1024
_MAX_RESOURCE_ERROR_BYTES = 64 * 1024
# Server metadata such as ``/v1/info`` is a few kilobytes.
_MAX_METADATA_BYTES = 64 * 1024
# A refused or timed-out connect never delivered the request, so a client
# opted into an outage grace re-sends it on this interval until the grace ends.
_CONNECT_OUTAGE_RETRY_INTERVAL_SECONDS = 2.0
_CONNECT_OUTAGE_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout)


def _bounded_int(env_key: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(str(os.getenv(env_key) or "").strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


def default_omnigent_pool_limits() -> httpx.Limits:
    """Return the bounded lifecycle-managed pool configuration.

    Defaults safely exceed maximum active Omnigent execution and control
    concurrency with headroom for registration, cleanup, readiness, catalog
    refresh, validation, and operator control traffic. All values are
    deployment-overridable within safe bounds via environment.
    """
    return httpx.Limits(
        max_connections=_bounded_int(
            "MOONMIND_OMNIGENT_HTTP_MAX_CONNECTIONS", 100, 10, 500
        ),
        max_keepalive_connections=_bounded_int(
            "MOONMIND_OMNIGENT_HTTP_MAX_KEEPALIVE", 20, 1, 100
        ),
        keepalive_expiry=_bounded_int(
            "MOONMIND_OMNIGENT_HTTP_KEEPALIVE_EXPIRY_SECONDS", 30, 5, 300
        ),
    )


_SHARED_POOL_CLIENT: httpx.AsyncClient | None = None


def shared_pool_client() -> httpx.AsyncClient | None:
    """Return the worker-owned shared pool when initialized, else None."""
    return _SHARED_POOL_CLIENT


async def init_shared_pool_client(
    *,
    timeout_seconds: float = _DEFAULT_REQUEST_TIMEOUT_SECONDS,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Create and remember one lifecycle-managed pool per worker process."""
    global _SHARED_POOL_CLIENT
    if _SHARED_POOL_CLIENT is not None:
        return _SHARED_POOL_CLIENT
    _SHARED_POOL_CLIENT = httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_seconds),
        limits=default_omnigent_pool_limits(),
        transport=transport,
    )
    return _SHARED_POOL_CLIENT


async def aclose_shared_pool_client() -> None:
    """Close the worker-owned shared pool; safe to call when absent."""
    global _SHARED_POOL_CLIENT
    client, _SHARED_POOL_CLIENT = _SHARED_POOL_CLIENT, None
    if client is not None:
        try:
            await client.aclose()
        except Exception:
            # Best-effort shutdown; a close failure must not fail worker teardown.
            pass


#: Bounded SSE stream admission (MoonLadderStudios/MoonMind#3884).
#:
#: Every long-lived SSE stream holds one pool connection for its lifetime, so
#: unbounded streams can starve control/cleanup operations that share the
#: pool. A larger fixed global maximum alone is not a reservation: instead,
#: streams are admitted through this process-wide bound while ordinary
#: control requests (``_request``/``_request_resource``) never wait on it. That
#: is the provable control budget — at most ``limit`` connections are ever
#: stream-held, and the remainder of the pool is always available for
#: registration, attestation, session, readiness, cancellation, and cleanup
#: calls. Exhaustion returns a normalized capacity failure within a deadline
#: instead of queueing behind saturated streams.
STREAM_ADMISSION_ENV = "MOONMIND_OMNIGENT_MAX_CONCURRENT_STREAMS"
STREAM_ADMISSION_TIMEOUT_ENV = "MOONMIND_OMNIGENT_STREAM_ADMISSION_TIMEOUT_SECONDS"
DEFAULT_MAX_CONCURRENT_STREAMS = 32
DEFAULT_STREAM_ADMISSION_TIMEOUT_SECONDS = 30.0

_stream_admission_semaphore: asyncio.Semaphore | None = None


def stream_admission_limit(*, env: Mapping[str, Any] | None = None) -> int:
    """Return the bounded number of concurrent SSE streams admitted.

    The limit is always held strictly below the HTTP pool maximum so at
    least one pooled connection remains for control, cancellation, and
    cleanup requests that share the pool. An operator value at or above
    the pool maximum is clamped to ``pool_max - 1`` instead of starving
    the reserved control budget.
    """

    source = env if env is not None else os.environ
    try:
        value = int(str(source.get(STREAM_ADMISSION_ENV) or "").strip())
    except (TypeError, ValueError):
        requested: int | None = None
    else:
        requested = max(1, min(1024, value))
    if env is None:
        pool_max = int(default_omnigent_pool_limits().max_connections)
    else:
        try:
            pool_value = int(
                str(source.get("MOONMIND_OMNIGENT_HTTP_MAX_CONNECTIONS") or "").strip()
            )
        except (TypeError, ValueError):
            pool_max = 100
        else:
            pool_max = max(10, min(500, pool_value))
    cap = max(1, pool_max - 1)
    if requested is None:
        return min(DEFAULT_MAX_CONCURRENT_STREAMS, cap)
    return min(requested, cap)


def stream_admission_timeout_seconds(*, env: Mapping[str, Any] | None = None) -> float:
    """Return the bounded wait for one SSE stream admission slot."""

    source = env if env is not None else os.environ
    try:
        value = float(str(source.get(STREAM_ADMISSION_TIMEOUT_ENV) or "").strip())
    except (TypeError, ValueError):
        return DEFAULT_STREAM_ADMISSION_TIMEOUT_SECONDS
    if value <= 0:
        return DEFAULT_STREAM_ADMISSION_TIMEOUT_SECONDS
    return min(300.0, value)


def _stream_semaphore() -> asyncio.Semaphore:
    global _stream_admission_semaphore
    if _stream_admission_semaphore is None:
        _stream_admission_semaphore = asyncio.Semaphore(stream_admission_limit())
    return _stream_admission_semaphore


def reset_stream_admission_for_tests() -> None:
    """Drop the process-wide admission semaphore. Test-only."""

    global _stream_admission_semaphore
    _stream_admission_semaphore = None


@asynccontextmanager
async def pooled_http_client() -> AsyncIterator[httpx.AsyncClient]:
    """Yield the lifecycle-managed transport for one activity composition.

    MoonLadderStudios/MoonMind#3884: production compositions must not build
    an ad-hoc unbounded ``httpx.AsyncClient`` per invocation. Inside a worker
    process this yields the worker-owned shared pool client (never closed
    here — the worker owns its lifecycle); outside one it yields an owned
    client with the same bounded pool limits, closed on exit. Either way the
    caller gets explicitly bounded, owned transport.
    """

    shared = shared_pool_client()
    if shared is not None:
        yield shared
        return
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(_DEFAULT_REQUEST_TIMEOUT_SECONDS),
        limits=default_omnigent_pool_limits(),
    ) as client:
        yield client


@asynccontextmanager
async def _admitted_stream(
    *,
    on_admitted: Any | None = None,
) -> AsyncIterator[None]:
    """Admit one SSE stream or fail with a normalized capacity error.

    The slot is released on normal completion, response error, retry
    exhaustion, and cancellation, so a cancelled or failed stream never leaks
    admission budget. Control/cleanup paths never enter this context, so they
    can never block behind saturated streams. When ``on_admitted`` is given
    it is invoked once the slot has been acquired, letting callers reserve
    observation capacity before mutating provider state.
    """

    from moonmind.omnigent.control_plane.metrics import (
        record_concurrency_operation_error,
        record_concurrency_stream_admission_wait,
        record_safely,
    )

    started = time.monotonic()
    try:
        await asyncio.wait_for(
            _stream_semaphore().acquire(),
            timeout=stream_admission_timeout_seconds(),
        )
    except (asyncio.TimeoutError, TimeoutError) as exc:
        record_safely(
            record_concurrency_operation_error,
            operation_class="streaming",
            operation_outcome="capacity_exhausted",
        )
        error = OmnigentClientError(
            "Omnigent stream admission exhausted; control and cleanup "
            "operations remain available",
            failure_class="integration_error",
        )
        error._omnigent_admission_exhausted = True  # type: ignore[attr-defined]
        raise error from exc
    record_safely(
        record_concurrency_stream_admission_wait,
        wait_seconds=time.monotonic() - started,
    )
    if on_admitted is not None:
        on_admitted()
    try:
        yield
    finally:
        _stream_semaphore().release()


async def wait_for_stream_admission_slot() -> None:
    """Wait for stream admission without consuming a slot (pre-mutation check).

    Acquires and immediately releases one admission slot within the
    configured admission timeout so callers can fail fast before mutating
    provider state when observation capacity is exhausted. Success records
    no wait metric (the subsequent stream records its own); exhaustion
    records ``capacity_exhausted`` once and raises the same normalized
    capacity error as :func:`_admitted_stream`.
    """

    from moonmind.omnigent.control_plane.metrics import (
        record_concurrency_operation_error,
        record_safely,
    )

    try:
        await asyncio.wait_for(
            _stream_semaphore().acquire(),
            timeout=stream_admission_timeout_seconds(),
        )
    except (asyncio.TimeoutError, TimeoutError) as exc:
        record_safely(
            record_concurrency_operation_error,
            operation_class="streaming",
            operation_outcome="capacity_exhausted",
        )
        error = OmnigentClientError(
            "Omnigent stream admission exhausted; control and cleanup "
            "operations remain available",
            failure_class="integration_error",
        )
        error._omnigent_admission_exhausted = True  # type: ignore[attr-defined]
        raise error from exc
    _stream_semaphore().release()


class OmnigentClientError(RuntimeError):
    """Structured client error for non-2xx Omnigent responses or transport failures."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        response_body: Any | None = None,
        failure_class: str = "integration_error",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body
        self.failure_class = failure_class

    def diagnostics(self) -> dict[str, Any]:
        return {
            "statusCode": self.status_code,
            "failureClass": self.failure_class,
            "message": redact_sensitive_text(str(self)),
            "responseBody": redact_sensitive_payload(self.response_body),
        }


@dataclass(frozen=True, slots=True)
class SessionProcessHomeCheck:
    """Whether sessions this caller creates can keep a process HOME.

    ``unsupported``: the server does not offer it. ``denied``: it does, but
    only to an administrator or on a single-user server. ``unverified``: no
    readable answer, explained by the redacted ``detail``.
    """

    outcome: Literal["supported", "unsupported", "denied", "unverified"]
    detail: str = ""


class OmnigentPatchUnsupportedError(OmnigentClientError):
    """The server compares files but cannot return a complete patch."""


class OmnigentResourceTooLargeError(OmnigentClientError):
    """A resource was abandoned because it is larger than its reader accepts."""

    def __init__(self, max_bytes: int) -> None:
        super().__init__(
            f"Omnigent response exceeds its {max_bytes}-byte read limit",
            failure_class="integration_error",
        )


def _preserve_public_harness_auth(
    payload: Mapping[str, Any], redacted: dict[str, Any]
) -> None:
    """Keep only the typed catalog auth enum through response redaction."""

    for collection in ("data", "harnesses"):
        rows = payload.get(collection)
        if not isinstance(rows, list):
            continue
        for row, safe_row in zip(rows, redacted[collection], strict=True):
            capabilities = row.get("capabilities") if isinstance(row, Mapping) else None
            if not isinstance(capabilities, Mapping) or "auth" not in capabilities:
                continue
            auth = capabilities["auth"]
            # Unsupported values must stay opaque, including objects whose
            # nested keys would not independently trigger credential redaction.
            safe_row["capabilities"]["auth"] = (
                auth
                if isinstance(auth, str) and auth in _PUBLIC_HARNESS_AUTH_MODELS
                else "[REDACTED]"
            )


def _redact_harness_catalog(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Redact a catalog document the same way for every source of it."""

    redacted = dict(redact_sensitive_payload(payload))
    _preserve_public_harness_auth(payload, redacted)
    return redacted


class OmnigentHttpClient:
    """Async client for Omnigent HTTP/SSE transport.

    The client is intentionally transport-only; Temporal workflow/activity
    concerns live at the adapter boundary.
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_token: str | OmnigentMachineToken = "",
        timeout_seconds: float = _DEFAULT_REQUEST_TIMEOUT_SECONDS,
        event_timeout_seconds: float = _DEFAULT_EVENT_TIMEOUT_SECONDS,
        stream_timeout_seconds: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
        limits: httpx.Limits | None = None,
        forward_headers: Mapping[str, Any] | None = None,
        upstream_header_allowlist: Iterable[str] | None = None,
        connect_outage_grace_seconds: float = 0.0,
        machine_principal: str = "",
        harness_catalog_reader: (
            Callable[[], Awaitable[Mapping[str, Any]]] | None
        ) = None,
    ) -> None:
        """``connect_outage_grace_seconds`` lets a durable caller ride out a
        server restart: requests whose connection could not be established are
        re-sent until the grace ends. Read-only GET responses can also be
        reread after a transport failure; delivered writes are never replayed.
        The grace is one window per client, so a server that stays down costs
        a single wait rather than one per call.
        The default of zero keeps interactive and health callers fail-fast.

        ``machine_principal`` names the identity behind a client-credentials
        token. Omnigent refuses such a token on the catalog and identity
        endpoints, so the client does not call them: ``harness_catalog_reader``
        supplies the catalog document instead, and the principal is known not
        to be an administrator.
        """

        self._base = str(base_url).rstrip("/")
        self._connect_outage_grace_seconds = max(
            0.0, float(connect_outage_grace_seconds)
        )
        self._connect_outage_deadline: float | None = None
        # A machine token expires while a client lives, so each request asks for
        # the current one through httpx authentication.
        self._machine_token = None if isinstance(api_token, str) else api_token
        self._api_token = api_token if isinstance(api_token, str) else ""
        self._auth_options: dict[str, Any] = (
            {} if self._machine_token is None else {"auth": self._machine_token}
        )
        self._machine_principal = str(machine_principal or "").strip()
        self._harness_catalog_reader = harness_catalog_reader
        self._timeout = httpx.Timeout(timeout_seconds)
        self._event_timeout = httpx.Timeout(event_timeout_seconds)
        self._stream_timeout = httpx.Timeout(
            timeout_seconds,
            read=stream_timeout_seconds,
        )
        self._transport = transport
        self._client = client
        self._limits = limits or default_omnigent_pool_limits()
        # Proxy mode never leaks MoonMind internal auth headers upstream unless
        # the operator explicitly allowlists them (OmnigentBridge.md §16 rule 7).
        self._forward_headers = sanitize_proxy_headers(
            forward_headers or {},
            allowed_upstream_headers=upstream_header_allowlist or (),
        )

    @property
    def _redactor(self) -> SecretRedactor:
        issued = self._machine_token.recent_values() if self._machine_token else ()
        return SecretRedactor(
            secrets=[self._api_token, *issued],
            placeholder="[REDACTED]",
        )

    def _headers(self, *, accept: str = "application/json") -> dict[str, str]:
        # Forwarded (already sanitized) headers first, then MoonMind-owned
        # values so the upstream Omnigent credential always wins.
        headers = dict(self._forward_headers)
        headers["Accept"] = accept
        if self._api_token:
            headers["Authorization"] = f"Bearer {self._api_token}"
        return headers

    async def list_agents(self) -> list[dict[str, Any]]:
        """Return the current stock Omnigent built-in-agent catalog.

        ``GET /v1/agents`` is a paginated, read-only list of agents that may be
        bound by ``POST /v1/sessions``.  MoonMind's profile projection models
        that bindability as the portable ``session.start`` capability, which
        the stock response does not repeat on every agent object.
        """

        agents: list[dict[str, Any]] = []
        after: str | None = None
        seen_cursors: set[str] = set()
        for _page_number in range(_MAX_AGENT_CATALOG_PAGES):
            path = f"/v1/agents?limit={_AGENT_CATALOG_PAGE_SIZE}"
            if after:
                path += f"&after={quote(after, safe='')}"
            data = await self._request("GET", path)
            if not isinstance(data, Mapping) or not isinstance(data.get("data"), list):
                if not agents:
                    return []
                raise OmnigentClientError(
                    "Omnigent agent catalog pagination returned an unsupported "
                    "response shape",
                    response_body=data,
                    failure_class="integration_error",
                )

            for item in data["data"]:
                if not isinstance(item, Mapping):
                    continue
                agent = dict(item)
                if "capabilities" not in agent:
                    agent["capabilities"] = ["session.start"]
                agents.append(agent)

            if data.get("has_more") is not True:
                return agents
            next_cursor = str(data.get("last_id") or "").strip()
            if not next_cursor or next_cursor in seen_cursors:
                raise OmnigentClientError(
                    "Omnigent agent catalog pagination did not advance its cursor",
                    response_body=data,
                    failure_class="integration_error",
                )
            seen_cursors.add(next_cursor)
            after = next_cursor

        raise OmnigentClientError(
            "Omnigent agent catalog exceeded the bounded pagination limit",
            failure_class="integration_error",
        )

    async def list_harnesses(self) -> list[dict[str, Any]]:
        """List harnesses from Omnigent catalog (generic, harness-neutral)."""
        if self._machine_principal:
            if self._harness_catalog_reader is None:
                raise OmnigentClientError(
                    "Omnigent refuses its harness catalog to a machine token and "
                    "no other catalog source is configured. Set "
                    "OMNIGENT_API_TOKEN to a token that can read it.",
                    failure_class="integration_error",
                )
            data = _redact_harness_catalog(await self._harness_catalog_reader())
        else:
            data = await self._request("GET", "/v1/harnesses")
        if isinstance(data, list):
            return [dict(item) for item in data if isinstance(item, Mapping)]
        if isinstance(data, Mapping) and isinstance(data.get("harnesses"), list):
            return [
                dict(item) for item in data["harnesses"] if isinstance(item, Mapping)
            ]
        if isinstance(data, Mapping) and isinstance(data.get("data"), list):
            return [dict(item) for item in data["data"] if isinstance(item, Mapping)]
        raise OmnigentClientError(
            "Omnigent harness catalog has an unsupported response shape",
            response_body=data,
            failure_class="integration_error",
        )

    async def get_server_info(self) -> dict[str, Any]:
        """Read the features the server advertises, as ``GET /v1/info`` lists them."""
        return await self._request("GET", "/v1/info")

    async def check_session_process_home(self) -> SessionProcessHomeCheck:
        """Ask ``GET /v1/info`` and, if needed, ``GET /v1/me`` for a process HOME.

        A failed request or a malformed answer is ``unverified``, never a
        refusal: only the server's readable answer can confirm one.
        """
        try:
            info = await self._read_json_object("/v1/info")
            offered = info.get("session_process_home", False)
            single_user = info.get("single_user", False)
            if not isinstance(offered, bool) or not isinstance(single_user, bool):
                raise OmnigentClientError(
                    "GET /v1/info answered with a non-boolean capability"
                )
            if not offered:
                return SessionProcessHomeCheck("unsupported")
            if single_user:
                return SessionProcessHomeCheck("supported")
            if self._machine_principal:
                # Omnigent issues no machine token to an administrator.
                return SessionProcessHomeCheck("denied")
            is_admin = (await self._read_json_object("/v1/me")).get("is_admin")
            if not isinstance(is_admin, bool):
                raise OmnigentClientError(
                    "GET /v1/me answered without a boolean is_admin"
                )
        except OmnigentClientError as exc:
            return SessionProcessHomeCheck("unverified", self._redact(str(exc))[:300])
        return SessionProcessHomeCheck("supported" if is_admin else "denied")

    async def _read_json_object(self, path: str) -> dict[str, Any]:
        """Read a small metadata object, telling a malformed body from an empty one."""
        try:
            response = await self._request_resource(
                path, body_limit=lambda _response: _MAX_METADATA_BYTES
            )
        except OmnigentClientError as exc:
            raise OmnigentClientError(f"GET {path} failed: {exc}") from exc
        try:
            body = json.loads(response.content)
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise OmnigentClientError(f"GET {path} did not answer with a JSON object")
        return body

    async def get_version(self) -> str:
        """Return the authenticated endpoint's installed package version."""

        data = await self._request("GET", "/api/version")
        version = str(data.get("version") or "").strip()
        if not version:
            raise OmnigentClientError(
                "Omnigent version endpoint did not return a version",
                response_body=data,
                failure_class="integration_error",
            )
        return version

    async def get_host(self, host_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/v1/hosts/{quote(host_id, safe='')}")

    async def get_host_model_options(
        self, host_id: str, harness_id: str
    ) -> dict[str, Any]:
        return await self._request(
            "GET",
            f"/v1/hosts/{quote(host_id, safe='')}/harnesses/"
            f"{quote(harness_id, safe='')}/model-options",
        )

    async def list_hosts(self) -> list[dict[str, Any]]:
        data = await self._request("GET", "/v1/hosts")
        if isinstance(data, list):
            return [dict(item) for item in data if isinstance(item, Mapping)]
        if isinstance(data, Mapping) and isinstance(data.get("hosts"), list):
            return [dict(item) for item in data["hosts"] if isinstance(item, Mapping)]
        raise OmnigentClientError(
            "Omnigent host catalog has an unsupported response shape",
            response_body=data,
            failure_class="integration_error",
        )

    async def create_agent_bundle(
        self,
        *,
        filename: str,
        content: bytes,
        content_type: str = "application/octet-stream",
    ) -> dict[str, Any]:
        files = {"bundle": (filename, content, content_type)}
        return await self._request("POST", "/v1/agents", files=files)

    async def list_sessions(
        self,
        *,
        agent_id: str | None = None,
        after: str | None = None,
        kind: str = "any",
        title_contains: str | None = None,
    ) -> dict[str, Any]:
        """Read one complete provider page, including archived workflow sessions.

        ``title_contains`` asks for titles holding that text in any letter case.
        Servers without title search ignore it and return every session.
        """
        path = f"/v1/sessions?limit=1000&kind={kind}&include_archived=true"
        if agent_id is not None:
            path += f"&agent_id={quote(agent_id, safe='')}"
        if title_contains:
            path += f"&search_query={quote(title_contains, safe='')}&search_scope=title"
        if after:
            path += f"&after={quote(after, safe='')}"
        return await self._request("GET", path)

    async def create_session(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return await self._request("POST", "/v1/sessions", json=dict(payload))

    async def fork_session(
        self, source_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        # Fork has no provider idempotency field. Its owning launch journal
        # reconciles uncertain delivery before another attempt.
        return await self._request_once(
            "POST", f"/v1/sessions/{quote(source_id, safe='')}/fork", json=dict(payload)
        )

    async def update_session(
        self, session_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        return await self._request(
            "PATCH", f"/v1/sessions/{quote(session_id, safe='')}", json=dict(payload)
        )

    async def launch_runner(
        self, host_id: str, *, session_id: str, workspace: str
    ) -> dict[str, Any]:
        return await self._request_once(
            "POST",
            f"/v1/hosts/{quote(host_id, safe='')}/runners",
            json={"session_id": session_id, "workspace": workspace},
        )

    async def get_session(
        self,
        session_id: str,
        *,
        include_items: bool | None = None,
        include_liveness: bool | None = None,
        include_usage: bool | None = None,
        refresh_state: bool | None = None,
    ) -> dict[str, Any]:
        """Read one session, with only the parts its caller needs.

        An option left unset is not sent and keeps Omnigent's default, which is
        everything without a refresh. A skipped part comes back empty or null,
        and ``usage_included`` tells skipped usage from none. Servers without
        these options ignore them, send everything and omit that marker.
        """

        options = {
            "include_items": include_items,
            "include_liveness": include_liveness,
            "include_usage": include_usage,
            "refresh_state": refresh_state,
        }
        return await self._request(
            "GET",
            f"/v1/sessions/{quote(session_id, safe='')}",
            params={
                name: str(value).lower()
                for name, value in options.items()
                if value is not None
            },
        )

    async def list_session_child_sessions(
        self, session_id: str, *, limit: int = 1, descendants: bool = False
    ) -> dict[str, Any]:
        """Read one page of unarchived child sessions, or of their whole subtree."""
        params: dict[str, Any] = {"limit": limit}
        if descendants:
            params["descendants"] = "true"
        return await self._request(
            "GET",
            f"/v1/sessions/{quote(session_id, safe='')}/child_sessions",
            params=params,
        )

    async def list_session_journal(
        self, session_id: str, *, limit: int, **query: str
    ) -> dict[str, Any]:
        """Read one page of a session's task journal (servers with ``session_journal``).

        ``query`` takes the route's ``order``, ``after``, ``before``, ``kind`` and
        ``step``.
        """
        return await self._request(
            "GET",
            f"/v1/sessions/{quote(session_id, safe='')}/journal",
            params={"limit": limit, **query},
        )

    async def list_session_agent_costs(
        self, session_id: str, *, limit: int, after: str | None = None
    ) -> dict[str, Any]:
        """Read one page of display costs for a session and its sub-agents."""
        params: dict[str, Any] = {"limit": limit}
        if after is not None:
            params["after"] = after
        return await self._request(
            "GET",
            f"/v1/sessions/{quote(session_id, safe='')}/agent_costs",
            params=params,
        )

    async def get_session_context_breakdown(self, session_id: str) -> dict[str, Any]:
        """Read Omnigent's estimate of what fills a session's context window."""
        return await self._request(
            "GET", f"/v1/sessions/{quote(session_id, safe='')}/context-breakdown"
        )

    async def list_session_items(
        self, session_id: str, *, after: str | None = None
    ) -> dict[str, Any]:
        """Read one transcript page, newest first."""
        params: dict[str, Any] = {"limit": 1000, "order": "desc"}
        if after:
            params["after"] = after
        return await self._request(
            "GET",
            f"/v1/sessions/{quote(session_id, safe='')}/items",
            params=params,
        )

    async def post_event(
        self,
        session_id: str,
        event: Mapping[str, Any],
    ) -> dict[str, Any]:
        event_payload = dict(event)
        event_type = str(event_payload.get("type") or "").strip()
        return await self._request(
            "POST",
            f"/v1/sessions/{quote(session_id, safe='')}/events",
            json=event_payload,
            request_timeout=(
                self._event_timeout if event_type == "message" else self._timeout
            ),
        )

    async def stream_events(
        self,
        session_id: str,
        *,
        on_admitted: Any | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield SSE events with bounded admission and no admission leakage.

        Cancellation during streaming closes the response (via the ``async
        with`` stream blocks below) and releases the admission slot; response
        errors propagate without retrying here, so neither path leaks
        responses, clients, or admission budget. Admission exhaustion is
        recorded once at the admission boundary, so it is re-raised here
        without a second error recording.
        """

        from moonmind.omnigent.control_plane.metrics import (
            record_concurrency_operation_error,
            record_safely,
        )

        try:
            async with _admitted_stream(on_admitted=on_admitted):
                async for event in self._stream_events_inner(session_id):
                    yield event
        except asyncio.CancelledError:
            record_safely(
                record_concurrency_operation_error,
                operation_class="streaming",
                operation_outcome="cancelled",
            )
            raise
        except OmnigentClientError as exc:
            if getattr(exc, "_omnigent_admission_exhausted", False) or (
                "admission exhausted" in str(exc)
            ):
                raise
            record_safely(
                record_concurrency_operation_error,
                operation_class="streaming",
                operation_outcome="error",
            )
            raise

    async def _stream_events_inner(
        self, session_id: str
    ) -> AsyncIterator[dict[str, Any]]:
        window_started_at = time.monotonic()
        while True:
            try:
                async for event in self._stream_events_once(session_id):
                    self._connect_outage_deadline = None
                    yield event
            except OmnigentClientError as exc:
                if await self._await_transport_outage_retry(
                    exc, window_started_at=window_started_at
                ):
                    continue
                raise
            self._connect_outage_deadline = None
            return

    async def _stream_events_once(
        self, session_id: str
    ) -> AsyncIterator[dict[str, Any]]:
        path = f"/v1/sessions/{quote(session_id, safe='')}/stream"
        if self._client is not None:
            try:
                async with self._client.stream(
                    "GET",
                    f"{self._base}{path}",
                    headers=self._headers(accept="text/event-stream"),
                    **self._auth_options,
                    timeout=self._stream_timeout,
                ) as response:
                    async for event in self._iter_stream_response(response):
                        yield event
            except httpx.PoolTimeout as exc:
                raise OmnigentClientError(
                    self._redact(
                        "Omnigent transport pool exhausted; "
                        f"increase MOONMIND_OMNIGENT_HTTP_MAX_CONNECTIONS: {exc}"
                    ),
                    failure_class="integration_error",
                ) from exc
            except httpx.HTTPError as exc:
                raise OmnigentClientError(
                    self._transport_error_message(exc),
                    failure_class="integration_error",
                ) from exc
            return

        shared = shared_pool_client() if self._transport is None else None
        if shared is not None:
            try:
                async with shared.stream(
                    "GET",
                    f"{self._base}{path}",
                    headers=self._headers(accept="text/event-stream"),
                    **self._auth_options,
                    timeout=self._stream_timeout,
                ) as response:
                    async for event in self._iter_stream_response(response):
                        yield event
            except httpx.PoolTimeout as exc:
                raise OmnigentClientError(
                    self._redact(
                        "Omnigent transport pool exhausted; "
                        f"increase MOONMIND_OMNIGENT_HTTP_MAX_CONNECTIONS: {exc}"
                    ),
                    failure_class="integration_error",
                ) from exc
            except httpx.HTTPError as exc:
                raise OmnigentClientError(
                    self._transport_error_message(exc),
                    failure_class="integration_error",
                ) from exc
            return

        async with httpx.AsyncClient(
            timeout=self._stream_timeout,
            limits=self._limits,
            transport=self._transport,
        ) as client:
            try:
                async with client.stream(
                    "GET",
                    f"{self._base}{path}",
                    headers=self._headers(accept="text/event-stream"),
                    **self._auth_options,
                ) as response:
                    async for event in self._iter_stream_response(response):
                        yield event
            except httpx.PoolTimeout as exc:
                raise OmnigentClientError(
                    self._redact(
                        "Omnigent transport pool exhausted; "
                        f"increase MOONMIND_OMNIGENT_HTTP_MAX_CONNECTIONS: {exc}"
                    ),
                    failure_class="integration_error",
                ) from exc
            except httpx.HTTPError as exc:
                raise OmnigentClientError(
                    self._transport_error_message(exc),
                    failure_class="integration_error",
                ) from exc

    async def _iter_stream_response(
        self,
        response: httpx.Response,
    ) -> AsyncIterator[dict[str, Any]]:
        if response.status_code < 200 or response.status_code >= 300:
            body = (await response.aread()).decode(
                "utf-8",
                errors="replace",
            )
            raise self._error_from_response(response.status_code, body)
        pending = bytearray()
        line_start = 0
        # Keep HTTPX's immediate delivery: specifying chunk_size would retain
        # small live frames until that many bytes arrive or the stream ends.
        async for chunk in response.aiter_bytes():
            for start in range(0, len(chunk), _SSE_PROCESS_CHUNK_BYTES):
                pending.extend(chunk[start : start + _SSE_PROCESS_CHUNK_BYTES])
                while True:
                    newline = pending.find(b"\n", line_start)
                    if newline < 0:
                        break
                    if newline - line_start > _MAX_SSE_LINE_BYTES:
                        raise OmnigentClientError(
                            "Omnigent SSE frame exceeds bounded line size",
                            failure_class="integration_error",
                        )
                    blank = newline == line_start or (
                        newline == line_start + 1 and pending[line_start] == 13
                    )
                    if blank:
                        # Transfer the bounded frame; only the current local
                        # slice's remainder needs copying into the next buffer.
                        frame = pending
                        pending = frame[newline + 1 :]
                        del frame[line_start:]
                        line_start = 0
                        for event in _iter_validated_sse_frame(frame):
                            yield event
                        del frame
                    else:
                        # Metadata and data share one finite wire-frame budget.
                        # Retain raw bytes until its delimiter validates the
                        # full frame before a terminal consumer can stop reading.
                        line_start = newline + 1
                        if line_start > _MAX_SSE_LINE_BYTES:
                            raise OmnigentClientError(
                                "Omnigent SSE frame exceeds bounded frame size",
                                failure_class="integration_error",
                            )
                # Drain complete frames before bounding the residual. Local
                # slices bound pending growth to the ceiling plus 64 KiB. A
                # lone tail CR may be a blank CRLF delimiter split across reads.
                if len(pending) > _MAX_SSE_LINE_BYTES and pending[line_start:] != b"\r":
                    raise OmnigentClientError(
                        "Omnigent SSE frame exceeds bounded frame size",
                        failure_class="integration_error",
                    )
        if pending:
            if len(pending) > _MAX_SSE_LINE_BYTES and pending[line_start:] != b"\r":
                raise OmnigentClientError(
                    "Omnigent SSE frame exceeds bounded frame size",
                    failure_class="integration_error",
                )
            # Preserve bounded EOF compatibility only after the transport has
            # ended, so no unread suffix can invalidate an emitted terminal.
            for event in _iter_validated_sse_frame(pending):
                yield event

    async def resolve_elicitation(
        self,
        session_id: str,
        elicitation_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/v1/sessions/"
            f"{quote(session_id, safe='')}/elicitations/"
            f"{quote(elicitation_id, safe='')}/resolve",
            json=dict(payload),
        )

    # The resource readers below stop at ``max_bytes`` of content while a response
    # arrives. ``on_read`` learns of every byte count as it is received, so that
    # a caller can also account for reads that are retried, cut off or refused. It
    # can stop a read by raising ``OmnigentResourceTooLargeError``.

    async def list_changed_files(
        self,
        session_id: str,
        *,
        max_bytes: int = _MAX_RESOURCE_BYTES,
        on_read: Callable[[int], None] | None = None,
    ) -> dict[str, Any]:
        return await self._request_listing(
            f"/v1/sessions/{quote(session_id, safe='')}"
            "/resources/environments/default/changes",
            max_bytes=max_bytes,
            on_read=on_read,
        )

    async def list_workspace_files(
        self,
        session_id: str,
        *,
        limit: int | None = None,
        after: str | None = None,
        max_bytes: int = _MAX_RESOURCE_BYTES,
        on_read: Callable[[int], None] | None = None,
    ) -> dict[str, Any]:
        """Read one page of the workspace root, 20 entries unless asked for more."""
        return await self._request_listing(
            f"/v1/sessions/{quote(session_id, safe='')}"
            "/resources/environments/default/filesystem",
            max_bytes=max_bytes,
            on_read=on_read,
            **_page_params(limit, after),
        )

    async def get_workspace_file(
        self,
        session_id: str,
        path: str,
        *,
        max_bytes: int = _MAX_RESOURCE_BYTES,
        on_read: Callable[[int], None] | None = None,
        workspace_only: bool = False,
    ) -> bytes:
        def body_limit(response: httpx.Response) -> int:
            if workspace_only:
                # The pinned server defaults an owner-authenticated relative
                # read to reach scope, which can follow outward symlinks.
                # Require its explicit scope acknowledgment before the first
                # byte; old hosts that ignore the parameter fail closed.
                scope = response.headers.get("X-Omnigent-File-Scope", "")
                disposition = response.headers.get("content-disposition", "").partition(";")[0]
                if scope.strip().lower() != "workspace" or disposition.strip().lower() != "attachment":
                    raise OmnigentClientError(
                        "Omnigent did not acknowledge a workspace-confined raw download",
                        failure_class="integration_error",
                    )
                return max_bytes
            if not _is_json_resource_response(response):
                return max_bytes
            # A JSON preview is larger than the content it carries: base64 adds
            # a third, and an escape such as \u0001 takes six bytes for one.
            # The rest is room for its other fields.
            return 6 * max_bytes + 64 * 1024

        response = await self._request_resource(
            f"/v1/sessions/{quote(session_id, safe='')}"
            "/resources/environments/default/filesystem/"
            f"{quote(path, safe='')}?download=true"
            + ("&scope=workspace" if workspace_only else ""),
            body_limit=body_limit,
            on_read=on_read,
        )

        # Attachments (including JSON files) and legacy byte resources are
        # opaque. Older stock servers ignore download and return a JSON preview.
        if not _is_json_resource_response(response):
            return response.content
        try:
            # Do not use _request(): diagnostic redaction would mutate data.
            envelope = response.json()
            if not isinstance(envelope, dict):
                raise TypeError("unexpected resource shape")
            if envelope.get("object") != "session.environment.filesystem.file_content":
                raise ValueError("unexpected resource type")
            if envelope.get("path") != path:
                raise ValueError("mismatched resource path")
            if envelope.get("truncated") is not False:
                raise ValueError("incomplete content")
            encoded = envelope["content"]
            if not isinstance(encoded, str):
                raise TypeError("invalid content")
            if envelope.get("encoding") == "utf-8":
                decoded = encoded.encode("utf-8")
            elif envelope.get("encoding") == "base64":
                decoded = base64.b64decode(encoded, validate=True)
            else:
                raise ValueError("unknown encoding")
            expected_bytes = envelope["bytes"]
            if type(expected_bytes) is not int or expected_bytes != len(decoded):
                raise ValueError("invalid byte length")
        except (KeyError, TypeError, ValueError, UnicodeError, binascii.Error) as exc:
            raise OmnigentClientError(
                "Omnigent workspace file envelope is malformed or truncated",
                failure_class="integration_error",
            ) from exc
        if len(decoded) > max_bytes:
            raise OmnigentResourceTooLargeError(max_bytes)
        return decoded

    async def get_workspace_diff(
        self,
        session_id: str,
        path: str,
        *,
        max_bytes: int = _MAX_RESOURCE_BYTES,
        on_read: Callable[[int], None] | None = None,
    ) -> bytes:
        def body_limit(response: httpx.Response) -> int:
            if _is_json_resource_response(response):
                # Stock before/after is a bounded, lossy comparison with no
                # complete patch guarantee, so its body is not worth reading.
                # Existing capture records this as unavailable.
                raise OmnigentPatchUnsupportedError(
                    "Omnigent workspace comparison is not a complete patch",
                    failure_class="integration_error",
                )
            return max_bytes

        response = await self._request_resource(
            f"/v1/sessions/{quote(session_id, safe='')}"
            "/resources/environments/default/diff/"
            f"{quote(path, safe='')}",
            body_limit=body_limit,
            on_read=on_read,
        )
        return response.content

    async def list_session_files(
        self,
        session_id: str,
        *,
        limit: int | None = None,
        after: str | None = None,
        max_bytes: int = _MAX_RESOURCE_BYTES,
        on_read: Callable[[int], None] | None = None,
    ) -> dict[str, Any]:
        """Read one page of session files, 20 entries unless asked for more."""
        return await self._request_listing(
            f"/v1/sessions/{quote(session_id, safe='')}/resources/files",
            max_bytes=max_bytes,
            on_read=on_read,
            **_page_params(limit, after),
        )

    async def get_session_file_content(
        self,
        session_id: str,
        file_id: str,
        *,
        max_bytes: int = _MAX_RESOURCE_BYTES,
        on_read: Callable[[int], None] | None = None,
    ) -> bytes:
        response = await self._request_resource(
            f"/v1/sessions/{quote(session_id, safe='')}/resources/files/"
            f"{quote(file_id, safe='')}/content",
            body_limit=lambda _response: max_bytes,
            on_read=on_read,
        )
        return response.content

    async def interrupt(self, session_id: str) -> dict[str, Any]:
        return await self.post_event(session_id, {"type": "interrupt"})

    async def stop_session(self, session_id: str) -> dict[str, Any]:
        return await self.post_event(session_id, {"type": "stop_session"})

    async def delete_session(
        self,
        session_id: str,
        *,
        delete_branch: bool = False,
    ) -> dict[str, Any]:
        query = "?delete_branch=true" if delete_branch else "?delete_branch=false"
        return await self._request(
            "DELETE",
            f"/v1/sessions/{quote(session_id, safe='')}{query}",
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        request_timeout: httpx.Timeout | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        window_started_at = time.monotonic()
        while True:
            try:
                result = await self._request_once(
                    method, path, request_timeout=request_timeout, **kwargs
                )
            except OmnigentClientError as exc:
                if await self._await_transport_outage_retry(
                    exc, window_started_at=window_started_at, method=method
                ):
                    continue
                raise
            self._connect_outage_deadline = None
            return result

    async def _request_once(
        self,
        method: str,
        path: str,
        *,
        request_timeout: httpx.Timeout | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        timeout = request_timeout or self._timeout
        if self._client is not None:
            try:
                response = await self._client.request(
                    method,
                    f"{self._base}{path}",
                    headers=self._headers(),
                    **self._auth_options,
                    timeout=timeout,
                    **kwargs,
                )
            except httpx.PoolTimeout as exc:
                raise OmnigentClientError(
                    self._redact(
                        "Omnigent transport pool exhausted; "
                        f"increase MOONMIND_OMNIGENT_HTTP_MAX_CONNECTIONS: {exc}"
                    ),
                    failure_class="integration_error",
                ) from exc
            except httpx.HTTPError as exc:
                raise OmnigentClientError(
                    self._transport_error_message(exc),
                    failure_class="integration_error",
                ) from exc
            return self._parse_json_response(response, path=path)

        shared = shared_pool_client() if self._transport is None else None
        if shared is not None:
            try:
                response = await shared.request(
                    method,
                    f"{self._base}{path}",
                    headers=self._headers(),
                    **self._auth_options,
                    timeout=timeout,
                    **kwargs,
                )
            except httpx.PoolTimeout as exc:
                raise OmnigentClientError(
                    self._redact(
                        "Omnigent transport pool exhausted; "
                        f"increase MOONMIND_OMNIGENT_HTTP_MAX_CONNECTIONS: {exc}"
                    ),
                    failure_class="integration_error",
                ) from exc
            except httpx.HTTPError as exc:
                raise OmnigentClientError(
                    self._transport_error_message(exc),
                    failure_class="integration_error",
                ) from exc
            return self._parse_json_response(response, path=path)

        async with httpx.AsyncClient(
            timeout=timeout,
            limits=self._limits,
            transport=self._transport,
        ) as client:
            try:
                response = await client.request(
                    method,
                    f"{self._base}{path}",
                    headers=self._headers(),
                    **self._auth_options,
                    **kwargs,
                )
            except httpx.PoolTimeout as exc:
                raise OmnigentClientError(
                    self._redact(
                        "Omnigent transport pool exhausted; "
                        f"increase MOONMIND_OMNIGENT_HTTP_MAX_CONNECTIONS: {exc}"
                    ),
                    failure_class="integration_error",
                ) from exc
            except httpx.HTTPError as exc:
                raise OmnigentClientError(
                    self._transport_error_message(exc),
                    failure_class="integration_error",
                ) from exc
        return self._parse_json_response(response, path=path)

    def _parse_json_response(
        self, response: httpx.Response, *, path: str = ""
    ) -> dict[str, Any]:
        if response.status_code < 200 or response.status_code >= 300:
            raise self._error_from_response(response.status_code, response.text)
        if not response.content:
            return {}
        try:
            parsed = response.json()
        except json.JSONDecodeError:
            return {"body": self._redact(response.text)}
        if isinstance(parsed, Mapping):
            if path == "/v1/harnesses":
                return _redact_harness_catalog(parsed)
            return dict(redact_sensitive_payload(parsed))
        return {"body": redact_sensitive_payload(parsed)}

    async def _request_listing(
        self,
        path: str,
        *,
        max_bytes: int,
        on_read: Callable[[int], None] | None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        return self._parse_json_response(
            await self._request_resource(
                path,
                body_limit=lambda _response: max_bytes,
                on_read=on_read,
                **kwargs,
            )
        )

    async def _request_resource(self, path: str, **kwargs: Any) -> httpx.Response:
        window_started_at = time.monotonic()
        while True:
            try:
                response = await self._request_resource_once(path, **kwargs)
            except OmnigentClientError as exc:
                if await self._await_transport_outage_retry(
                    exc, window_started_at=window_started_at, method="GET"
                ):
                    continue
                raise
            self._connect_outage_deadline = None
            return response

    async def _request_resource_once(
        self,
        path: str,
        *,
        body_limit: Callable[[httpx.Response], int],
        on_read: Callable[[int], None] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Read one resource without holding more of it than ``body_limit`` allows.

        The limit may depend on the response headers, and a ``body_limit`` that
        raises refuses the body unread.
        """

        async with self._open_resource(path, **kwargs) as response:
            if 200 <= response.status_code < 300:
                body = await _read_bounded(response, body_limit(response), on_read)
            else:
                try:
                    body = await _read_bounded(
                        response, _MAX_RESOURCE_ERROR_BYTES, on_read
                    )
                except OmnigentClientError as exc:
                    # The status still says what failed.
                    body = str(exc).encode()
            result = httpx.Response(
                response.status_code,
                headers=[
                    (name, response.headers[name])
                    for name in ("content-type", "content-disposition")
                    if name in response.headers
                ],
                content=body,
            )
        if not result.is_success:
            raise self._error_from_response(result.status_code, result.text)
        return result

    @asynccontextmanager
    async def _open_resource(
        self, path: str, **kwargs: Any
    ) -> AsyncIterator[httpx.Response]:
        """Yield a response with its body unread, and close it on the way out."""

        # HTTPX offers compression by default, which hides a body's real size.
        headers = httpx.Headers(self._headers())
        headers["Accept-Encoding"] = "identity"
        async with AsyncExitStack() as owned:
            client = self._client
            if client is None and self._transport is None:
                client = shared_pool_client()
            if client is None:
                client = await owned.enter_async_context(
                    httpx.AsyncClient(limits=self._limits, transport=self._transport)
                )
            try:
                async with client.stream(
                    "GET",
                    f"{self._base}{path}",
                    headers=headers,
                    **self._auth_options,
                    timeout=self._timeout,
                    **kwargs,
                ) as response:
                    yield response
            except httpx.PoolTimeout as exc:
                raise OmnigentClientError(
                    self._redact(
                        "Omnigent transport pool exhausted; "
                        f"increase MOONMIND_OMNIGENT_HTTP_MAX_CONNECTIONS: {exc}"
                    ),
                    failure_class="integration_error",
                ) from exc
            except httpx.HTTPError as exc:
                raise OmnigentClientError(
                    self._transport_error_message(exc),
                    failure_class="integration_error",
                ) from exc

    def _error_from_response(self, status_code: int, body: str) -> OmnigentClientError:
        response_body: Any
        try:
            response_body = json.loads(body)
        except json.JSONDecodeError:
            response_body = body[:4096]
        response_body = _scrub_payload_with_redactor(
            redact_sensitive_payload(response_body),
            redactor=self._redactor,
        )
        return OmnigentClientError(
            self._redact(f"Omnigent HTTP {status_code}"),
            status_code=status_code,
            response_body=response_body,
            failure_class=classify_omnigent_http_status(status_code),
        )

    def _redact(self, value: str) -> str:
        return redact_sensitive_text(self._redactor.scrub(value))

    async def _await_transport_outage_retry(
        self,
        exc: OmnigentClientError,
        *,
        window_started_at: float | None = None,
        method: str | None = None,
    ) -> bool:
        """Bound safe observation retries by the existing outage window.

        Failed connects precede delivery. A broken GET response can also be
        reread, but a delivered write is never replayed. A partially consumed
        live-tail stream has no replay cursor and is left to its caller's
        snapshot reconciliation. HTTP error responses remain authoritative.
        The window is anchored at the first attempt, not the first failure.
        """

        safe_read_failure = method == "GET" and isinstance(
            exc.__cause__, (httpx.ReadError, httpx.RemoteProtocolError)
        )
        if (
            not isinstance(exc.__cause__, _CONNECT_OUTAGE_ERRORS)
            and not safe_read_failure
        ):
            self._connect_outage_deadline = None
            return False
        if self._connect_outage_grace_seconds <= 0:
            return False
        now = time.monotonic()
        if self._connect_outage_deadline is None:
            anchored_start = (
                float(window_started_at) if window_started_at is not None else now
            )
            self._connect_outage_deadline = (
                anchored_start + self._connect_outage_grace_seconds
            )
        remaining = self._connect_outage_deadline - now
        if remaining <= 0:
            return False
        await asyncio.sleep(min(_CONNECT_OUTAGE_RETRY_INTERVAL_SECONDS, remaining))
        return True

    def _transport_error_message(self, exc: httpx.HTTPError) -> str:
        """Return a useful redacted message even for empty httpx timeout text."""

        if isinstance(exc, OmnigentMachineTokenError):
            return self._redact(str(exc))
        detail = str(exc).strip() or type(exc).__name__
        return self._redact(f"Omnigent transport error: {detail}")


def _page_params(limit: int | None, after: str | None) -> dict[str, Any]:
    params = {"limit": limit, "after": after}
    params = {key: value for key, value in params.items() if value}
    return {"params": params} if params else {}


async def _read_bounded(
    response: httpx.Response,
    max_bytes: int,
    on_read: Callable[[int], None] | None = None,
) -> bytes:
    """Return the decoded body, or raise as soon as it exceeds ``max_bytes``.

    This inflates compressed bodies itself. ``aiter_bytes`` inflates each network
    chunk whole, so 64 KiB received can become 64 MiB before its length is seen.
    """

    encoding = response.headers.get("content-encoding", "").strip().lower()
    inflater = None
    if encoding in {"gzip", "x-gzip", "deflate"}:
        inflater = zlib.decompressobj(zlib.MAX_WBITS | 32)
    elif encoding not in {"", "identity"}:
        raise OmnigentClientError(
            "Omnigent answered with an unsupported content encoding",
            failure_class="integration_error",
        )
    declared = response.headers.get("content-length", "")
    if inflater is None and declared.isdecimal() and int(declared) > max_bytes:
        raise OmnigentResourceTooLargeError(max_bytes)
    body = bytearray()
    try:
        # ``aiter_raw`` would refuse a response that was built with its body.
        async for chunk in response.stream:
            if inflater is not None:
                chunk = inflater.decompress(chunk, max_bytes + 1 - len(body))
            if on_read is not None:
                on_read(len(chunk))
            if len(body) + len(chunk) > max_bytes:
                raise OmnigentResourceTooLargeError(max_bytes)
            body += chunk
            if inflater is not None and inflater.unused_data:
                raise zlib.error("data after the end of the compressed body")
        if inflater is not None and not inflater.eof:
            raise zlib.error("compressed body ended early")
    except zlib.error as exc:
        raise OmnigentClientError(
            f"Omnigent sent a malformed compressed response: {exc}",
            failure_class="integration_error",
        ) from exc
    return bytes(body)


def _is_json_resource_response(response: httpx.Response) -> bool:
    """Distinguish protocol JSON from raw downloads using HTTP metadata."""

    disposition = response.headers.get("content-disposition", "").partition(";")[0]
    media_type = response.headers.get("content-type", "").partition(";")[0]
    return (
        disposition.strip().lower() != "attachment"
        and media_type.strip().lower() == "application/json"
    )


def _iter_validated_sse_frame(frame: bytes | bytearray) -> Iterable[dict[str, Any]]:
    """Validate every data line before yielding, without retaining parsed rows."""

    # Only data lines can be malformed, so an ordinary frame with one of them has
    # nothing left to check once that line is parsed. Several lines are parsed
    # twice, because holding every parsed row can cost far more than the frame.
    data_lines = frame.startswith(b"data:") + frame.count(b"\ndata:")
    for emit in (False, True) if data_lines > 1 else (True,):
        start = 0
        while start < len(frame):
            newline = frame.find(b"\n", start)
            end = newline if newline >= 0 else len(frame)
            event = parse_sse_line(frame[start:end].decode("utf-8", errors="replace"))
            start = end + 1
            if emit and event is not None:
                yield event
            event = None


def parse_sse_line(line: str) -> dict[str, Any] | None:
    """Parse one Omnigent SSE data line for tests and stream consumption."""

    if not line or line.startswith(":") or not line.startswith("data:"):
        return None
    data = line[5:].strip()
    if not data or data == "[DONE]":
        return None
    try:
        parsed = json.loads(data)
    except json.JSONDecodeError as exc:
        raise OmnigentClientError(
            "Malformed Omnigent SSE frame",
            failure_class="integration_error",
        ) from exc
    if not isinstance(parsed, Mapping):
        raise OmnigentClientError(
            "Malformed Omnigent SSE frame",
            failure_class="integration_error",
        )
    return dict(redact_sensitive_payload(parsed))


def _scrub_payload_with_redactor(payload: Any, *, redactor: SecretRedactor) -> Any:
    if isinstance(payload, str):
        return redactor.scrub(payload)
    if isinstance(payload, Mapping):
        return {
            str(key): _scrub_payload_with_redactor(value, redactor=redactor)
            for key, value in payload.items()
        }
    if isinstance(payload, list):
        return [
            _scrub_payload_with_redactor(item, redactor=redactor) for item in payload
        ]
    return payload


__all__ = [
    "DEFAULT_MAX_CONCURRENT_STREAMS",
    "DEFAULT_STREAM_ADMISSION_TIMEOUT_SECONDS",
    "STREAM_ADMISSION_ENV",
    "STREAM_ADMISSION_TIMEOUT_ENV",
    "OmnigentClientError",
    "OmnigentHttpClient",
    "SessionProcessHomeCheck",
    "aclose_shared_pool_client",
    "default_omnigent_pool_limits",
    "init_shared_pool_client",
    "parse_sse_line",
    "pooled_http_client",
    "reset_stream_admission_for_tests",
    "shared_pool_client",
    "stream_admission_limit",
    "stream_admission_timeout_seconds",
    "wait_for_stream_admission_slot",
]
