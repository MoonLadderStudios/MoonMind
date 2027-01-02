"""FastAPI integration for the operator-admission boundary (#4347).

Thin adapter over :mod:`moonmind.security.operator_admission` (the owning
boundary). No ``User`` table, session store, or account-lifecycle imports
appear on this path: admission is transport + trusted-ingress proof only.

:func:`require_operator` is the strict dependency for operator HTTP routes
(queries, mutations, artifact previews/downloads, SSE, chat controls).
"""

from __future__ import annotations

import ipaddress
import logging
import os
from pathlib import Path

from fastapi import HTTPException, Request

from moonmind.security.operator_admission import (
    OperatorAdmission,
    OperatorAdmissionError,
    login_mode_enabled,
    resolve_operator_admission,
)

logger = logging.getLogger(__name__)


def _http_exception(exc: OperatorAdmissionError) -> HTTPException:
    logger.info(
        "auth_event boundary=operator reason=denial code=%s status=%s",
        exc.code,
        exc.http_status,
    )
    if exc.http_status == 403:
        return HTTPException(status_code=403, detail={"code": exc.code})
    if exc.http_status == 503:
        return HTTPException(
            status_code=503, detail={"code": exc.code, "message": exc.detail}
        )
    return HTTPException(status_code=exc.http_status, detail={"code": exc.code})


def _request_inputs(request: Request) -> dict:
    headers = dict(request.headers)
    client_host = request.client.host if request.client else None
    return {
        "client_host": client_host,
        "host_header": request.headers.get("host"),
        "method": request.method or "GET",
        "headers": headers,
        "local_host_gateway": _local_compose_host_gateway(),
        "direct_backend_peer": _is_direct_backend_peer(client_host),
    }


def _is_loopback_publish_host(publish_host: str) -> bool:
    host = publish_host.strip().strip("[]")
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _container_routes() -> tuple[str | None, tuple] | None:
    """Return this container's default gateway and directly connected networks.

    ``None`` outside a Compose container. Unreadable routing returns no
    gateway and a catch-all network so every peer counts as a backend peer.
    """
    if (
        not os.environ.get("MOONMIND_DEPLOYMENT_PROJECT_NAME")
        or not Path("/.dockerenv").is_file()
    ):
        return None
    gateways: set[str] = set()
    networks = []
    try:
        for line in Path("/proc/net/route").read_text().splitlines()[1:]:
            fields = line.split()
            if len(fields) < 8 or not int(fields[3], 16) & 1:
                continue
            address = ipaddress.IPv4Address(bytes.fromhex(fields[1])[::-1])
            mask = ipaddress.IPv4Address(bytes.fromhex(fields[7])[::-1])
            if int(fields[3], 16) & 2:
                if fields[1] == "00000000" and fields[7] == "00000000":
                    gateways.add(
                        str(ipaddress.IPv4Address(bytes.fromhex(fields[2])[::-1]))
                    )
            elif int(mask):
                networks.append(ipaddress.ip_network(f"{address}/{mask}"))
    except (OSError, ValueError):
        return None, (ipaddress.ip_network("0.0.0.0/0"), ipaddress.ip_network("::/0"))
    gateway = next(iter(gateways)) if len(gateways) == 1 else None
    return gateway, tuple(networks)


def _local_compose_host_gateway() -> str | None:
    """Identify the Docker host peer for this instance's loopback publication.

    Docker port publication arrives from the host gateway, not 127.0.0.1.
    Trust only the container's single kernel default gateway, and only for a
    Compose deployment configured to publish loopback. Ordinary bridge peers
    and caller-supplied forwarding headers provide no such proof. Host-native
    servers and ambiguous/unreadable container routing remain loopback-only.
    """
    if not _is_loopback_publish_host(os.environ.get("MOONMIND_API_PUBLISH_HOST", "")):
        return None
    routes = _container_routes()
    return routes[0] if routes else None


def _is_direct_backend_peer(client_host: str | None) -> bool:
    """Whether a peer reached the API over the container's own networks.

    Published-port traffic arrives with its real address or, from the host,
    as the default gateway. Other peers on a connected network (workers
    calling ``http://api:8000``) never traversed the operator's publication.
    """
    routes = _container_routes()
    if routes is None:
        return False
    gateway, networks = routes
    try:
        peer = ipaddress.ip_address(
            (client_host or "").strip().strip("[]").split("%")[0]
        )
    except ValueError:
        return True
    if gateway and str(peer) == gateway:
        return False
    return any(peer.version == net.version and peer in net for net in networks)


async def require_operator(request: Request) -> OperatorAdmission:
    """Strict operator boundary: every operator-facing path resolves here."""
    try:
        admission = resolve_operator_admission(**_request_inputs(request))
        # The staged account bridge is not an admission authority yet. Never
        # let an accidental capability toggle fall back to the shared operator.
        if login_mode_enabled():
            raise OperatorAdmissionError("unavailable", "Sign-in is not qualified")
        return admission
    except OperatorAdmissionError as exc:
        raise _http_exception(exc) from exc
