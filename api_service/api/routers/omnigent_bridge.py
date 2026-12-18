"""Omnigent Bridge Session API Facade (proxy mode).

MM-1155 (source: MM-1140): expose/proxy the Omnigent-shaped session routes
described in ``docs/Omnigent/OmnigentBridge.md`` (§4.1, §5.1, §8) at the
configured mount path. This router is the Session API Facade; the durable
create/attach/validate/forward behavior lives in
``moonmind.omnigent.bridge_proxy`` (the Host Protocol Facade/Proxy).

In proxy mode the facade forwards to a stock Omnigent Server. It authenticates
the MoonMind principal, validates workflow ownership for session creation, and
maps bridge failure classes onto HTTP status codes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated, Any, Literal, NamedTuple, TypeVar
from uuid import uuid4

from moonmind.workflows.temporal.artifacts import ArtifactAccessContext


import aiohttp
import httpx
from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import ClientDisconnect

from api_service.api.execution_principal import (
    execution_principal_dependency,
    resolve_execution_principal,
)
from api_service.api.routers.executions import _get_service as _get_execution_service
from api_service.api.routers.omnigent_bridge_composition import (
    OmnigentBridgeModeUnsupportedError,
    build_bridge_session_proxy,
    build_bridge_session_store,
    probe_embedded_transport_drain,
    project_upstream_inventory,
    project_upstream_inventory_failure,
    resolve_default_bridge_policy_snapshot,
)
from api_service.api.workflow_chat_access import (
    get_workflow_chat_access,
    revalidate_workflow_chat_access,
    workflow_chat_actor,
    workflow_chat_stream_timeout,
)
from api_service.auth_providers import (
    bounded_operator_stream,
    get_instance_access,
    instance_operator_principal,
)
from api_service.db.base import get_async_session
from api_service.retrieval_capabilities import RetrievalCapabilityRegistry


def get_capability_registry(request: Request) -> RetrievalCapabilityRegistry:
    """Return the process-cached drain-only retrieval-authority registry.

    MoonLadderStudios/MoonMind#4192: relocated here from the retired
    ``retrieval_gateway`` router. MoonLadderStudios/MoonMind#4107: new
    issuance is retired; the bridge keeps only scoped session-authority
    drain (revocation on session teardown) plus historical-evidence reads
    for already-issued capabilities. No retrieval query or issuance path
    remains. Historical state drainage beyond scoped revocation is owned by
    the epic cutover issue.
    """

    registry = getattr(request.app.state, "retrieval_capability_registry", None)
    if registry is None:
        registry = RetrievalCapabilityRegistry()
        request.app.state.retrieval_capability_registry = registry
    return registry
from api_service.db.base import async_session_maker
from api_service.services.omnigent_policies import PolicyConflict, PolicyNotFound
from moonmind.omnigent.bridge_artifacts import (
    OMNIGENT_SNAPSHOT_ITEM_LIMIT,
    TRANSCRIPT_UNVERIFIED,
    LocalOmnigentArtifactGateway,
    OmnigentArtifactError,
    TemporalOmnigentArtifactGateway,
    saved_transcript_gap,
)
from moonmind.omnigent.bridge_config import (
    EMBEDDED_TRANSPORT_RETIRED_CODE,
    EMBEDDED_TRANSPORT_RETIRED_MESSAGE,
    HOST_PROTOCOL_MODE_EMBEDDED,
    HOST_PROTOCOL_MODE_PROXY,
    OmnigentBridgeConfig,
    embedded_transport_retirement,
    resolve_bridge_config,
)

# Historical decoding has no transport, credential or launch dependencies.
from moonmind.omnigent.embedded_drain import (
    decode_embedded_retained_session,
)

from moonmind.omnigent.bridge_events import (
    TEXT_PREVIEW_MAX_CHARS,
    TURN_TERMINAL_EVENT_TYPES,
)
from moonmind.omnigent.bridge_proxy import (
    BridgePrincipalBinding,
    BridgeSessionCreateRequest,
    BridgeSessionEventRequest,
    OmnigentBridgeError,
    OmnigentBridgeSessionProxy,
)
from moonmind.omnigent.bridge_store import (
    BRIDGE_EVENT_JOURNAL_KEY,
    PROVIDER_SESSION_DELETED_KEY,
    SESSION_CREATED_EVENT_TYPE,
    BridgeProjectionAmbiguousError,
    OmnigentBridgeSessionStore,
)
from moonmind.omnigent.child_sessions import (
    CHILD_LISTING_LIMIT,
    chat_child_sessions,
    live_child_sessions,
    saved_child_sessions,
)
from moonmind.omnigent.control_plane.turn_sources import TurnSource
from moonmind.omnigent.effective_capabilities import (
    CAPABILITY_NAMES,
    EffectiveCapabilitySet,
    caller_capabilities_for_bridge,
    resolve_bridge_row_capabilities,
)

from moonmind.omnigent.machine_client import bearer_token
from moonmind.omnigent.native_outbound_scan import (
    NativeScanBlockedError,
    NativeScanEnforcementError,
    NativeScanEvidence,
    NativeScanSurface,
    canonical_payload_digest,
    scan_native_outbound,
)
from moonmind.omnigent.native_ui import (
    NATIVE_UI_MOUNT_PREFIX,
    NATIVE_UI_ROUTE_FEATURE_VERSION,
    native_ui_unavailable_reason,
    scoped_api_base,
)
from moonmind.omnigent.native_ui_compat import (
    CODE_COMPAT_REVIEW_REQUIRED,
    CODE_TRANSPORT_UNSUPPORTED,
    CODE_WS_SUBPROTOCOL_REJECTED,
    DISPOSITION_SERVED,
    NATIVE_HTTP_PRECONDITIONS,
    NativeUiCompatibilityError,
    classify_native_ui_http,
    classify_native_ui_websocket,
    negotiate_ws_subprotocol,
    upstream_http_path,
    upstream_websocket_path,
    validate_native_ui_http_fields,
)
from moonmind.omnigent.session_breakdowns import (
    BreakdownQueryError,
    agent_cost_query,
    chat_agent_costs,
    chat_context_breakdown,
    read_agent_cost_tree,
)
from moonmind.omnigent.session_journal import (
    JournalQueryError,
    chat_journal_page,
    journal_query,
)
from moonmind.omnigent.settings import (
    OMNIGENT_DISABLED_MESSAGE,
    build_omnigent_gate,
    resolved_api_token,
    resolved_machine_principal,
    resolved_native_ui_serving_enabled,
    resolved_server_url,
)
from moonmind.omnigent.workflow_chat_facade import (
    CAP_READ_RESOURCES,
    CAP_RESOLVE_ELICITATION,
    CAP_VIEW_SUBAGENTS,
    CODE_BINDING_UNKNOWN,
    CODE_BREAKDOWN_ABANDONED,
    CODE_BREAKDOWN_EXPIRED,
    CODE_BREAKDOWN_UNAVAILABLE,
    CODE_BREAKDOWN_UNSUPPORTED,
    CODE_CHILD_SESSIONS_UNAVAILABLE,
    CODE_CHILD_SESSIONS_UNSUPPORTED,
    CODE_CONTENT_BLOCKED,
    CODE_ENFORCEMENT_UNAVAILABLE,
    CODE_IDEMPOTENCY_CONFLICT,
    CODE_JOURNAL_EXPIRED,
    CODE_JOURNAL_STALE_CURSOR,
    CODE_JOURNAL_UNAVAILABLE,
    CODE_JOURNAL_UNSUPPORTED,
    CODE_MALFORMED_PAYLOAD,
    CODE_OPERATION_DENIED,
    CODE_PAYLOAD_TOO_LARGE,
    CODE_ROUTE_NOT_ALLOWLISTED,
    CODE_SESSION_NOT_READY,
    CODE_SESSION_READ_ONLY,
    CODE_SESSION_SUBSTITUTION,
    CODE_UNSUPPORTED_MEDIA_TYPE,
    WorkflowChatFacadeError,
    assert_no_identity_substitution,
    is_read_only,
    match_facade_operation,
    required_capability_for_event,
)
from moonmind.security.operator_admission import OperatorAdmission
from moonmind.security.run_access import RunAccess, may_access_run, owns_run
from moonmind.workflows.adapters.omnigent_agent_adapter import OmnigentAgentSelection

logger = logging.getLogger(__name__)

# The bridge is exposed at the operator-declared mount path (OB-§6, §21.1). The
# route table and enablement are read from the operator-declared declarative
# bridge configuration (OMNIGENT_BRIDGE_CONFIG_PATH) before routes are mounted,
# so a deployment that disables the bridge, selects a non-proxy mode, or mounts
# at a custom path is honored rather than always exposing the default surface.
_BRIDGE_CONFIG = resolve_bridge_config()
_ROUTES = _BRIDGE_CONFIG.public_api.routes

OMNIGENT_BRIDGE_MOUNT_PATH = _BRIDGE_CONFIG.public_api.mount_path


def get_bridge_config() -> OmnigentBridgeConfig:
    """Return the resolved, immutable bridge configuration."""

    return _BRIDGE_CONFIG


router = APIRouter(tags=["Omnigent Bridge"])

_FAILURE_CLASS_STATUS = {
    "user_error": status.HTTP_400_BAD_REQUEST,
    "integration_error": status.HTTP_502_BAD_GATEWAY,
    "system_error": status.HTTP_500_INTERNAL_SERVER_ERROR,
}

_WORKFLOW_ID_LABEL = "moonmind.workflow_id"
_AGENT_RUN_ID_LABEL = "moonmind.agent_run_id"
_CORRELATION_ID_LABEL = "moonmind.correlation_id"
_IDEMPOTENCY_KEY_LABEL = "moonmind.idempotency_key"


class OmnigentPublicErrorDetail(BaseModel):
    """Stable error detail shared by proxy and embedded public routes."""

    model_config = ConfigDict(extra="allow")
    code: str
    message: str | None = None


class OmnigentPublicErrorResponse(BaseModel):
    detail: OmnigentPublicErrorDetail


class HostAuthProfilePutRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    profile_id: str = Field(alias="profileId", min_length=1, max_length=128)
    current_secret_ref: str = Field(alias="currentSecretRef", min_length=1)
    current_generation: int = Field(1, alias="currentGeneration", ge=1)


class HostAuthRotateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    new_secret_ref: str = Field(alias="newSecretRef", min_length=1)
    overlap_seconds: int = Field(900, alias="overlapSeconds", ge=0, le=900)


class OmnigentMoonMindBinding(BaseModel):
    """Mode-neutral durable ownership metadata added to session responses."""

    model_config = ConfigDict(extra="allow")
    workflow_id: str | None = Field(default=None, alias="workflowId")
    agent_run_id: str | None = Field(default=None, alias="agentRunId")
    bridge_session_id: str | None = Field(default=None, alias="bridgeSessionId")
    host_protocol_mode: str | None = Field(default=None, alias="hostProtocolMode")


class OmnigentSessionResponse(BaseModel):
    """Supported common session snapshot/create/attach response profile."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)
    id: str
    status: str | None = None
    terminal: bool | None = None
    moonmind: OmnigentMoonMindBinding | None = None


class OmnigentAgentResponse(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)
    id: str = Field(validation_alias=AliasChoices("id", "agentId", "agent_id"))
    name: str | None = None
    ready: bool | None = None


class OmnigentHostResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    status: str | None = None
    ready: bool | None = None


class OmnigentOperationResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    ok: bool | None = None


class OmnigentStreamEvent(BaseModel):
    """Typed canonical event envelope used when MoonMind supplies a schema."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)
    schema_version: Literal["moonmind.omnigent_bridge.event.v1"] | None = Field(
        default=None, alias="schemaVersion"
    )
    type: str
    sequence: int | None = None
    status: str | None = None
    terminal: bool | None = None


_PUBLIC_ERROR_RESPONSES = {
    code: {"model": OmnigentPublicErrorResponse}
    for code in (400, 403, 404, 409, 500, 501, 502, 503)
}

# Retired embedded-transport routes always answer 410 Gone (#3955). Declare it
# explicitly on those routes so OpenAPI clients model the terminal response
# and its omnigent_embedded_transport_retired payload.
_EMBEDDED_RETIRED_RESPONSE = {
    410: {
        "model": OmnigentPublicErrorResponse,
        "description": (
            "Embedded host transport retired "
            "(omnigent_embedded_transport_retired)."
        ),
    },
}

# WebSocket close reason carried by retired embedded-transport denials (#3955):
# machine-readable retirement code plus the supported proxy alternative.
# Starlette caps the UTF-8 reason at 123 bytes; keep this short.
_EMBEDDED_TRANSPORT_RETIRED_CLOSE_REASON = (
    "omnigent_embedded_transport_retired: use upstream_omnigent_server_proxy"
)


def _clean(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _require_bridge_enabled() -> OmnigentBridgeConfig:
    """Fail fast when the bridge is disabled."""

    if not _BRIDGE_CONFIG.enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "omnigent_bridge_disabled",
                "message": "The Omnigent bridge is disabled.",
            },
        )
    return _BRIDGE_CONFIG


@router.get("/readiness", response_model=dict)
async def get_omnigent_bridge_readiness(
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    _user: OperatorAdmission = Depends(get_instance_access),
) -> dict[str, Any]:
    """Expose supported proxy readiness and decode retired configuration."""
    authority = await _resolve_bridge_policy_authority_optional()
    readiness = config.readiness()
    if config.host_protocol_mode == HOST_PROTOCOL_MODE_EMBEDDED:
        readiness.update(
            conformanceState="gated", gateReason=EMBEDDED_TRANSPORT_RETIRED_CODE
        )
    readiness["compatibilityDiagnostics"] = _compatibility_diagnostics(
        config=config,
        readiness=readiness,
        auth=None,
        policy_authority=authority,
    )
    return readiness


@router.get("/embedded-transport-drain", response_model=dict)
async def get_omnigent_embedded_transport_drain(
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    _user: OperatorAdmission = Depends(get_instance_access),
) -> dict[str, Any]:
    """Report the live drain disposition for the retired embedded transport.

    MoonLadderStudios/MoonMind#3955 (plan step 2): the production caller that
    wires durable counts into the drain summary — active embedded sessions
    from ``active_host_protocol_modes`` and active embedded host leases from
    ``list_embedded_host_readiness`` via
    :func:`omnigent_bridge_composition.probe_embedded_transport_drain`.
    Transport removal stays gated on this probe reporting drained.

    Mode-neutral and read-only: it works in proxy and embedded mode, projects
    only counts and blocker names (no session/host identities, endpoints, or
    credentials), and never imports the embedded launch modules. A durable
    store failure returns 503 with a bounded code instead of implying drain:
    missing evidence is a blocker, never an implicit drain.
    """

    try:
        return await probe_embedded_transport_drain()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "omnigent_embedded_drain_unavailable",
                "message": (
                    "The embedded-transport drain disposition is unavailable; "
                    "removal stays blocked until the probe succeeds."
                ),
            },
        ) from exc


_PROXY_ROLLBACK_RECOMMENDATION = (
    "Select upstream_omnigent_server_proxy for new sessions; "
    "existing sessions retain their recorded bridge mode."
)


def _compatibility_diagnostics(
    *,
    config: OmnigentBridgeConfig,
    readiness: dict[str, Any],
    auth: dict[str, Any] | None = None,
    policy_authority: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build one bounded support projection shared by readiness surfaces."""

    validation = readiness.get("evidenceValidation") or {}
    selected_embedded = config.host_protocol_mode == HOST_PROTOCOL_MODE_EMBEDDED
    evidence_fresh = not selected_embedded or (
        bool(validation)
        and all(item.get("status") == "passed" for item in validation.values())
    )
    failure_reason = (
        None
        if readiness.get("conformanceState") == "ready"
        else readiness.get("gateReason") or "bridge_not_ready"
    )
    support_matrix = []
    for host_mode in ("on_demand_docker",):
        row = config.readiness(
            evidence_validation=validation or None,
            host_mode=host_mode,
        )
        supported = row["conformanceState"] == "ready"
        support_matrix.append(
            {
                "hostMode": host_mode,
                "supported": supported,
                "failureReason": None if supported else row.get("gateReason"),
            }
        )
    evidence_refs = sorted(
        {
            str(item["evidenceRef"])
            for item in validation.values()
            if item.get("status") == "passed" and item.get("evidenceRef")
        }
    )
    image_sets = [
        item.get("images")
        for item in validation.values()
        if item.get("status") == "passed" and isinstance(item.get("images"), dict)
    ]
    authority_host = (policy_authority or {}).get("boundaries", {}).get("host", {})
    images = (
        image_sets[0]
        if image_sets
        else {
            "server": authority_host.get("serverImageRef"),
            "host": authority_host.get("hostImageRef"),
        }
    )
    projection = {
        "bridgeMode": config.host_protocol_mode,
        "compatibilityProfile": readiness.get("protocolProfile"),
        "authProfile": (
            config.host_connection.embedded.auth_mode if selected_embedded else None
        ),
        "upstreamComponentVersion": readiness.get("upstreamComponentVersion"),
        "serverImage": images.get("server"),
        "hostImage": images.get("host"),
        "hostArchitecture": os.getenv("OMNIGENT_HOST_ARCHITECTURE") or None,
        "auth": auth,
        "evidence": {
            "fresh": evidence_fresh,
            "refs": evidence_refs,
            "validation": validation,
        },
        "supportMatrix": support_matrix,
        "failureReason": failure_reason,
        "policyAuthority": (
            {
                "policyRef": policy_authority["policyRef"],
                "policyDigest": policy_authority["policyDigest"],
                "policySnapshotRef": policy_authority["snapshotRef"],
                "validation": policy_authority["validation"],
            }
            if policy_authority is not None
            else None
        ),
        "rollbackRecommendation": (
            _PROXY_ROLLBACK_RECOMMENDATION if selected_embedded else None
        ),
    }
    if selected_embedded:
        # MoonLadderStudios/MoonMind#3955: support/readiness must not
        # advertise the retired transport as available for new work, even
        # when its evidence still validates for in-flight drain.
        projection["retirement"] = embedded_transport_retirement()
    projection["releaseMetadata"] = {
        key: projection[key]
        for key in (
            "bridgeMode",
            "compatibilityProfile",
            "authProfile",
            "serverImage",
            "hostImage",
            "hostArchitecture",
        )
    }
    projection["nativeUi"] = _native_ui_diagnostics(config=config)
    return projection


def _native_ui_diagnostics(*, config: OmnigentBridgeConfig) -> dict[str, Any]:
    """Report native Omnigent UI serving readiness (MoonLadderStudios/MoonMind#3638).

    Operators need a bounded, non-secret projection of whether the native
    Workflow Chat UI is served through MoonMind: UI-asset serving, the scoped
    route/bootstrap contract version, the scoped HTTP/SSE/WebSocket route
    surface, and credential separation. Build identity is provenance
    (``serverImage``), not a serving gate. It reveals no upstream URL,
    credential, or provider session identity.
    """

    serving_enabled = resolved_native_ui_serving_enabled()
    reason = native_ui_unavailable_reason(
        omnigent_enabled=bool(config.enabled),
        serving_enabled=serving_enabled,
    )
    scoped_api = scoped_api_base("{chatBindingId}")
    return {
        "servingEnabled": serving_enabled,
        "ready": reason is None,
        "reason": reason,
        "assetsServedThroughMoonMind": serving_enabled,
        "compatibilityVersion": NATIVE_UI_ROUTE_FEATURE_VERSION,
        "scopedRoutes": {
            "uiMountPath": f"{NATIVE_UI_MOUNT_PREFIX}/{{chatBindingId}}",
            "apiBase": scoped_api,
            "http": scoped_api,
            "sse": f"{scoped_api}/v1/sessions/{{chatBindingId}}/stream",
            "websocket": f"{scoped_api}/v1/sessions/{{chatBindingId}}/stream",
        },
        # MoonMind strips its own credentials before forwarding upstream and
        # virtualizes the provider session id, so neither the upstream credential
        # nor the raw provider session id reaches the browser.
        "credentialSeparation": True,
        "directUpstreamBrowserExposure": False,
    }


async def _resolve_bridge_policy_authority() -> dict[str, Any]:
    """Fail closed unless the bridge's persisted default authority is usable."""

    try:
        return await resolve_default_bridge_policy_snapshot()
    except (PolicyConflict, PolicyNotFound) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "omnigent_policy_authority_unavailable",
                "message": "The persisted Omnigent bridge policy is unavailable.",
            },
        ) from exc


async def _resolve_bridge_policy_authority_optional() -> dict[str, Any] | None:
    """Resolve the persisted default authority, tolerating its absence.

    Proxy mode does not embed image pins, so the default proxy-first Compose
    deployment can be fully ready before a usable default policy is seeded.
    Readiness surfaces must degrade the policy-authority projection instead of
    returning 503 in that mode; embedded mode still resolves the authority with
    the fail-closed variant because it drives evidence and image resolution.
    Delegates to the fail-closed resolver so both surfaces share one resolution
    path, only softening its 503 into an absent (None) projection.
    """

    try:
        return await _resolve_bridge_policy_authority()
    except HTTPException as exc:
        if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            return None
        raise


def _require_proxy_mode(
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
) -> OmnigentBridgeConfig:
    """Fail fast when a proxy-only route is called outside proxy mode."""

    if config.host_protocol_mode != HOST_PROTOCOL_MODE_PROXY:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail={
                "code": "omnigent_bridge_mode_unsupported",
                "message": (
                    "This Omnigent bridge route requires "
                    "upstream_omnigent_server_proxy mode."
                ),
            },
        )
    return config


def _raise_embedded_transport_removed() -> None:
    raise HTTPException(
        status_code=410,
        detail={
            "code": EMBEDDED_TRANSPORT_RETIRED_CODE,
            "message": EMBEDDED_TRANSPORT_RETIRED_MESSAGE,
            "supportedAlternative": HOST_PROTOCOL_MODE_PROXY,
        },
    )


def _reject_new_embedded_transport_admission(config: OmnigentBridgeConfig) -> None:
    if config.host_protocol_mode == HOST_PROTOCOL_MODE_EMBEDDED:
        _raise_embedded_transport_removed()


def _get_bridge_proxy(
    request: Request,
    _config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
) -> OmnigentBridgeSessionProxy | None:
    """Build the proxy-mode bridge over the configured stock Omnigent Server."""

    if _config.host_protocol_mode == HOST_PROTOCOL_MODE_EMBEDDED:
        # MoonLadderStudios/MoonMind#3955: the retired transport never owns
        # this dependency. Return None here so the admission gate owns the
        # 410 Gone surface instead of evidence/launch resolution failing
        # first with 503/501.
        return None
    if _config.host_protocol_mode == HOST_PROTOCOL_MODE_PROXY:
        gate = build_omnigent_gate()
        if not gate.enabled:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "omnigent_disabled",
                    "message": (
                        f"{OMNIGENT_DISABLED_MESSAGE} "
                        f"(missing: {', '.join(gate.missing)})"
                    ),
                },
            )
    try:
        return build_bridge_session_proxy(
            config=_config, forward_headers=request.headers
        )
    except OmnigentBridgeModeUnsupportedError as exc:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


def _get_bridge_store(
    _config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
) -> OmnigentBridgeSessionStore:
    return build_bridge_session_store()


async def _require_new_embedded_transport_admission(
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
) -> OmnigentBridgeConfig:
    _reject_new_embedded_transport_admission(config)
    return config


async def _require_mode_transition_safe(
    payload: BridgeSessionCreateRequest,
    config: OmnigentBridgeConfig = Depends(
        _require_new_embedded_transport_admission
    ),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
) -> OmnigentBridgeConfig:
    """Prevent a configured mode change from orphaning active session owners.

    Chains through the shared retired-transport admission gate so the 410
    Gone surface for new embedded admission resolves before proxy/facade
    dependencies and before this ownership check.
    """

    idempotency_key = _clean(payload.labels.get(_IDEMPOTENCY_KEY_LABEL))
    active_modes = await store.active_host_protocol_modes(
        exclude_idempotency_key=idempotency_key
    )
    conflicts = {
        mode: count
        for mode, count in active_modes.items()
        if mode != config.host_protocol_mode
    }
    if conflicts:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "omnigent_bridge_mode_transition_blocked",
                "message": (
                    "The configured Omnigent host protocol mode cannot take "
                    "ownership while active sessions belong to another or an "
                    "unknown mode. Drain or terminalize those sessions first."
                ),
                "selectedMode": config.host_protocol_mode,
                "activeSessionModes": conflicts,
            },
        )
    return config


async def _persisted_host_protocol_mode(
    *, store: OmnigentBridgeSessionStore, session_id: str
) -> str | None:
    """Read the recorded transport without instantiating it."""

    if not session_id:
        return None
    try:
        row = await store.get_session_by_provider_session_id(session_id)
    except BridgeProjectionAmbiguousError as exc:
        raise HTTPException(
            status_code=404,
            detail={"code": "omnigent_bridge_session_unknown"},
        ) from exc
    except Exception as exc:
        logger.debug("Unable to resolve persisted bridge mode", exc_info=True)
        raise HTTPException(
            status_code=503,
            detail={
                "code": "omnigent_bridge_session_metadata_unavailable",
                "message": "The recorded session owner is temporarily unavailable.",
            },
        ) from exc
    metadata = getattr(row, "metadata_", None) if row is not None else None
    if not isinstance(metadata, dict):
        return None
    mode = metadata.get("hostProtocolMode")
    return str(mode) if mode else None


async def _retained_embedded_session_snapshot(
    *, store: OmnigentBridgeSessionStore, session_id: str
) -> dict[str, Any] | None:
    """Project one retained embedded row without a live transport (#3955).

    After the launch modules are removed, the embedded facade cannot be
    built, but retained rows must stay readable: this fallback decodes only
    the recorded mode, lifecycle state, and launch/cleanup-authority presence
    through :func:`decode_embedded_retained_session`, plus the durable,
    non-secret identifiers the row already carries. Provider endpoints,
    credentials, and host/runner identities are never projected. Returns
    ``None`` when no retained embedded row is bound to ``session_id``.
    """

    row = await store.get_session_by_provider_session_id(session_id)
    if row is None:
        return None
    metadata = getattr(row, "metadata_", None)
    decoded = decode_embedded_retained_session(
        metadata if isinstance(metadata, dict) else {}
    )
    if not decoded["isEmbedded"]:
        return None
    return {
        "id": session_id,
        "status": row.status,
        "agentId": row.omnigent_agent_id or "codex-native",
        "hostId": row.omnigent_host_id,
        "runnerId": row.omnigent_runner_id,
        "retained": True,
        "transportRetired": True,
        "retainedDecoding": decoded,
        "terminalEvidenceAvailable": bool(
            row.terminal_refs or row.diagnostics_ref or row.final_snapshot_ref
        ),
        "diagnosticsRef": row.diagnostics_ref,
        "moonmind": {
            "workflowId": row.moonmind_workflow_id,
            "agentRunId": row.moonmind_agent_run_id,
            "idempotencyKey": row.idempotency_key,
            "bridgeSessionId": row.bridge_session_id,
            "bridgeLocal": True,
            "hostProtocolMode": HOST_PROTOCOL_MODE_EMBEDDED,
        },
    }


async def _resolve_session_control_facade(
    *,
    session_id: str,
    config: OmnigentBridgeConfig,
    proxy: OmnigentBridgeSessionProxy | None,
    store: OmnigentBridgeSessionStore,
) -> tuple[Any, bool]:
    """Keep retained embedded identities on their transport-free read owner."""
    if proxy is None:
        return None, config.host_protocol_mode == HOST_PROTOCOL_MODE_EMBEDDED
    mode = await _persisted_host_protocol_mode(store=store, session_id=session_id)
    if (
        config.host_protocol_mode == HOST_PROTOCOL_MODE_EMBEDDED
        or mode == HOST_PROTOCOL_MODE_EMBEDDED
    ):
        return None, True
    return proxy, False


def _http_error_from_bridge(exc: OmnigentBridgeError) -> HTTPException:
    status_code = exc.status_code or _FAILURE_CLASS_STATUS.get(
        exc.failure_class, status.HTTP_500_INTERNAL_SERVER_ERROR
    )
    detail: dict[str, Any] = {
        "code": exc.code,
        "failureClass": exc.failure_class,
        "message": str(exc),
    }
    # Facade errors may carry bounded, already-redacted public metadata (for
    # example a blocked scan's finding categories and safe locations). It never
    # contains a detected value or a raw message body.
    public_details = getattr(exc, "public_details", None)
    if isinstance(public_details, dict) and public_details:
        detail.update(public_details)
    return HTTPException(
        status_code=status_code,
        detail=detail,
    )


def _session_unknown() -> HTTPException:
    """The one answer for a missing session and for another person's."""

    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail={
            "code": "omnigent_bridge_session_unknown",
            "message": (
                "No Omnigent bridge session is bound to the requested session id."
            ),
        },
    )


async def _resolve_bridge_binding(
    *,
    user: OperatorAdmission,
    service: Any,
    principal_context: dict[str, Any],
    payload: BridgeSessionCreateRequest,
) -> BridgePrincipalBinding:
    """Validate the MoonMind principal + workflow ownership (OB-§8.2 step 1)."""

    labels = payload.labels or {}
    idempotency_key = _clean(labels.get(_IDEMPOTENCY_KEY_LABEL))
    if not idempotency_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "user_error",
                "message": (
                    f"labels['{_IDEMPOTENCY_KEY_LABEL}'] is required to "
                    "create or reuse a bridge session"
                ),
            },
        )
    workflow_id = _clean(labels.get(_WORKFLOW_ID_LABEL)) or _clean(
        principal_context.get("workflow_id_header")
    )
    if not workflow_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "user_error",
                "message": (
                    f"labels['{_WORKFLOW_ID_LABEL}'] is required to validate "
                    "workflow ownership"
                ),
            },
        )

    principal = await resolve_execution_principal(
        user=user,
        service=service,
        request=principal_context.get("request"),
        workflow_id_header=workflow_id,
        run_id_header=principal_context.get("run_id_header"),
        agent_run_id_header=(
            _clean(labels.get(_AGENT_RUN_ID_LABEL))
            or principal_context.get("agent_run_id_header")
        ),
    )
    if not principal.workflow_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "workflow_ownership_denied",
                "message": (
                    "The authenticated principal does not own the referenced workflow."
                ),
            },
        )

    return BridgePrincipalBinding(
        workflow_id=principal.workflow_id,
        correlation_id=_clean(labels.get(_CORRELATION_ID_LABEL)) or idempotency_key,
        idempotency_key=idempotency_key,
        agent_run_id=principal.agent_run_id or _clean(labels.get(_AGENT_RUN_ID_LABEL)),
    )


async def _get_launch_default_agent_selection(
    session: AsyncSession = Depends(get_async_session),
) -> OmnigentAgentSelection | None:
    """Resolve the durable default Omnigent agent for a proxy-mode launch.

    MoonLadderStudios/MoonMind#3517 §8: an active default agent profile is the
    durable authority; ``OMNIGENT_DEFAULT_AGENT_NAME`` is only a recorded
    bootstrap/local-development fallback. A profile marked default but not
    launch-ready is a conflict and fails closed at this launch boundary.
    """

    from api_service.services.omnigent_agent_bootstrap_service import (
        BootstrapDefaultConflictError,
        resolve_default_agent_selection,
    )

    try:
        resolution = await resolve_default_agent_selection(session)
    except BootstrapDefaultConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if resolution.agent_id:
        return OmnigentAgentSelection(agent_id=resolution.agent_id)
    if resolution.agent_name:
        return OmnigentAgentSelection(agent_name=resolution.agent_name)
    return None


@router.post(
    _ROUTES.create_session,
    response_model=OmnigentSessionResponse,
    response_model_exclude_none=True,
    responses=_PUBLIC_ERROR_RESPONSES,
)
async def create_omnigent_session(
    payload: BridgeSessionCreateRequest,
    config: OmnigentBridgeConfig = Depends(_require_mode_transition_safe),
    user: OperatorAdmission = Depends(get_instance_access),
    principal_context: dict[str, Any] = Depends(execution_principal_dependency),
    service: Any = Depends(_get_execution_service),
    proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
    launch_default_agent: OmnigentAgentSelection | None = Depends(
        _get_launch_default_agent_selection
    ),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
) -> dict[str, Any]:
    """Create or reuse an Omnigent-shaped session in the configured bridge mode."""

    binding = await _resolve_bridge_binding(
        user=user,
        service=service,
        principal_context=principal_context,
        payload=payload,
    )
    _reject_new_embedded_transport_admission(config)
    try:
        if proxy is None:
            raise OmnigentBridgeError(
                "Omnigent proxy is unavailable for the configured bridge mode",
                failure_class="system_error",
                status_code=501,
            )
        return await proxy.create_session(
            request=payload,
            binding=binding,
            default_agent_override=launch_default_agent,
        )
    except OmnigentBridgeError as exc:
        raise _http_error_from_bridge(exc) from exc


@router.get(
    _ROUTES.get_session,
    response_model=OmnigentSessionResponse,
    response_model_exclude_none=True,
    responses=_PUBLIC_ERROR_RESPONSES,
)
async def get_omnigent_session(
    session_id: str,
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_instance_access),
    service: Any = Depends(_get_execution_service),
    proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
) -> dict[str, Any]:
    """Return an Omnigent-shaped session snapshot (OB-§4.1, §8.2).

    The admitted operator can read only sessions with a durable workflow
    binding. Caller-supplied task-identity headers cannot create that authority;
    unbound provider ids are never proxied using the service credential.
    """

    # Retained embedded identities are decoded locally, never attached to the
    # current proxy or a retired transport.
    facade, _ = await _resolve_session_control_facade(
        session_id=session_id,
        config=config,
        proxy=proxy,
        store=store,
    )
    if facade is None:
        retained = await _retained_embedded_session_snapshot(
            store=store, session_id=session_id
        )
        if retained is None:
            raise HTTPException(
                status_code=501,
                detail={
                    "code": EMBEDDED_TRANSPORT_RETIRED_CODE,
                    "message": EMBEDDED_TRANSPORT_RETIRED_MESSAGE,
                    "supportedAlternative": HOST_PROTOCOL_MODE_PROXY,
                },
            )
        retained_owner = await store.get_session_owner(session_id)
        if retained_owner is None:
            raise _session_unknown()
        retained_principal = await resolve_execution_principal(
            user=user,
            service=service,
            workflow_id_header=retained_owner.workflow_id,
            reading="session",
        )
        if not retained_principal.workflow_id:
            raise _session_unknown()
        return retained
    owner = await facade.get_session_owner(session_id)
    if owner is None:
        # The bridge only exposes sessions it created/attached; an id it does
        # not own is not proxied upstream (avoids leaking arbitrary sessions).
        raise _session_unknown()

    principal = await resolve_execution_principal(
        user=user,
        service=service,
        workflow_id_header=owner.workflow_id,
        reading="session",
    )
    if not principal.workflow_id:
        raise _session_unknown()

    try:
        return await facade.get_session(session_id)
    except OmnigentBridgeError as exc:
        raise _http_error_from_bridge(exc) from exc


@router.post(
    _ROUTES.attach_session,
    response_model=OmnigentSessionResponse,
    response_model_exclude_none=True,
    responses=_PUBLIC_ERROR_RESPONSES,
)
async def attach_omnigent_session(
    session_id: str,
    payload: BridgeSessionCreateRequest,
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_instance_access),
    principal_context: dict[str, Any] = Depends(execution_principal_dependency),
    service: Any = Depends(_get_execution_service),
    proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
) -> dict[str, Any]:
    """Reconcile an already-created provider session after a create retry."""

    binding = await _resolve_bridge_binding(
        user=user,
        service=service,
        principal_context=principal_context,
        payload=payload,
    )
    try:
        facade, _ = await _resolve_session_control_facade(
            session_id=session_id,
            config=config,
            proxy=proxy,
            store=store,
        )
        if facade is None:
            raise OmnigentBridgeError("Unsupported bridge mode", status_code=501)
        return await facade.attach_session(session_id=session_id, binding=binding)
    except OmnigentBridgeError as exc:
        raise _http_error_from_bridge(exc) from exc


@router.delete(
    _ROUTES.delete_session,
    response_model=OmnigentOperationResponse,
    responses=_PUBLIC_ERROR_RESPONSES,
)
async def delete_omnigent_session(
    session_id: str,
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_instance_access),
    service: Any = Depends(_get_execution_service),
    proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
    registry: RetrievalCapabilityRegistry = Depends(get_capability_registry),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
) -> dict[str, Any]:
    facade, _ = await _resolve_session_control_facade(
        session_id=session_id,
        config=config,
        proxy=proxy,
        store=store,
    )
    await _authorize_session_control(
        session_id=session_id, user=user, service=service, proxy=facade
    )
    await _revoke_session_retrieval_authority(
        session_id=session_id,
        registry=registry,
        store=store,
        reason="session_deleted",
    )
    try:
        return await facade.delete_session(session_id)
    except OmnigentBridgeError as exc:
        raise _http_error_from_bridge(exc) from exc


async def _authorize_session_control(
    *,
    session_id: str,
    user: OperatorAdmission,
    service: Any,
    proxy: Any,
    reading: str | None = None,
) -> None:
    """Authorize a session's owner, or whoever may read it when only reading."""

    if proxy is None:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail={
                "code": "omnigent_bridge_mode_unsupported",
                "message": "Unsupported bridge mode",
            },
        )
    owner = await proxy.get_session_owner(session_id)
    if owner is None:
        raise _session_unknown()
    principal = await resolve_execution_principal(
        user=user,
        service=service,
        workflow_id_header=owner.workflow_id,
        agent_run_id_header=owner.agent_run_id,
        reading=reading,
    )
    if not principal.workflow_id:
        raise _session_unknown()


def _retrieval_lifecycle_scope(row: Any) -> dict[str, str]:
    """Compile the exact retrieval scope owned by one bridge session row."""

    return {
        "run_id": str(getattr(row, "moonmind_run_id", "") or ""),
        "host_id": str(getattr(row, "omnigent_host_id", "") or ""),
        "session_id": str(getattr(row, "omnigent_session_id", "") or ""),
        "step_id": str(getattr(row, "step_execution_id", "") or ""),
    }


async def _revoke_session_retrieval_authority(
    *,
    session_id: str,
    registry: RetrievalCapabilityRegistry,
    store: OmnigentBridgeSessionStore,
    reason: str,
) -> list[str]:
    """Close scoped retired-retrieval authority before a destructive boundary.

    MoonLadderStudios/MoonMind#4107: no new retrieval authority is issued;
    this is the bounded drain for already-issued capabilities under the
    epic cutover rule. Request/result correlation and durable artifacts are
    preserved by the registry evidence readers; session retry never discovers
    a changed tool set mid-work because new launches carry no retrieval tool.

    When the session cannot be scoped precisely — no bridge row, or a partially
    established one — the outcome depends on whether live authority still names
    it.  Live-but-unscopable authority fails closed so the host is not mutated
    behind an open capability; a session that provably owns no capability is a
    no-op so cleanup is never blocked.  Either way the scope is never widened to
    a run-wide wildcard, and a store failure propagates rather than silently
    skipping revocation.
    """

    row = await store.get_session_by_provider_session_id(session_id)
    if row is None:
        if registry.has_live_session_authority(session_id=session_id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "omnigent_retrieval_authority_unresolved",
                    "message": (
                        "The bridge session retrieval authority could not be resolved."
                    ),
                },
            )
        logger.info(
            "No bridge row resolves Omnigent session %s; no retrieval "
            "authority to close for %s.",
            session_id,
            reason,
        )
        return []
    scope = _retrieval_lifecycle_scope(row)
    if not all(scope.values()):
        if registry.has_live_session_authority(
            session_id=scope["session_id"] or session_id
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "omnigent_retrieval_scope_incomplete",
                    "message": (
                        "Live retrieval authority cannot be bounded to this "
                        "session because its bridge scope is incomplete."
                    ),
                },
            )
        logger.info(
            "Bridge session %s has an incomplete retrieval scope and owns no "
            "live capability; nothing to close for %s.",
            session_id,
            reason,
        )
        return []
    revoked = registry.revoke_scope(**scope)
    if not revoked:
        return []
    await store.append_events(
        row.bridge_session_id,
        [
            {
                "eventType": "retrieval.capabilities.revoked",
                "direction": "moonmind_to_host",
                "deduplicationKey": (
                    f"retrieval-capabilities-revoked:{row.bridge_session_id}:{reason}"
                ),
                "metadata": {
                    "revokedCount": len(revoked),
                    "reason": reason,
                },
            }
        ],
    )
    return revoked


async def _authorize_bridge_session_projection(
    *,
    bridge_session_id: str,
    user: OperatorAdmission,
    service: Any,
    store: OmnigentBridgeSessionStore,
) -> None:
    owner = await store.get_bridge_session_owner(bridge_session_id)
    if owner is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "omnigent_bridge_session_unknown"},
        )
    principal = await resolve_execution_principal(
        user=user,
        service=service,
        workflow_id_header=owner.workflow_id,
        agent_run_id_header=owner.agent_run_id,
        reading="session events",
    )
    if not principal.workflow_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "omnigent_bridge_session_unknown"},
        )


_BRIDGE_TERMINAL_STATUSES = frozenset({"completed", "failed", "canceled", "timed_out"})
_BRIDGE_EVENTS_SCHEMA = "moonmind.bridge-session-events-page.v1"
_BRIDGE_RESOLUTION_SCHEMA = "moonmind.bridge-session-resolution.v1"
_BRIDGE_TERMINAL_SCHEMA = "moonmind.bridge-session-terminal.v1"
_BRIDGE_PAGE_MAX = 500
_BRIDGE_STREAM_PAGE_SIZE = 100
_BRIDGE_STREAM_POLL_SECONDS = 1.0
_BRIDGE_STREAM_MAX_IDLE_POLLS = 300


class BridgeSessionResolution(BaseModel):
    model_config = ConfigDict(
        alias_generator=lambda value: value.split("_")[0]
        + "".join(part.title() for part in value.split("_")[1:]),
        populate_by_name=True,
    )
    schema_version: str = _BRIDGE_RESOLUTION_SCHEMA
    bridge_session_id: str
    workflow_id: str
    run_id: str | None = None
    step_execution_id: str | None = None
    agent_run_id: str
    idempotency_key: str
    status: str
    latest_sequence: int
    live_tailing_available: bool
    terminal_evidence_available: bool
    compatibility_profile: str
    provider_profile_id: str | None = None
    provider_lease_ref: str | None = None
    credential_generation: int | None = None
    host_binding_ref: str | None = None
    host_lease_ref: str | None = None
    host_mode: str | None = None
    execution_profile_ref: str | None = None
    launch_policy_ref: str | None = None
    policy_id: str | None = None
    policy_version: int | None = None
    policy_digest: str | None = None
    policy_validation: dict[str, Any] | None = None
    policy_snapshot_ref: str | None = None
    effective_launch_snapshot_ref: str | None = None
    provider_session_ref: str | None = None
    omnigent_host_ref: str | None = None
    omnigent_runner_ref: str | None = None
    first_message_state: str | None = None
    initial_retrieval: dict[str, Any] | None = None
    capabilities: dict[str, bool] = Field(default_factory=dict)
    compatibility_diagnostics: dict[str, Any] = Field(default_factory=dict)


class BridgeRetentionGap(BaseModel):
    model_config = ConfigDict(
        alias_generator=lambda value: value.split("_")[0]
        + "".join(part.title() for part in value.split("_")[1:]),
        populate_by_name=True,
    )
    requested_after: int
    earliest_available: int


class BridgeTerminalEnvelope(BaseModel):
    model_config = ConfigDict(
        alias_generator=lambda value: value.split("_")[0]
        + "".join(part.title() for part in value.split("_")[1:]),
        populate_by_name=True,
    )
    schema_version: str = _BRIDGE_TERMINAL_SCHEMA
    status: str
    failure_class: str | None = None
    failure_code: str | None = None
    summary: str | None = None
    diagnostics_ref: str | None = None
    capture_manifest_ref: str | None = None
    initial_snapshot_ref: str | None = None
    final_snapshot_ref: str | None = None
    raw_events_ref: str | None = None
    normalized_events_ref: str | None = None
    external_state_ref: str | None = None
    cleanup_state: str | None = None
    lease_release_state: str | None = None
    evidence_incomplete_reason: str | None = None


class BridgeEventPayload(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    sequence: int
    timestamp: str
    stream: str
    text: str
    kind: str
    bridgeSessionId: str
    sessionId: str
    normalizedStatus: str | None = None
    artifactRef: str | None = None
    metadata: dict[str, Any]


class BridgeSseFrame(BaseModel):
    """Versioned data shapes emitted by the bridge SSE optimization."""

    event: str
    id: str | None = None
    data: BridgeEventPayload | BridgeRetentionGap | BridgeTerminalEnvelope


class BridgeEventPageResponse(BaseModel):
    model_config = ConfigDict(
        alias_generator=lambda value: value.split("_")[0]
        + "".join(part.title() for part in value.split("_")[1:]),
        populate_by_name=True,
    )
    schema_version: str = _BRIDGE_EVENTS_SCHEMA
    bridge_session_id: str
    items: list[BridgeEventPayload]
    after: int
    next_cursor: str | None
    has_more: bool
    terminal: bool
    latest_sequence: int
    has_earlier: bool = False
    retention_gap: BridgeRetentionGap | None = None
    terminal_envelope: BridgeTerminalEnvelope | None = None


def _terminal_envelope(row: Any) -> BridgeTerminalEnvelope | None:
    if row is None or str(row.status or "") not in _BRIDGE_TERMINAL_STATUSES:
        return None
    refs = dict(row.terminal_refs or {})
    metadata = dict(row.metadata_ or {})
    summary = str(refs.get("summary") or metadata.get("summary") or "")[:2000] or None
    has_evidence = any(
        (row.diagnostics_ref, row.capture_manifest_ref, row.final_snapshot_ref, refs)
    )
    return BridgeTerminalEnvelope(
        status=row.status,
        failure_class=refs.get("failureClass"),
        failure_code=refs.get("failureCode"),
        summary=summary,
        diagnostics_ref=row.diagnostics_ref,
        capture_manifest_ref=row.capture_manifest_ref,
        initial_snapshot_ref=row.initial_snapshot_ref,
        final_snapshot_ref=row.final_snapshot_ref,
        raw_events_ref=row.raw_events_ref,
        normalized_events_ref=row.normalized_events_ref,
        external_state_ref=row.external_state_ref,
        cleanup_state=refs.get("cleanupState"),
        lease_release_state=refs.get("leaseReleaseState"),
        evidence_incomplete_reason=(
            None if has_evidence else "No terminal artifacts were captured."
        ),
    )


def _projection_capabilities(row: Any) -> dict[str, bool]:
    metadata = getattr(row, "metadata_", None)
    if not isinstance(metadata, dict):
        return {}
    raw = metadata.get("interventionCapabilities")
    if not isinstance(raw, dict):
        raw = metadata.get("capabilities")
    if not isinstance(raw, dict):
        return {}
    return {
        str(key): value
        for key, value in raw.items()
        if isinstance(key, str) and isinstance(value, bool)
    }


async def _caller_capabilities(row: Any, user: OperatorAdmission) -> dict[str, bool]:
    """Grants of the caller; someone else's session can only be looked at."""

    return caller_capabilities_for_bridge(
        row,
        user,
        retained_operator_principal=instance_operator_principal(),
        view_only=not await owns_run(
            user, str(getattr(row, "moonmind_workflow_id", "") or "")
        ),
    )


async def _effective_capabilities(
    row: Any, user: OperatorAdmission
) -> EffectiveCapabilitySet:
    """Return the canonical decision filtered by actual caller authority."""

    return resolve_bridge_row_capabilities(
        row, caller_capabilities=await _caller_capabilities(row, user)
    )


# Event types whose kind does not depend on what they carry. Other types get a
# kind from their family in ``_fallback_event_kind``, never assistant text.
_BRIDGE_EVENT_KINDS: dict[str, str] = {
    "session.created": "session_started",
    "session.started": "session_started",
    "message.sent": "user_message_submitted",
    "input.message": "user_message_submitted",
    "response.output_text.delta": "assistant_message_delta",
    "response.function_call_output.delta": "tool_call_output_delta",
    "response.reasoning.started": "reasoning_started",
    "response.reasoning_text.delta": "reasoning_delta",
    "response.reasoning_summary_text.delta": "reasoning_summary_delta",
    "response.elicitation_request": "approval_requested",
    "elicitation_request": "approval_requested",
    "response.completed": "response_completed",
    "completed": "response_completed",
    "stream.done": "response_completed",
    "session.item.turn.completed": "response_completed",
    "response.failed": "response_failed",
    "failed": "response_failed",
    # Names recorded by direct-compatibility and earlier bridge sessions.
    "response.delta": "assistant_message_delta",
    "response.output.delta": "assistant_message_delta",
    "response.output": "assistant_message",
    "response.output.completed": "assistant_message",
    "response.message": "assistant_message",
    "message.received": "assistant_message",
    "session.item.approval.requested": "approval_requested",
    "session.item.approval.resolved": "approval_resolved",
}
# Streamed fragments, which only make sense with their exact spacing.
_FRAGMENT_EVENT_KINDS = frozenset(
    {
        "assistant_message_delta",
        "tool_call_output_delta",
        "reasoning_delta",
        "reasoning_summary_delta",
    }
)
# Bounds what one event adds to an events page.
_DISPLAY_TEXT_MAX_CHARS = 16 * 1024
_APPROVAL_VERDICTS = {
    "accept": ("approval_granted", "granted", "Approval granted."),
    "decline": ("approval_denied", "denied", "Approval denied."),
    "cancel": (
        "approval_denied",
        "denied",
        "Approval denied: the prompt was dismissed.",
    ),
}


@dataclass(frozen=True, slots=True)
class _EventProjection:
    """What the log panel shows for one journal row."""

    kind: str
    text: str
    # Correlation and display facts added to the payload metadata.
    details: dict[str, Any] = field(default_factory=dict)


def _fallback_event_kind(event_type: str) -> str:
    if event_type.startswith("session.input"):
        return "user_message_submitted"
    if "interrupt" in event_type or "stop" in event_type:
        return "turn_interrupted"
    if event_type.startswith("session.item") or event_type.startswith("tool."):
        if "failed" in event_type:
            return "tool_call_failed"
        if any(word in event_type for word in ("output", "result", "completed")):
            return "tool_call_output"
        return "tool_call_started"
    if event_type.startswith("resource."):
        return "summary_published"
    return event_type.replace(".", "_") or "system_annotation"


def _shown_text(
    exact: Any, preview: str | None, *, fragment: bool
) -> tuple[str, dict[str, Any]]:
    """Return the text to show and, when it is not what was sent, a lossy mark.

    The recorded native frame holds the exact text. Without one only the index
    preview is left, which lost a fragment's outer spacing and anything past
    its length.
    """

    if isinstance(exact, str):
        text = exact[:_DISPLAY_TEXT_MAX_CHARS]
        lossy = len(exact) > _DISPLAY_TEXT_MAX_CHARS
    else:
        text = preview or ""
        lossy = fragment or len(text) >= TEXT_PREVIEW_MAX_CHARS
    return text, {"lossyPreview": True} if lossy else {}


def _identifier(value: Any) -> str | None:
    return value.strip()[:255] if isinstance(value, str) and value.strip() else None


def _item_projection(item: dict[str, Any]) -> _EventProjection:
    """Project a committed conversation item by its type."""

    item_type = item.get("type")
    call = {"callId": call_id} if (call_id := _identifier(item.get("call_id"))) else {}
    if item_type == "message" and item.get("role") in {"user", "assistant"}:
        content = item.get("content")
        if isinstance(content, list):
            content = "".join(
                block["text"]
                for block in content
                if isinstance(block, dict) and isinstance(block.get("text"), str)
            )
        text, lossy = _shown_text(content, None, fragment=False)
        kind = (
            "user_message_submitted" if item["role"] == "user" else "assistant_message"
        )
        return _EventProjection(kind, text, lossy)
    if item_type == "function_call":
        name = _identifier(item.get("name"))
        return _EventProjection(
            "tool_call_started",
            name or "Tool call started.",
            {**call, **({"toolName": name} if name else {})},
        )
    if item_type == "function_call_output":
        text, lossy = _shown_text(item.get("output"), None, fragment=False)
        return _EventProjection("tool_call_completed", text, {**call, **lossy})
    if item_type == "reasoning":
        summary = item.get("summary")
        text, lossy = _shown_text(
            (
                "\n\n".join(
                    block["text"]
                    for block in summary
                    if isinstance(block, dict) and isinstance(block.get("text"), str)
                )
                if isinstance(summary, list)
                else None
            ),
            None,
            fragment=False,
        )
        return _EventProjection("reasoning", text, lossy)
    label = item_type if isinstance(item_type, str) and item_type else "output"
    return _EventProjection(
        "output_item_done", f"{label} item completed.", {"itemType": label}
    )


def _approval_resolution(evidence: Any) -> _EventProjection:
    if not isinstance(evidence, dict):
        return _EventProjection(
            "approval_resolved",
            "Approval resolved. This record predates verdict capture.",
            {"status": "resolved"},
        )
    details = (
        {"elicitationId": elicitation_id}
        if (elicitation_id := _identifier(evidence.get("elicitationId")))
        else {}
    )
    action = evidence.get("action")
    if isinstance(action, str) and action in _APPROVAL_VERDICTS:
        kind, status_label, text = _APPROVAL_VERDICTS[action]
        return _EventProjection(
            kind, text, {**details, "status": status_label, "verdict": action}
        )
    if evidence.get("reason") == "unanswered":
        return _EventProjection(
            "approval_unanswered",
            "Approval unanswered: the prompt ended before anyone answered.",
            {**details, "status": "unanswered"},
        )
    return _EventProjection(
        "approval_resolved",
        "Approval resolved without a recorded verdict.",
        {**details, "status": "resolved"},
    )


def _project_bridge_event(row: Any) -> _EventProjection:
    """Project one journal row for the log panel, by its event type first.

    Content comes from the row's recorded native frame, which carries the same
    redacted text the preview was cut from, plus its call or item identity.
    """

    event_type = str(row.event_type or "").strip()
    metadata = row.metadata_ or {}
    frame = metadata.get("nativeFrame")
    frame = frame if isinstance(frame, dict) else {}
    if event_type == "response.output_item.done":
        item = frame.get("item")
        if isinstance(item, dict):
            return _item_projection(item)
        # Recorded without its item, so what completed is unknown.
        return _EventProjection("output_item_done", "Output item completed.")
    if event_type == "session.input.consumed":
        consumed = frame.get("data")
        if isinstance(consumed, dict) and isinstance(consumed.get("data"), dict):
            return _item_projection(
                {"role": "user", **consumed["data"], "type": consumed.get("type")}
            )
        return _EventProjection(
            "session_input_consumed",
            "Input recorded; this record does not keep its content.",
        )
    if event_type == "response.elicitation_resolved":
        return _approval_resolution(metadata.get("elicitation"))
    kind = _BRIDGE_EVENT_KINDS.get(event_type) or _fallback_event_kind(event_type)
    if kind in _FRAGMENT_EVENT_KINDS:
        text, lossy = _shown_text(frame.get("delta"), row.text_preview, fragment=True)
        call_id = _identifier(frame.get("call_id"))
        return _EventProjection(
            kind, text, {**lossy, **({"callId": call_id} if call_id else {})}
        )
    if kind == "approval_requested":
        evidence = metadata.get("elicitation")
        elicitation_id = _identifier(
            evidence.get("elicitationId") if isinstance(evidence, dict) else None
        )
        return _EventProjection(
            kind,
            row.text_preview or "Approval requested.",
            {"elicitationId": elicitation_id} if elicitation_id else {},
        )
    if kind == "approval_resolved":
        return _EventProjection(
            kind, row.text_preview or "Approval resolved.", {"status": "resolved"}
        )
    if kind == "reasoning_started":
        return _EventProjection(kind, "Reasoning started.")
    return _EventProjection(kind, _bridge_event_text(row))


def _bridge_event_stream(direction: str, event_type: str | None) -> str:
    if str(direction or "").strip() == "moonmind_to_host":
        return "stdout"
    event_type_str = str(event_type or "")
    if event_type_str.startswith("session.") or event_type_str.startswith("resource."):
        return "session"
    return "stdout"


def _bridge_event_text(row: Any) -> str:
    if row.text_preview:
        return row.text_preview
    if row.artifact_ref:
        return "Bridge artifact available."
    event_type = str(row.event_type or "")
    return event_type.replace(".", " ") or "Bridge session event."


def _observability_metadata(row: Any) -> dict[str, Any]:
    """Return an event's metadata for the log panel and operator streams.

    The native frame recorded for Workflow Chat is the transcript itself; these
    APIs show previews.
    """

    metadata = dict(row.metadata_ or {})
    metadata.pop("nativeFrame", None)
    return metadata


def _bridge_event_payload(row: Any) -> dict[str, Any]:
    projection = _project_bridge_event(row)
    metadata = _observability_metadata(row)
    metadata.pop("elicitation", None)
    if row.artifact_ref:
        metadata.setdefault("artifactRef", row.artifact_ref)
    metadata.setdefault("source", "omnigent_bridge")
    metadata.setdefault("sourceKind", row.event_type)
    metadata.update(projection.details)
    return {
        "id": row.event_id,
        "sequence": row.sequence,
        "timestamp": row.timestamp.isoformat(),
        "stream": _bridge_event_stream(row.direction, row.event_type),
        "text": projection.text,
        "kind": projection.kind,
        "bridgeSessionId": row.bridge_session_id,
        "sessionId": row.bridge_session_id,
        "session_id": row.bridge_session_id,
        "normalizedStatus": row.normalized_status,
        "artifactRef": row.artifact_ref,
        "metadata": metadata,
    }


@router.get("/bridge-sessions/resolve", response_model=BridgeSessionResolution)
async def resolve_omnigent_bridge_session_projection(
    workflow_id: str | None = Query(default=None, alias="workflowId"),
    run_id: str | None = Query(default=None, alias="runId"),
    step_execution_id: str | None = Query(default=None, alias="stepExecutionId"),
    agent_run_id: str | None = Query(default=None, alias="agentRunId"),
    idempotency_key: str | None = Query(default=None, alias="idempotencyKey"),
    _enabled: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_instance_access),
    service: Any = Depends(_get_execution_service),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
) -> BridgeSessionResolution:
    """Resolve the bridge session Workflow Chat should read before legacy logs."""

    try:
        row = await store.resolve_projection_session(
            workflow_id=workflow_id,
            run_id=run_id,
            step_execution_id=step_execution_id,
            agent_run_id=agent_run_id,
            idempotency_key=idempotency_key,
        )
    except BridgeProjectionAmbiguousError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "omnigent_bridge_session_unknown"},
        ) from exc
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "omnigent_bridge_session_unknown"},
        )
    await _authorize_bridge_session_projection(
        bridge_session_id=row.bridge_session_id,
        user=user,
        service=service,
        store=store,
    )
    page = await store.list_event_page(row.bridge_session_id, after=0, limit=1)
    launch = (
        getattr(row, "effective_launch_snapshot_json", None)
        if isinstance(getattr(row, "effective_launch_snapshot_json", None), dict)
        else {}
    )
    capabilities = _projection_capabilities(row)
    compatibility_profile = row.compatibility_profile
    historical_embedded = (
        str((getattr(row, "metadata_", None) or {}).get("hostProtocolMode") or "")
        == HOST_PROTOCOL_MODE_EMBEDDED
    )
    compatibility_evidence_ref = (
        str(launch.get("compatibilityEvidenceRef") or "") or None
    )
    authority = (
        launch.get("policyAuthority")
        if isinstance(launch.get("policyAuthority"), dict)
        else {}
    )
    return BridgeSessionResolution(
        bridge_session_id=row.bridge_session_id,
        workflow_id=row.moonmind_workflow_id,
        run_id=row.moonmind_run_id,
        step_execution_id=row.step_execution_id,
        agent_run_id=row.moonmind_agent_run_id,
        idempotency_key=row.idempotency_key,
        status=row.status,
        latest_sequence=page.latest_sequence,
        live_tailing_available=row.status not in _BRIDGE_TERMINAL_STATUSES,
        terminal_evidence_available=_terminal_envelope(row) is not None,
        compatibility_profile=compatibility_profile,
        provider_profile_id=row.provider_profile_id,
        provider_lease_ref=getattr(row, "provider_lease_id", None),
        credential_generation=getattr(row, "credential_generation", None),
        host_binding_ref=row.host_binding_ref,
        host_lease_ref=getattr(row, "host_lease_ref", None),
        host_mode=str(launch.get("hostMode") or "") or None,
        execution_profile_ref=str(launch.get("executionProfileRef") or "") or None,
        launch_policy_ref=str(launch.get("launchPolicyRef") or "") or None,
        policy_id=str(authority.get("policyId") or "") or None,
        policy_version=(
            int(authority["policyVersion"])
            if authority.get("policyVersion") is not None
            else None
        ),
        policy_digest=str(authority.get("policyDigest") or "") or None,
        policy_validation=(
            dict(authority["validation"])
            if isinstance(authority.get("validation"), dict)
            else None
        ),
        policy_snapshot_ref=str(authority.get("snapshotRef") or "") or None,
        effective_launch_snapshot_ref=str(launch.get("snapshotRef") or "") or None,
        provider_session_ref=row.omnigent_session_id,
        omnigent_host_ref=getattr(row, "omnigent_host_id", None),
        omnigent_runner_ref=getattr(row, "omnigent_runner_id", None),
        first_message_state=getattr(row, "first_message_state", None),
        capabilities=capabilities,
        compatibility_diagnostics={
            "bridgeMode": (
                HOST_PROTOCOL_MODE_EMBEDDED
                if historical_embedded
                else HOST_PROTOCOL_MODE_PROXY
            ),
            "compatibilityProfile": compatibility_profile,
            "hostMode": str(launch.get("hostMode") or "") or None,
            "authProfile": (
                str(launch.get("authProfile") or "") or "upstream_runner_tunnel"
                if historical_embedded
                else None
            ),
            "serverImage": str(launch.get("serverImageRef") or "") or None,
            "hostImage": str(launch.get("hostImageRef") or "") or None,
            "hostArchitecture": str(launch.get("hostArchitecture") or "") or None,
            "authGeneration": getattr(row, "credential_generation", None),
            "evidenceRef": compatibility_evidence_ref,
            "evidenceFresh": launch.get("compatibilityEvidenceFresh"),
            "lifecycleState": row.status,
            "supportedCapabilities": sorted(
                key for key, supported in capabilities.items() if supported
            ),
            "unsupportedCapabilities": sorted(
                key for key, supported in capabilities.items() if not supported
            ),
            "failureReason": (
                str(launch.get("compatibilityFailureReason") or "")
                or (
                    "historical_compatibility_evidence_not_recorded"
                    if historical_embedded and not compatibility_evidence_ref
                    else None
                )
            ),
            "rollbackRecommendation": (
                str(launch.get("rollbackRecommendation") or "")
                or None
                or (
                    _PROXY_ROLLBACK_RECOMMENDATION
                    if historical_embedded and not compatibility_evidence_ref
                    else None
                )
            ),
        },
        initial_retrieval=dict(
            ((getattr(row, "metadata_", None) or {}).get("initialRetrieval") or {})
        )
        or None,
    )


@router.get(
    "/bridge-sessions/{bridge_session_id}/events",
    response_model=BridgeEventPageResponse,
)
async def list_omnigent_bridge_session_events(
    bridge_session_id: str,
    after: int = Query(default=0, ge=0),
    cursor: int | None = Query(default=None, ge=0),
    limit: int = Query(default=100, ge=1, le=_BRIDGE_PAGE_MAX),
    # Annotated keeps plain defaults for callers outside FastAPI.
    tail: Annotated[
        bool,
        Query(description="Return the newest events instead of those after a cursor"),
    ] = False,
    before: Annotated[
        int | None,
        Query(ge=1, description="With tail, only return events with a lower sequence"),
    ] = None,
    _enabled: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_instance_access),
    service: Any = Depends(_get_execution_service),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
) -> BridgeEventPageResponse:
    """List Workflow Chat projection events for one bridge session (§15).

    A forward page follows ``after``/``cursor``. A ``tail`` page holds the
    newest events (below ``before`` when given), so a viewer can show recent
    history at once and load earlier pages on demand.
    """

    if (before is not None and not tail) or (tail and (after or cursor is not None)):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "invalid_bridge_event_page"},
        )
    await _authorize_bridge_session_projection(
        bridge_session_id=bridge_session_id,
        user=user,
        service=service,
        store=store,
    )
    effective_after = cursor if cursor is not None else after
    if tail:
        page = await store.list_event_tail_page(
            bridge_session_id, before=before, limit=limit
        )
        # Echo the position the page starts after, as a forward page does.
        first = page.rows[0].sequence if page.rows else before
        effective_after = (first or page.latest_sequence + 1) - 1
    else:
        page = await store.list_event_page(
            bridge_session_id, after=effective_after, limit=limit
        )
    session_row = await store.get_bridge_session(bridge_session_id)
    earliest = page.earliest_sequence
    has_earlier = (
        bool(page.rows) and earliest is not None and earliest < page.rows[0].sequence
    )
    gap = None
    if tail:
        # With nothing retained before the page, it names what expired below
        # where it starts, as a forward read from the start does. That holds
        # for an empty earlier page too: retention can pass ``before`` after
        # the viewer opened, and the history below it is then gone.
        if not has_earlier and effective_after > 0:
            gap = BridgeRetentionGap(
                requested_after=0, earliest_available=effective_after + 1
            )
    elif earliest is not None and effective_after + 1 < earliest:
        gap = BridgeRetentionGap(
            requested_after=effective_after, earliest_available=earliest
        )
    delivered = page.rows[-1].sequence if page.rows else effective_after
    envelope = _terminal_envelope(session_row)
    terminal = (
        envelope is not None and delivered >= page.latest_sequence and not page.has_more
    )
    return BridgeEventPageResponse(
        bridge_session_id=bridge_session_id,
        items=[_bridge_event_payload(row) for row in page.rows],
        after=effective_after,
        next_cursor=str(delivered) if page.rows else None,
        has_more=page.has_more,
        terminal=terminal,
        latest_sequence=page.latest_sequence,
        has_earlier=has_earlier,
        retention_gap=gap,
        terminal_envelope=envelope if terminal else None,
    )


@router.get("/bridge-sessions/{bridge_session_id}/resources", response_model=dict)
async def get_omnigent_bridge_session_resources(
    bridge_session_id: str,
    _enabled: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_instance_access),
    service: Any = Depends(_get_execution_service),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
) -> dict[str, Any]:
    """Return owner-authorized artifact evidence for one bridge session."""

    await _authorize_bridge_session_projection(
        bridge_session_id=bridge_session_id,
        user=user,
        service=service,
        store=store,
    )
    row = await store.get_bridge_session(bridge_session_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    projection = dict((row.terminal_refs or {}).get("resourceProjection") or {})
    if projection:
        return projection
    return {
        "schemaVersion": "moonmind.omnigent.resource_projection.v1",
        "completeness": (
            "pending" if row.status not in _BRIDGE_TERMINAL_STATUSES else "degraded"
        ),
        "unavailableReasons": (
            {}
            if row.status not in _BRIDGE_TERMINAL_STATUSES
            else {"resourceProjection": "Terminal resource evidence was not published."}
        ),
        "groups": [],
    }


async def _iter_bridge_event_journal(
    *,
    request: Request,
    store: OmnigentBridgeSessionStore,
    bridge_session_id: str,
    after: int,
):
    """Read one committed journal, including retention and terminal confirmation.

    Each poll is one journal read, which carries the session status; the
    session row, with its terminal details, is loaded once after the final
    event.
    """
    last_sequence = after
    idle_polls = 0
    while True:
        if await request.is_disconnected():
            return
        page = await store.list_event_page(
            bridge_session_id,
            after=last_sequence,
            limit=_BRIDGE_STREAM_PAGE_SIZE,
        )
        if (
            page.earliest_sequence is not None
            and last_sequence + 1 < page.earliest_sequence
        ):
            yield (
                "retention_gap",
                last_sequence,
                BridgeRetentionGap(
                    requested_after=last_sequence,
                    earliest_available=page.earliest_sequence,
                ),
            )
            return
        for row in page.rows:
            last_sequence = row.sequence
            idle_polls = 0
            yield "bridge_event", last_sequence, row
        if (
            page.session_status in _BRIDGE_TERMINAL_STATUSES
            and last_sequence >= page.latest_sequence
            and not page.has_more
        ):
            confirmation = await store.list_event_page(
                bridge_session_id,
                after=last_sequence,
                limit=1,
            )
            if confirmation.rows or confirmation.latest_sequence > last_sequence:
                continue
            session_row = await store.get_bridge_session(bridge_session_id)
            if _terminal_envelope(session_row) is not None:
                yield "terminal", last_sequence, session_row
                return
        if page.has_more:
            continue
        idle_polls += 1
        yield "keepalive", last_sequence, None
        if idle_polls >= _BRIDGE_STREAM_MAX_IDLE_POLLS:
            return
        await asyncio.sleep(_BRIDGE_STREAM_POLL_SECONDS)


@router.get("/bridge-sessions/{bridge_session_id}/stream")
async def stream_omnigent_bridge_session_events(
    bridge_session_id: str,
    request: Request,
    since: int | None = Query(default=None),
    cursor: int | None = Query(default=None, ge=0),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    _enabled: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_instance_access),
    service: Any = Depends(_get_execution_service),
    session: AsyncSession = Depends(get_async_session),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
) -> StreamingResponse:
    """Stream bridge session projection events as server-sent events (§15)."""

    await _authorize_bridge_session_projection(
        bridge_session_id=bridge_session_id,
        user=user,
        service=service,
        store=store,
    )
    # Authorization read through the request session, which FastAPI closes
    # only after the stream ends. The stream reads the store's own sessions.
    await session.close()
    try:
        header_cursor = int(last_event_id) if last_event_id else None
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail={"code": "invalid_bridge_event_cursor"}
        ) from exc
    # EventSource reconnects retain the original query string and add the most
    # recently delivered sequence as Last-Event-ID. Resume after the greatest
    # acknowledged sequence instead of rejecting that standard request shape.
    initial_cursor = max(
        (value for value in (cursor, header_cursor, since) if value is not None),
        default=0,
    )

    async def _event_stream():
        async for kind, sequence, value in _iter_bridge_event_journal(
            request=request,
            store=store,
            bridge_session_id=bridge_session_id,
            after=initial_cursor,
        ):
            if kind == "bridge_event":
                payload = json.dumps(
                    _bridge_event_payload(value), separators=(",", ":")
                )
                yield f"id: {sequence}\nevent: bridge_event\ndata: {payload}\n\n"
            elif kind == "terminal":
                envelope = _terminal_envelope(value)
                yield f"event: terminal\ndata: {envelope.model_dump_json(by_alias=True)}\n\n"
            elif kind == "retention_gap":
                yield f"event: retention_gap\ndata: {value.model_dump_json(by_alias=True)}\n\n"
            else:
                yield ": keepalive\n\n"

    return StreamingResponse(
        bounded_operator_stream(request, user, _event_stream()),
        media_type="text/event-stream",
    )


@router.post(
    _ROUTES.post_event,
    response_model=OmnigentOperationResponse,
    responses=_PUBLIC_ERROR_RESPONSES,
)
async def post_omnigent_session_event(
    session_id: str,
    payload: BridgeSessionEventRequest,
    request: Request,
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_instance_access),
    service: Any = Depends(_get_execution_service),
    proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
    registry: RetrievalCapabilityRegistry = Depends(get_capability_registry),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
) -> dict[str, Any]:
    """Apply Omnigent controls, including bridge-local harvest/clear policy."""

    control_facade, _ = await _resolve_session_control_facade(
        session_id=session_id,
        config=config,
        proxy=proxy,
        store=store,
    )
    if control_facade is None:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail={
                "code": "omnigent_bridge_mode_unsupported",
                "message": "Unsupported Omnigent bridge host protocol mode.",
            },
        )
    await _authorize_session_control(
        session_id=session_id,
        user=user,
        service=service,
        proxy=control_facade,
    )
    row = await store.get_session_by_provider_session_id(session_id)
    chat_binding_id = str(getattr(row, "chat_binding_id", "") or "").strip()
    if row is None or not chat_binding_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": CODE_SESSION_NOT_READY,
                "message": (
                    "This compatibility control has no canonical Workflow Chat "
                    "binding authority."
                ),
            },
        )

    required = required_capability_for_event(payload.type)
    caller_grants = await _caller_capabilities(row, user)
    capability_set = resolve_bridge_row_capabilities(
        row, caller_capabilities=caller_grants
    )
    if not capability_set.capabilities.get(required, False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": CODE_OPERATION_DENIED,
                "message": "The requested control is not permitted for this binding.",
            },
        )

    effective_key = _facade_idempotency_key(request) or f"mm-{uuid4().hex}"
    body = payload.model_dump(by_alias=True, exclude_none=True)
    try:
        scan_evidence = _enforce_native_outbound_scan(
            surface=NativeScanSurface.MESSAGE,
            body=body,
            idempotency_key=effective_key,
            chat_binding_id=chat_binding_id,
            user=user,
            operation="post_event",
        )
    except WorkflowChatFacadeError as exc:
        raise _http_error_from_bridge(exc) from exc
    preconditions = _mutation_preconditions(body)
    allow_terminal = required in {"harvestEvidence", "cleanupSession"}
    try:
        fresh_row, fresh_provider, fresh_capabilities = (
            await _revalidate_binding_before_mutation(
                store=store,
                chat_binding_id=chat_binding_id,
                expected_provider_session_id=session_id,
                expected_authority_digest=capability_set.authority_digest,
                user=user,
                allow_terminal_mutation=allow_terminal,
                **preconditions,
            )
        )
    except WorkflowChatFacadeError as exc:
        raise _http_error_from_bridge(exc) from exc
    if not fresh_capabilities.get(required, False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": CODE_OPERATION_DENIED, "message": "Capability revoked."},
        )
    request_time = datetime.now(tz=UTC).isoformat()
    try:
        claimed = await _claim_facade_message(
            store=store,
            row=fresh_row,
            event_type=payload.type,
            actor=instance_operator_principal(),
            idempotency_key=effective_key,
            payload_digest=scan_evidence.payload_digest,
            scan_evidence=scan_evidence,
            request_time=request_time,
            request_preconditions=preconditions,
        )
    except WorkflowChatFacadeError as exc:
        raise _http_error_from_bridge(exc) from exc
    if not claimed:
        prior = await _reconcile_facade_mutation(
            store=store,
            row=fresh_row,
            facade=control_facade,
            control_type=payload.type,
            idempotency_key=effective_key,
            provider_session_id=fresh_provider,
            chat_binding_id=chat_binding_id,
            actor=instance_operator_principal(),
            scan_evidence=scan_evidence,
            request_preconditions=preconditions,
        )
        if prior is not None:
            return prior
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": CODE_SESSION_NOT_READY,
                "message": "Prior delivery is not yet reconcilable.",
            },
        )
    dispatch_time = datetime.now(tz=UTC).isoformat()
    try:
        result = await _apply_owned_session_control(
            control_facade=control_facade,
            session_id=fresh_provider,
            payload=payload,
            config=config,
            actor=instance_operator_principal(),
            proxy=proxy,
            registry=registry,
            store=store,
        )
        await _record_facade_mutation_audit(
            store=store,
            row=fresh_row,
            control_type=payload.type,
            outcome="posted",
            actor=instance_operator_principal(),
            idempotency_key=effective_key,
            scan_evidence=scan_evidence,
            upstream_result=result,
            request_time=request_time,
            dispatch_time=dispatch_time,
            request_preconditions=preconditions,
        )
        return result
    except OmnigentBridgeError as exc:
        await _record_facade_mutation_audit(
            store=store,
            row=fresh_row,
            control_type=payload.type,
            outcome="delivery_unknown",
            actor=instance_operator_principal(),
            idempotency_key=effective_key,
            scan_evidence=scan_evidence,
            request_time=request_time,
            dispatch_time=dispatch_time,
            request_preconditions=preconditions,
        )
        raise _http_error_from_bridge(exc) from exc


async def _apply_owned_session_control(
    *, control_facade: Any, session_id: str, payload: BridgeSessionEventRequest,
    config: OmnigentBridgeConfig, actor: str,
    proxy: OmnigentBridgeSessionProxy | None,
    registry: RetrievalCapabilityRegistry, store: OmnigentBridgeSessionStore,
) -> dict[str, Any]:
    """Apply controls through the existing proxy and retrieval authority owners."""
    if proxy is None or control_facade is not proxy:
        raise OmnigentBridgeError(EMBEDDED_TRANSPORT_RETIRED_MESSAGE,
            status_code=410, code=EMBEDDED_TRANSPORT_RETIRED_CODE)
    if payload.type in {"clear_session", "reset_session"}:
        await _revoke_session_retrieval_authority(
            session_id=session_id, registry=registry, store=store, reason="session_replaced",
        )
    if payload.type in {"stop", "session.stop", "stop_session"}:
        await _revoke_session_retrieval_authority(
            session_id=session_id, registry=registry, store=store, reason="session_stopped",
        )
        return await proxy.stop_session(session_id)
    if payload.type in {"cleanup_session", "terminal_cleanup"}:
        raise OmnigentBridgeError("Typed owned-resource cleanup is unavailable in this mode.",
            failure_class="user_error", status_code=501, code="omnigent_bridge_capability_unavailable")
    return await proxy.post_event(session_id=session_id, event=payload)


async def _claim_owned_session_turn(
    *,
    store: OmnigentBridgeSessionStore,
    session_id: str,
    event_type: str,
    turn_source: TurnSource,
    actor: str,
    idempotency_key: str,
    payload_digest: str,
) -> dict[str, Any] | None:
    """Claim one canonical turn command for a provider-session-scoped mutation.

    Source: MoonLadderStudios/MoonMind#3707 §1. The provider-session surface is
    an ordinary instruction source, not an independent bridge authority: it
    resolves the same canonical session, records a distinct turn attempt, and
    fences incompatible cleanup before the provider is mutated. Sessions with no
    canonical projection yet (legacy proxy sessions without a bridge row) are not
    blocked -- there is no canonical authority to preserve.
    """

    row = await store.get_session_by_provider_session_id(session_id)
    if row is None:
        return None
    from moonmind.omnigent.control_plane.records import ControlPlaneOutcome
    from moonmind.omnigent.control_plane.turn_admission import (
        CanonicalTurnAdmissionRejected,
    )
    from moonmind.omnigent.control_plane.turn_commands import (
        CanonicalTurnAuthorityUnavailable,
    )

    try:
        claim = await store.claim_canonical_turn_command(
            row=row,
            command_type=event_type,
            turn_source=turn_source,
            idempotency_key=idempotency_key,
            payload_digest=payload_digest,
            actor_principal=str(actor) or None,
        )
    except CanonicalTurnAdmissionRejected as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": CODE_SESSION_NOT_READY,
                "message": (
                    "This session cannot accept the request without a new "
                    f"session ({exc.decision.value})."
                ),
            },
        ) from exc
    except CanonicalTurnAuthorityUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": CODE_SESSION_NOT_READY,
                "message": "The canonical session authority is unavailable.",
            },
        ) from exc
    if claim.outcome is ControlPlaneOutcome.ALREADY_APPLIED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": CODE_SESSION_NOT_READY,
                "message": "This request was already delivered to the provider.",
            },
        )
    if claim.outcome is not ControlPlaneOutcome.APPLIED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": CODE_SESSION_NOT_READY,
                "message": "The canonical turn command is owned by another delivery.",
            },
        )
    return {
        "workflowId": str(getattr(row, "moonmind_workflow_id", "") or ""),
        "idempotencyKey": idempotency_key,
    }


async def _settle_owned_session_turn(
    *,
    store: OmnigentBridgeSessionStore,
    claim: Mapping[str, Any] | None,
    delivered: bool,
) -> None:
    """Settle the canonical command with the outcome that actually occurred."""

    if not claim:
        return
    from moonmind.omnigent.control_plane.records import ControlPlaneOutcome

    try:
        await store.settle_canonical_turn_command(
            workflow_id=str(claim["workflowId"]),
            idempotency_key=str(claim["idempotencyKey"]),
            outcome=(
                ControlPlaneOutcome.APPLIED
                if delivered
                else ControlPlaneOutcome.DELIVERY_UNKNOWN
            ),
        )
    except Exception:
        logger.exception("Canonical Omnigent turn settlement remains pending")


@router.post(
    _ROUTES.resolve_elicitation,
    response_model=OmnigentOperationResponse,
    responses=_PUBLIC_ERROR_RESPONSES,
)
async def resolve_omnigent_elicitation(
    session_id: str,
    elicitation_id: str,
    payload: dict[str, Any],
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_instance_access),
    service: Any = Depends(_get_execution_service),
    proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
) -> dict[str, Any]:
    """Resolve a pending Omnigent elicitation through the bridge surface."""

    facade, _ = await _resolve_session_control_facade(
        session_id=session_id,
        config=config,
        proxy=proxy,
        store=store,
    )
    if facade is None:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail={
                "code": "omnigent_bridge_mode_unsupported",
                "message": "Unsupported bridge mode",
            },
        )
    await _authorize_session_control(
        session_id=session_id, user=user, service=service, proxy=facade
    )
    # An approval response is a canonical turn like any other instruction
    # source (#3707 §1): claim the fenced turn command before the provider
    # mutation so this surface cannot become an independent bridge authority.
    claimed = await _claim_owned_session_turn(
        store=store,
        session_id=session_id,
        event_type="resolve_elicitation",
        turn_source=TurnSource.APPROVAL_RESPONSE,
        actor=instance_operator_principal(),
        idempotency_key=f"elicitation:{session_id}:{elicitation_id}",
        payload_digest=canonical_payload_digest(payload or {}),
    )
    try:
        result = await facade.resolve_elicitation(
            session_id=session_id,
            elicitation_id=elicitation_id,
            payload=payload,
        )
    except OmnigentBridgeError as exc:
        await _settle_owned_session_turn(
            store=store, claim=claimed, delivered=False
        )
        raise _http_error_from_bridge(exc) from exc
    except BaseException:
        await _settle_owned_session_turn(
            store=store, claim=claimed, delivered=False
        )
        raise
    await _settle_owned_session_turn(store=store, claim=claimed, delivered=True)
    return result


@router.get(
    _ROUTES.agents,
    response_model=list[OmnigentAgentResponse],
    response_model_exclude_none=True,
    responses=_PUBLIC_ERROR_RESPONSES,
)
async def list_omnigent_agents(
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    _user: OperatorAdmission = Depends(get_instance_access),
    proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
) -> list[dict[str, Any]]:
    """Proxy the Omnigent agent catalog (OB-§4.1)."""

    try:
        _reject_new_embedded_transport_admission(config)
        facade = proxy
        if facade is None:
            raise OmnigentBridgeError("Unsupported bridge mode", status_code=501)
        agents = await facade.list_agents()
        try:
            await project_upstream_inventory(
                endpoint_ref="default",
                bridge_mode=str(config.host_protocol_mode),
                inventory=agents,
            )
        except Exception:
            # Projection evidence is auxiliary to the authenticated inventory
            # response and must not overwrite primary bridge success.
            logger.exception("Failed to persist Omnigent agent inventory projection")
        return agents
    except OmnigentBridgeError as exc:
        try:
            await project_upstream_inventory_failure(
                endpoint_ref="default",
                bridge_mode=str(config.host_protocol_mode),
                error=str(exc),
            )
        except Exception:
            logger.exception("Failed to record Omnigent inventory sync failure")
        raise _http_error_from_bridge(exc) from exc


@router.get(
    _ROUTES.hosts,
    response_model=list[OmnigentHostResponse],
    response_model_exclude_none=True,
    responses=_PUBLIC_ERROR_RESPONSES,
)
async def list_omnigent_hosts(
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    _user: OperatorAdmission = Depends(get_instance_access),
    proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
) -> list[dict[str, Any]]:
    """Expose bounded host readiness metadata; callers cannot select a host."""

    try:
        _reject_new_embedded_transport_admission(config)
        facade = proxy
        if facade is None:
            raise OmnigentBridgeError("Unsupported bridge mode", status_code=501)
        hosts = await facade.list_hosts()
        policy_authority = await _resolve_bridge_policy_authority_optional()
        readiness = config.readiness()
        diagnostics = _compatibility_diagnostics(
            config=config,
            readiness=readiness,
            policy_authority=policy_authority,
        )
        return [
            {
                **host,
                "compatibilityDiagnostics": {
                    **diagnostics,
                    "lifecycleState": host.get("status"),
                    "supportedCapabilities": sorted(
                        str(item) for item in host.get("capabilities", [])
                    ),
                },
            }
            for host in hosts
        ]
    except OmnigentBridgeError as exc:
        raise _http_error_from_bridge(exc) from exc


@router.get(
    _ROUTES.stream_events,
    response_class=StreamingResponse,
    responses={
        200: {
            "content": {
                "text/event-stream": {"schema": OmnigentStreamEvent.model_json_schema()}
            }
        },
        **_PUBLIC_ERROR_RESPONSES,
    },
)
async def stream_upstream_omnigent_events(
    session_id: str,
    _request: Request,
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    user: OperatorAdmission = Depends(get_instance_access),
    service: Any = Depends(_get_execution_service),
    session: AsyncSession = Depends(get_async_session),
    proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
) -> StreamingResponse:
    facade, _ = await _resolve_session_control_facade(
        session_id=session_id,
        config=config,
        proxy=proxy,
        store=store,
    )
    retained_row = None
    if facade is None:
        retained_row = await store.get_session_by_provider_session_id(session_id)
        if (
            retained_row is None
            or not decode_embedded_retained_session(dict(retained_row.metadata_ or {}))[
                "isEmbedded"
            ]
        ):
            raise HTTPException(
                status_code=404, detail={"code": "omnigent_bridge_session_unknown"}
            )
        await _authorize_bridge_session_projection(
            bridge_session_id=retained_row.bridge_session_id,
            user=user,
            service=service,
            store=store,
        )
    else:
        await _authorize_session_control(
            session_id=session_id,
            user=user,
            service=service,
            proxy=facade,
            reading="session events",
        )
    event_after = 0
    if last_event_id:
        try:
            event_after = max(int(last_event_id), 0)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "omnigent_bridge_invalid_event_cursor"},
            ) from exc
    # As for the projection stream: release the connection authorization used
    # before streaming from the store or the upstream session.
    await session.close()

    async def _stream():
        try:
            if retained_row is not None:
                async for kind, sequence, value in _iter_bridge_event_journal(
                    request=_request,
                    store=store,
                    bridge_session_id=retained_row.bridge_session_id,
                    after=event_after,
                ):
                    if kind == "keepalive":
                        yield ": keepalive\n\n"
                        continue
                    if kind == "retention_gap":
                        yield f"event: retention_gap\ndata: {value.model_dump_json(by_alias=True)}\n\n"
                        continue
                    if kind == "terminal":
                        event = {
                            "schemaVersion": "moonmind.omnigent_bridge.event.v1",
                            "sequence": sequence,
                            "type": "terminal",
                            "status": value.status,
                            "terminal": True,
                            "evidenceAvailable": bool(
                                value.terminal_refs
                                or value.diagnostics_ref
                                or value.final_snapshot_ref
                            ),
                        }
                    else:
                        event = {
                            "schemaVersion": "moonmind.omnigent_bridge.event.v1",
                            "id": value.event_id,
                            "sequence": sequence,
                            "type": value.event_type,
                            "timestamp": value.timestamp.isoformat(),
                            "status": value.normalized_status,
                            "text": value.text_preview,
                            "artifactRef": value.artifact_ref,
                            "metadata": _observability_metadata(value),
                        }
                    OmnigentStreamEvent.model_validate(event)
                    yield f"id: {sequence}\ndata: {json.dumps(event, separators=(',', ':'))}\n\n"
                return
            stream = facade.stream_events(session_id, after=event_after)
            async for event in stream:
                event_id = ""
                sequence = event.get("sequence")
                if isinstance(sequence, int) and sequence >= 0:
                    event_id = f"id: {sequence}\n"
                yield (
                    f"{event_id}data: {json.dumps(event, separators=(',', ':'))}\n\n"
                )
        except (OmnigentBridgeError, ValidationError) as exc:
            code = (
                exc.code
                if isinstance(exc, OmnigentBridgeError)
                else "omnigent_bridge_schema_version_unsupported"
            )
            payload = {
                "code": code,
                "message": "The upstream Omnigent event stream became unavailable.",
            }
            yield f"event: error\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"

    return StreamingResponse(
        bounded_operator_stream(_request, user, _stream()),
        media_type="text/event-stream",
    )


async def _owned_resource(
    *,
    operation: str,
    session_id: str,
    value: str | None,
    user: OperatorAdmission,
    service: Any,
    config: OmnigentBridgeConfig,
    proxy: OmnigentBridgeSessionProxy | None,
    store: OmnigentBridgeSessionStore,
):
    resolved, _ = await _resolve_session_control_facade(
        session_id=session_id,
        config=config,
        proxy=proxy,
        store=store,
    )
    await _authorize_session_control(
        session_id=session_id,
        user=user,
        service=service,
        proxy=resolved,
        reading=operation.replace("_", " "),
    )
    try:
        return await resolved.get_resource(operation, session_id, value)
    except OmnigentBridgeError as exc:
        raise _http_error_from_bridge(exc) from exc


@router.get(_ROUTES.changed_files, response_model=dict)
async def list_omnigent_changed_files(
    session_id: str,
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_instance_access),
    service: Any = Depends(_get_execution_service),
    proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
):
    return await _owned_resource(
        operation="changed_files",
        session_id=session_id,
        value=None,
        user=user,
        service=service,
        config=config,
        proxy=proxy,
        store=store,
    )


@router.get(_ROUTES.workspace_files, response_model=dict)
async def list_omnigent_workspace_files(
    session_id: str,
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_instance_access),
    service: Any = Depends(_get_execution_service),
    proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
):
    return await _owned_resource(
        operation="workspace_files",
        session_id=session_id,
        value=None,
        user=user,
        service=service,
        config=config,
        proxy=proxy,
        store=store,
    )


@router.get(
    _ROUTES.workspace_file,
    responses={200: {"content": {"application/octet-stream": {}}}},
)
async def get_omnigent_workspace_file(
    session_id: str,
    path: str,
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_instance_access),
    service: Any = Depends(_get_execution_service),
    proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
) -> Response:
    content = await _owned_resource(
        operation="workspace_file",
        session_id=session_id,
        value=path,
        user=user,
        service=service,
        config=config,
        proxy=proxy,
        store=store,
    )
    return Response(content=content, media_type="application/octet-stream")


@router.get(
    _ROUTES.workspace_diffs,
    responses={200: {"content": {"text/x-diff": {}}}},
)
async def get_omnigent_workspace_diff(
    session_id: str,
    path: str,
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_instance_access),
    service: Any = Depends(_get_execution_service),
    proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
) -> Response:
    content = await _owned_resource(
        operation="workspace_diff",
        session_id=session_id,
        value=path,
        user=user,
        service=service,
        config=config,
        proxy=proxy,
        store=store,
    )
    return Response(content=content, media_type="text/x-diff")


@router.get(_ROUTES.session_files, response_model=dict)
async def list_omnigent_session_files(
    session_id: str,
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_instance_access),
    service: Any = Depends(_get_execution_service),
    proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
):
    return await _owned_resource(
        operation="session_files",
        session_id=session_id,
        value=None,
        user=user,
        service=service,
        config=config,
        proxy=proxy,
        store=store,
    )


@router.get(
    _ROUTES.session_file,
    responses={200: {"content": {"application/octet-stream": {}}}},
)
async def get_omnigent_session_file(
    session_id: str,
    file_id: str,
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_instance_access),
    service: Any = Depends(_get_execution_service),
    proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
) -> Response:
    content = await _owned_resource(
        operation="session_file",
        session_id=session_id,
        value=file_id,
        user=user,
        service=service,
        config=config,
        proxy=proxy,
        store=store,
    )
    return Response(content=content, media_type="application/octet-stream")


@router.put("/host-auth/profile", responses=_EMBEDDED_RETIRED_RESPONSE)
async def put_embedded_host_auth_profile() -> None:
    """Keep a bounded retirement response for recorded transport URLs."""
    _raise_embedded_transport_removed()


@router.post("/host-auth/rotate", responses=_EMBEDDED_RETIRED_RESPONSE)
async def rotate_embedded_host_auth_profile() -> None:
    """Keep a bounded retirement response for recorded transport URLs."""
    _raise_embedded_transport_removed()


@router.post("/host-auth/revoke", responses=_EMBEDDED_RETIRED_RESPONSE)
async def revoke_embedded_host_auth_profile() -> None:
    """Keep a bounded retirement response for recorded transport URLs."""
    _raise_embedded_transport_removed()


@router.post("/v1/hosts/register", responses=_EMBEDDED_RETIRED_RESPONSE)
async def register_embedded_omnigent_host() -> None:
    """Keep a bounded retirement response for recorded transport URLs."""
    _raise_embedded_transport_removed()


@router.websocket("/v1/hosts/{host_id}/tunnel")
async def embedded_omnigent_host_tunnel(websocket: WebSocket, host_id: str) -> None:
    await websocket.close(code=4404, reason=_EMBEDDED_TRANSPORT_RETIRED_CLOSE_REASON)


@router.websocket("/v1/runners/{runner_id}/tunnel")
async def embedded_omnigent_runner_tunnel(websocket: WebSocket, runner_id: str) -> None:
    await websocket.close(code=4404, reason=_EMBEDDED_TRANSPORT_RETIRED_CLOSE_REASON)


@router.post("/v1/hosts/{host_id}/heartbeat", responses=_EMBEDDED_RETIRED_RESPONSE)
async def heartbeat_embedded_omnigent_host(host_id: str) -> None:
    """Keep a bounded retirement response for recorded transport URLs."""
    _raise_embedded_transport_removed()


@router.post(
    "/v1/hosts/{host_id}/sessions/{session_id}/events",
    responses=_EMBEDDED_RETIRED_RESPONSE,
)
async def ingest_embedded_omnigent_host_event(host_id: str, session_id: str) -> None:
    """Keep a bounded retirement response for recorded transport URLs."""
    _raise_embedded_transport_removed()


# ---------------------------------------------------------------------------
# Binding-scoped Workflow Chat facade (MoonLadderStudios/MoonMind#3634)
#
# The native Omnigent web application drives one binding-scoped surface keyed by
# an opaque ``chatBindingId`` (docs/Omnigent/OmnigentBridge.md §4.2, §5.2):
#
#   /api/workflow-chat-bindings/{chatBindingId}/omnigent/{path}
#
# Every request (and every SSE reconnect) independently authenticates the
# MoonMind caller, resolves the durable binding, authorizes the caller against
# the bound Workflow Execution and requested operation, verifies session
# references map to the one bound provider session, recomputes capabilities from
# trusted state, strips MoonMind credentials, injects server-side upstream
# authority, and fails closed before any unauthorized upstream access.
#
# Binding resolution seam: allocation of the dedicated opaque ``chat_binding_id``
# column (§7.1) is MoonLadderStudios/MoonMind#3633. Until it lands, the facade
# resolves ``chatBindingId`` through the durable bridge session — the existing
# opaque, server-owned MoonMind key. The provider session id and upstream
# endpoint stay server-side, so the browser contract is unchanged when a
# dedicated lookup is introduced (swap ``_resolve_chat_binding_row`` only).
# ---------------------------------------------------------------------------

WORKFLOW_CHAT_BINDINGS_MOUNT_PATH = "/api/workflow-chat-bindings"

workflow_chat_router = APIRouter(tags=["Omnigent Workflow Chat"])

_FACADE_MAX_BODY_BYTES = 1 * 1024 * 1024
# Full caller reauthorization cadence while a stream is open. Each new SSE
# connection (including every EventSource reconnect) is fully authorized by the
# route dependencies; a long-lived open stream additionally re-verifies binding
# authority on this cadence so it cannot silently outlive revoked authority.
_FACADE_STREAM_REAUTH_EVERY_POLLS = 15


async def _resolve_chat_binding_row(
    *, chat_binding_id: str, store: OmnigentBridgeSessionStore
) -> Any | None:
    """Resolve the durable binding row for an opaque ``chatBindingId``.

    Single resolution seam (see module note). MoonLadderStudios/MoonMind#3633
    added the dedicated opaque ``chat_binding_id`` column, so the browser-facing
    id is resolved by that column. The resolved row's server-owned
    ``bridge_session_id`` is what journal and terminal lookups use.
    """

    return await store.get_session_by_chat_binding_id(chat_binding_id)


def _audit_facade(
    *,
    outcome: str,
    operation: str,
    chat_binding_id: str,
    user: Any,
    reason: str | None = None,
    scan_evidence: NativeScanEvidence | None = None,
) -> None:
    """Record bounded, non-disclosing audit evidence for the facade boundary.

    Security-relevant denials and mutations are logged server-side with the
    binding id and caller only. The record never states whether an alternate
    provider session exists, matching the non-enumerating browser contract.

    When an outbound scan produced a decision, its bounded evidence (scanner
    policy ref, payload digest, outcome, and redacted finding categories/safe
    locations) is recorded too — never the detected value or the message body.
    """

    scan_suffix = ""
    if scan_evidence is not None:
        parts = [
            f"scanOutcome={scan_evidence.outcome}",
            f"scannerPolicyRef={scan_evidence.scanner_policy_ref}",
            f"payloadDigest={scan_evidence.payload_digest}",
        ]
        if scan_evidence.findings:
            categories = sorted(
                {finding.category for finding in scan_evidence.findings}
            )
            parts.append(f"findingCategories={','.join(categories)}")
            parts.append(
                "findingLocations="
                + ",".join(finding.location for finding in scan_evidence.findings)
            )
        scan_suffix = " " + " ".join(parts)
    logger.info(
        "omnigent.workflow_chat_facade outcome=%s operation=%s binding=%s caller=%s%s%s",
        outcome,
        operation,
        chat_binding_id,
        workflow_chat_actor(user),
        f" reason={reason}" if reason else "",
        scan_suffix,
    )


def _binding_unknown_error() -> WorkflowChatFacadeError:
    """One non-enumerating error shared by unknown-binding and unauthorized-caller.

    Returning the same typed 404 for a missing binding and for a caller that does
    not own an existing binding prevents enumerating which binding ids exist and
    never reveals whether an alternate provider session exists (OB-§4.2).
    """

    return WorkflowChatFacadeError(
        "No Workflow Chat binding resolves the requested id.",
        failure_class="user_error",
        status_code=status.HTTP_404_NOT_FOUND,
        code=CODE_BINDING_UNKNOWN,
    )


async def _resolve_and_authorize_chat_binding(
    *,
    chat_binding_id: str,
    operation: str,
    user: OperatorAdmission,
    service: Any,
    store: OmnigentBridgeSessionStore,
) -> Any:
    """Resolve the durable binding and authorize the caller, failing closed.

    Implements OB-§4.2 steps 1-3 for one request: authenticate (already enforced
    by the route dependency), resolve the durable binding, and authorize the
    caller against the bound Workflow Execution. Unknown binding and unauthorized
    caller collapse to one non-enumerating response; the audit record carries the
    precise reason.
    """

    row = await _resolve_chat_binding_row(chat_binding_id=chat_binding_id, store=store)
    if row is None:
        _audit_facade(
            outcome="denied",
            operation=operation,
            chat_binding_id=chat_binding_id,
            user=user,
            reason="binding_unknown",
        )
        raise _binding_unknown_error()
    workflow_id = str(getattr(row, "moonmind_workflow_id", "") or "").strip()
    # Whoever may read the run finds its binding. What they may do with it is
    # decided from their capabilities at every handoff.
    if isinstance(user, OperatorAdmission):
        if await may_access_run(user, workflow_id, RunAccess.READ, what="chat history"):
            return row
        _audit_facade(
            outcome="denied",
            operation=operation,
            chat_binding_id=chat_binding_id,
            user=user,
            reason="caller_unauthorized",
        )
        raise _binding_unknown_error()
    metadata = dict(getattr(row, "metadata_", None) or {})
    caller_authorities = metadata.get("callerAuthorities")
    caller_id = str(getattr(user, "id", "") or "")
    # A durable, principal-specific sharing grant authorizes binding discovery;
    # its capability map is still intersected independently for every request.
    # Missing/empty grants never turn a guessed viewer into an owner.
    if (
        isinstance(caller_authorities, Mapping)
        and isinstance(caller_authorities.get(caller_id), Mapping)
        and any(value is True for value in caller_authorities[caller_id].values())
    ):
        return row
    agent_run_id = str(getattr(row, "moonmind_agent_run_id", "") or "").strip() or None
    principal = await resolve_execution_principal(
        user=user,
        service=service,
        workflow_id_header=workflow_id,
        agent_run_id_header=agent_run_id,
    )
    if not principal.workflow_id:
        _audit_facade(
            outcome="denied",
            operation=operation,
            chat_binding_id=chat_binding_id,
            user=user,
            reason="caller_unauthorized",
        )
        raise _binding_unknown_error()
    return row


# Upstream/topology keys that must never reach the browser, at any nesting
# depth. Dropped from every mapping in a virtualized response — not only the
# root — so a list result (e.g. ``GET v1/agents``) or a nested snapshot/resource
# object cannot preserve ``endpoint``, ``host_id``, ``runner_id``, or MoonMind
# binding metadata (OB-§4.2: provider topology stays server-side).
_FACADE_TOPOLOGY_KEYS: frozenset[str] = frozenset(
    {
        "moonmind",
        "host_id",
        "hostId",
        "runner_id",
        "runnerId",
        "endpoint",
        "endpoint_ref",
        "endpointRef",
        "base_url",
        "baseUrl",
        "upstream_url",
        "upstreamUrl",
    }
)


def _virtualize_identity(
    payload: Any, *, provider_session_id: str, chat_binding_id: str
) -> Any:
    """Replace the provider session id and drop upstream topology at any depth.

    Exact-match occurrences of the provider session id become the virtual
    ``chatBindingId``, and upstream topology fields (endpoint, host, runner, and
    MoonMind binding metadata) are dropped from every mapping.
    """

    if isinstance(payload, str):
        if provider_session_id and payload == provider_session_id:
            return chat_binding_id
        return payload
    if isinstance(payload, dict):
        return {
            key: _virtualize_identity(
                item,
                provider_session_id=provider_session_id,
                chat_binding_id=chat_binding_id,
            )
            for key, item in payload.items()
            if key not in _FACADE_TOPOLOGY_KEYS
        }
    if isinstance(payload, list):
        return [
            _virtualize_identity(
                item,
                provider_session_id=provider_session_id,
                chat_binding_id=chat_binding_id,
            )
            for item in payload
        ]
    return payload


def _virtualize_facade_payload(
    payload: Any, *, provider_session_id: str, chat_binding_id: str
) -> Any:
    """Rewrite a response so no server-side identity reaches the browser.

    Besides ``_virtualize_identity``, a response object's own ``id`` is the
    binding. Provider session id and upstream endpoint never leave the server
    (``exposeProviderSessionId: false``).
    """

    rewritten = _virtualize_identity(
        payload,
        provider_session_id=provider_session_id,
        chat_binding_id=chat_binding_id,
    )
    if isinstance(rewritten, dict):
        if "id" in rewritten or "session_id" in rewritten or "sessionId" in rewritten:
            rewritten["id"] = chat_binding_id
    return rewritten


async def _read_facade_json_body(request: Request) -> dict[str, Any]:
    """Read a bounded JSON object body for a facade mutation, or fail closed."""

    content_type = str(request.headers.get("content-type") or "").split(";")[0].strip()
    if content_type.lower() != "application/json":
        raise WorkflowChatFacadeError(
            "This operation requires an application/json request body.",
            failure_class="user_error",
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            code=CODE_UNSUPPORTED_MEDIA_TYPE,
        )

    def _too_large() -> WorkflowChatFacadeError:
        return WorkflowChatFacadeError(
            "The request body exceeds the Workflow Chat facade limit.",
            failure_class="user_error",
            status_code=413,
            code=CODE_PAYLOAD_TOO_LARGE,
        )

    # Reject an oversized *declared* length before reading a single byte so an
    # authenticated client cannot make the API buffer a very large payload just
    # to receive the 413 (OB-§4.2 resource boundary).
    declared_length = request.headers.get("content-length")
    if declared_length is not None:
        try:
            if int(declared_length) > _FACADE_MAX_BODY_BYTES:
                raise _too_large()
        except ValueError as exc:
            raise WorkflowChatFacadeError(
                "The request declared an invalid content length.",
                failure_class="user_error",
                status_code=status.HTTP_400_BAD_REQUEST,
                code=CODE_MALFORMED_PAYLOAD,
            ) from exc

    raw = await _read_bounded_facade_body(request)
    try:
        parsed = json.loads(raw or b"{}")
    except (json.JSONDecodeError, ValueError) as exc:
        raise WorkflowChatFacadeError(
            "The request body is not valid JSON.",
            failure_class="user_error",
            status_code=status.HTTP_400_BAD_REQUEST,
            code=CODE_MALFORMED_PAYLOAD,
        ) from exc
    if not isinstance(parsed, dict):
        raise WorkflowChatFacadeError(
            "The request body must be a JSON object.",
            failure_class="user_error",
            status_code=status.HTTP_400_BAD_REQUEST,
            code=CODE_MALFORMED_PAYLOAD,
        )
    return parsed


def _facade_liveness_state(row: Any) -> str:
    status_value = str(getattr(row, "status", "") or "").strip().lower()
    if is_read_only(status_value):
        return "ended"
    if not str(getattr(row, "omnigent_session_id", "") or "").strip():
        return "starting"
    return "available"


def _durable_terminal_snapshot(
    row: Any, *, chat_binding_id: str, capabilities: dict[str, bool]
) -> dict[str, Any]:
    """Build a read-only bootstrap snapshot from the durable projection.

    Captured final snapshots, journals, and terminal refs remain readable after
    runtime cleanup without a live upstream session. No server-side identity
    is included.
    """

    envelope = _terminal_envelope(row)
    snapshot: dict[str, Any] = {
        "id": chat_binding_id,
        "sessionId": chat_binding_id,
        "status": str(getattr(row, "status", "") or ""),
        "readOnly": True,
        "capabilities": capabilities,
        "providerSessionAvailable": False,
    }
    if envelope is not None:
        snapshot["terminal"] = envelope.model_dump(by_alias=True)
    return snapshot


# The session read options reviewed for a binding. No other name is forwarded.
_SESSION_READ_OPTIONS = (
    "include_items",
    "include_liveness",
    "include_usage",
    "refresh_state",
)


def _session_read_options(query_params: Any) -> dict[str, bool]:
    """Return the reviewed read options that the native UI sent."""

    options: dict[str, bool] = {}
    for name in _SESSION_READ_OPTIONS:
        values = query_params.getlist(name)
        if not values:
            continue
        if values not in (["true"], ["false"]):
            raise WorkflowChatFacadeError(
                "The session read options are invalid.",
                failure_class="user_error",
                status_code=status.HTTP_400_BAD_REQUEST,
                code=CODE_MALFORMED_PAYLOAD,
            )
        options[name] = values == ["true"]
    return options


async def _terminal_bootstrap_snapshot(
    row: Any,
    *,
    chat_binding_id: str,
    capabilities: dict[str, bool],
    facade: Any,
    read_options: Mapping[str, bool] | None = None,
) -> dict[str, Any]:
    read_options = read_options or {}
    snapshot = _durable_terminal_snapshot(
        row,
        chat_binding_id=chat_binding_id,
        capabilities=capabilities,
    )
    if not getattr(row, "final_snapshot_ref", None):
        return snapshot
    captured = await _captured_terminal_snapshot(row)
    if captured is not None:
        # Like a live snapshot, carry the latest items; the rest are paged. The
        # saved usage costs nothing to include, which spares a second read.
        newest = (
            captured["items"][-OMNIGENT_SNAPSHOT_ITEM_LIMIT:]
            if read_options.get("include_items", True)
            else []
        )
        return {**captured, "items": newest, **snapshot}
    if facade is None:
        # Legacy embedded harvests can contain only durable diagnostics. Their
        # metadata remains readable without a transport or an invented transcript.
        return snapshot
    return await facade.get_session(row.omnigent_session_id, **read_options)


def _terminal_items_query(query_params: Any) -> tuple[int, str | None, str | None, str]:
    """Validate the stock transcript pagination query for durable replay."""

    try:
        limit = int(str(query_params.get("limit") or "100"))
    except (TypeError, ValueError) as exc:
        raise WorkflowChatFacadeError(
            "The transcript page limit is invalid.",
            failure_class="user_error",
            status_code=400,
            code=CODE_MALFORMED_PAYLOAD,
        ) from exc
    order = str(query_params.get("order") or "asc").strip().lower()
    after = str(query_params.get("after") or "").strip() or None
    before = str(query_params.get("before") or "").strip() or None
    if not 1 <= limit <= 1000 or order not in {"asc", "desc"} or (after and before):
        raise WorkflowChatFacadeError(
            "The transcript pagination query is invalid.",
            failure_class="user_error",
            status_code=400,
            code=CODE_MALFORMED_PAYLOAD,
        )
    return limit, after, before, order


def _durable_provider_session_id(row: Any) -> str:
    """Recover the internal provider id needed only for response redaction."""

    metadata = dict(getattr(row, "metadata_", None) or {})
    authority = dict(metadata.get("capabilityAuthority") or {})
    provider_session_id = str(authority.get("providerSessionId") or "").strip()
    if provider_session_id:
        return provider_session_id
    journal = metadata.get(BRIDGE_EVENT_JOURNAL_KEY)
    if isinstance(journal, list):
        for event in reversed(journal):
            if (
                not isinstance(event, dict)
                or event.get("type") != SESSION_CREATED_EVENT_TYPE
            ):
                continue
            provider_session_id = str(event.get("omnigentSessionId") or "").strip()
            if provider_session_id:
                return provider_session_id
    return str(getattr(row, "omnigent_session_id", "") or "").strip()


def _captured_native_item(item: Any) -> Any:
    """Expose stored item payloads in the native API's flat representation."""

    if not isinstance(item, dict) or not isinstance(item.get("data"), dict):
        return item
    payload = {key: value for key, value in item["data"].items() if value is not None}
    envelope = {
        key: value for key, value in item.items() if key != "data" and value is not None
    }
    return {**payload, **envelope}


def _transcript_gap_notice(gap: str, oldest_item: Any) -> dict[str, Any]:
    """Build the native item that stands where a saved transcript stops.

    The native UI drops a failed older page without a word, so the gap has to
    arrive as an item. ``level: info`` renders as a neutral notice there.
    """

    notice = {
        "id": "moonmind-transcript-gap",
        "type": "error",
        # The UI skips items without a response id.
        "response_id": "moonmind-transcript-gap",
        "status": "completed",
        "source": "harness",
        "code": "moonmind_transcript_incomplete",
        "level": "info",
        "title": "Earlier messages in this conversation were not saved",
        "message": (
            "MoonMind could not save this conversation's oldest messages before its "
            f"agent session ended ({gap})."
        ),
    }
    if gap == TRANSCRIPT_UNVERIFIED:
        notice["title"] = "Earlier messages in this conversation may be missing"
        notice["message"] = (
            "This conversation was saved by a MoonMind version that kept only its "
            f"latest {OMNIGENT_SNAPSHOT_ITEM_LIMIT} items."
        )
    if isinstance(oldest_item, dict) and "created_at" in oldest_item:
        notice["created_at"] = oldest_item["created_at"]
    return notice


async def _read_captured_evidence(row: Any, ref: str) -> dict[str, Any]:
    """Read one saved document with no more access than the row's own workflow."""

    gateway = (
        LocalOmnigentArtifactGateway()
        if ref.startswith("artifact://omnigent/")
        else TemporalOmnigentArtifactGateway(
            async_session_maker,
            principal=f"workflow:{row.moonmind_workflow_id}",
            access=ArtifactAccessContext.for_execution(row.moonmind_workflow_id),
        )
    )
    captured = json.loads(await gateway.read_text(ref))
    if not isinstance(captured, dict):
        raise ValueError("Invalid captured evidence")
    return captured


async def _captured_terminal_snapshot(row: Any) -> dict[str, Any] | None:
    """Read authorized history, distinguishing diagnostic-only captures."""
    from moonmind.workflows.temporal.artifacts import TemporalArtifactError

    ref = str(getattr(row, "final_snapshot_ref", None) or "").strip()
    try:
        if not ref:
            raise OmnigentArtifactError("No captured final snapshot")
        captured = await _read_captured_evidence(row, ref)
        provider_id = _durable_provider_session_id(row)
        if not provider_id or captured.get("id") not in (None, provider_id):
            raise ValueError("Captured transcript identity mismatch")
        if "items" not in captured:
            # Error handlers capture diagnostics even when the provider's
            # transcript remains readable. Only this authorized, valid shape
            # can fall back; store denial or corrupt history never bypasses it.
            diagnostic = (
                captured.get("status") == "failed"
                or "failureCode" in captured
                or isinstance(captured.get("summary"), str)
            )
            if (
                diagnostic
                and getattr(row, "omnigent_session_id", None)
                and not (getattr(row, "metadata_", None) or {}).get(
                    PROVIDER_SESSION_DELETED_KEY
                )
            ):
                return None
            raise ValueError("Captured evidence has no transcript")
        if not isinstance(captured["items"], list):
            raise ValueError("Invalid captured transcript")
        items = [_captured_native_item(item) for item in captured["items"]]
        if gap := saved_transcript_gap(captured):
            items.insert(0, _transcript_gap_notice(gap, items[0] if items else None))
        return {**captured, "items": items}
    except (OmnigentArtifactError, TemporalArtifactError, OSError, ValueError) as exc:
        raise WorkflowChatFacadeError(
            "The captured terminal transcript is unavailable.",
            failure_class="integration_error",
            status_code=503,
            code="omnigent_bridge_terminal_evidence_unavailable",
        ) from exc


def _child_sessions_unavailable() -> WorkflowChatFacadeError:
    return WorkflowChatFacadeError(
        "The agents of this session could not be determined.",
        failure_class="integration_error",
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        code=CODE_CHILD_SESSIONS_UNAVAILABLE,
    )


async def _saved_child_sessions_page(
    row: Any, *, chat_binding_id: str
) -> dict[str, Any]:
    """List the children that an ended session's capture recorded."""
    from moonmind.workflows.temporal.artifacts import TemporalArtifactError

    ref = str(getattr(row, "capture_manifest_ref", None) or "").strip()
    provider_session_id = _durable_provider_session_id(row)
    if not ref or not provider_session_id:
        raise _child_sessions_unavailable()
    try:
        manifest = await _read_captured_evidence(row, ref)
    except (OmnigentArtifactError, TemporalArtifactError, OSError, ValueError) as exc:
        raise _child_sessions_unavailable() from exc
    children = (
        saved_child_sessions(manifest, parent_session_id=provider_session_id)
        if manifest.get("omnigentSessionId") == provider_session_id
        else None
    )
    if children is None:
        raise _child_sessions_unavailable()
    rows, partial = children
    return chat_child_sessions(
        rows,
        partial=partial,
        parent_session_id=provider_session_id,
        chat_binding_id=chat_binding_id,
    )


async def _live_child_sessions_page(
    facade: Any, *, provider_session_id: str, chat_binding_id: str
) -> dict[str, Any]:
    """List a running session's children from the provider's own listing."""

    try:
        page = await facade.list_child_sessions(provider_session_id)
    except OmnigentBridgeError as exc:
        if exc.code == "omnigent_bridge_capability_unavailable":
            raise WorkflowChatFacadeError(
                "This Omnigent server cannot list the agents of a session.",
                failure_class="integration_error",
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                code=CODE_CHILD_SESSIONS_UNSUPPORTED,
            ) from exc
        raise _child_sessions_unavailable() from exc
    children = live_child_sessions(
        page, parent_session_id=provider_session_id, limit=CHILD_LISTING_LIMIT
    )
    if children is None:
        raise _child_sessions_unavailable()
    rows, partial = children
    return chat_child_sessions(
        rows,
        partial=partial,
        parent_session_id=provider_session_id,
        chat_binding_id=chat_binding_id,
    )


_JOURNAL_ERRORS: dict[str, tuple[int, str]] = {
    CODE_JOURNAL_UNSUPPORTED: (
        status.HTTP_501_NOT_IMPLEMENTED,
        "This Omnigent server keeps no task journal.",
    ),
    CODE_JOURNAL_EXPIRED: (
        status.HTTP_410_GONE,
        "The provider session and its task journal are gone.",
    ),
    CODE_JOURNAL_UNAVAILABLE: (
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "The task journal could not be read.",
    ),
    CODE_JOURNAL_STALE_CURSOR: (
        status.HTTP_400_BAD_REQUEST,
        "The journal cursor no longer names an entry.",
    ),
}


def _journal_error(code: str) -> WorkflowChatFacadeError:
    status_code, message = _JOURNAL_ERRORS[code]
    return WorkflowChatFacadeError(
        message,
        failure_class="user_error" if status_code < 500 else "integration_error",
        status_code=status_code,
        code=code,
    )


async def _journal_advertised(
    row: Any, *, capabilities: Mapping[str, bool], proxy: Any
) -> bool:
    """Whether the projected ``/v1/info`` offers the bound session's task journal.

    A native client reads the journal only when this is true. Older clients
    ignore it, and anything short of an answer from a server that keeps
    journals hides the feature.
    """

    if (
        proxy is None
        or not capabilities.get("viewTranscript", False)
        or not str(getattr(row, "omnigent_session_id", "") or "").strip()
        or decode_embedded_retained_session(dict(row.metadata_ or {}))["isEmbedded"]
    ):
        return False
    try:
        return await proxy.session_journal_supported()
    except OmnigentBridgeError:
        return False


async def _session_journal_page(
    facade: Any,
    *,
    query_params: Any,
    provider_session_id: str,
    chat_binding_id: str,
) -> dict[str, Any]:
    """Read one task journal page of the bound session, as Chat may show it."""

    try:
        query = journal_query(query_params.multi_items())
    except JournalQueryError as exc:
        raise WorkflowChatFacadeError(
            f"The journal read is not supported: {exc}.",
            failure_class="user_error",
            status_code=status.HTTP_400_BAD_REQUEST,
            code=CODE_MALFORMED_PAYLOAD,
        ) from exc
    if facade is None:
        raise _journal_error(CODE_JOURNAL_UNSUPPORTED)
    try:
        supported = await facade.session_journal_supported()
    except OmnigentBridgeError as exc:
        raise _journal_error(CODE_JOURNAL_UNAVAILABLE) from exc
    if not supported:
        raise _journal_error(CODE_JOURNAL_UNSUPPORTED)
    try:
        page = await facade.list_session_journal(provider_session_id, query)
    except OmnigentBridgeError as exc:
        if exc.code == "omnigent_bridge_stale_cursor":
            raise _journal_error(CODE_JOURNAL_STALE_CURSOR) from exc
        if exc.code == "omnigent_bridge_upstream_missing":
            raise _journal_error(CODE_JOURNAL_EXPIRED) from exc
        raise _journal_error(CODE_JOURNAL_UNAVAILABLE) from exc
    shown = chat_journal_page(
        page,
        provider_session_id=provider_session_id,
        chat_binding_id=chat_binding_id,
    )
    if shown is None:
        raise _journal_error(CODE_JOURNAL_UNAVAILABLE)
    return shown


_BREAKDOWN_READS = frozenset({"session_agent_costs", "session_context_breakdown"})
_BREAKDOWN_ERRORS: dict[str, tuple[int, str]] = {
    CODE_BREAKDOWN_UNSUPPORTED: (
        status.HTTP_404_NOT_FOUND,
        "Omnigent gives no such breakdown for this session: the server predates it"
        " or no longer has the session.",
    ),
    CODE_BREAKDOWN_EXPIRED: (
        status.HTTP_410_GONE,
        "The provider session and its breakdowns are gone.",
    ),
    CODE_BREAKDOWN_UNAVAILABLE: (
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "The breakdown could not be read.",
    ),
    # Nobody receives this answer; it names why the read stopped.
    CODE_BREAKDOWN_ABANDONED: (499, "The browser left before the read ended."),
}
_Read = TypeVar("_Read")


def _breakdown_error(code: str) -> WorkflowChatFacadeError:
    status_code, message = _BREAKDOWN_ERRORS[code]
    return WorkflowChatFacadeError(
        message,
        failure_class="user_error" if status_code < 500 else "integration_error",
        status_code=status_code,
        code=code,
    )


def _breakdown_read_failed(exc: OmnigentBridgeError) -> WorkflowChatFacadeError:
    # A server without the route answers 404, as it does for a missing session.
    if exc.code == "omnigent_bridge_capability_unavailable":
        return _breakdown_error(CODE_BREAKDOWN_UNSUPPORTED)
    return _breakdown_error(CODE_BREAKDOWN_UNAVAILABLE)


def _stale_agent_cursor() -> JSONResponse:
    # Omnigent's refusal, whose code the native client restarts its walk on.
    return JSONResponse(
        {
            "error": {
                "code": "stale_cursor",
                "message": "The cursor no longer names an agent of this session.",
            }
        },
        status_code=status.HTTP_400_BAD_REQUEST,
    )


async def _until_the_browser_leaves(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def _read_while_the_browser_waits(
    request: Request, read: Awaitable[_Read]
) -> _Read:
    """Run one optional read, and stop it if the browser leaves first.

    Starlette keeps running a handler after its client disconnects, so without
    this a view the person switched away from would keep Omnigent reading until
    the read's own time limit.
    """

    reading = asyncio.ensure_future(read)
    leaving = asyncio.ensure_future(_until_the_browser_leaves(request))
    try:
        await asyncio.wait({reading, leaving}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (reading, leaving):
            task.cancel()
        await asyncio.gather(reading, leaving, return_exceptions=True)
    if reading.cancelled():
        raise _breakdown_error(CODE_BREAKDOWN_ABANDONED)
    return reading.result()


async def _agent_costs_page(
    facade: Any,
    *,
    provider_session_id: str,
    chat_binding_id: str,
    show_subagents: bool,
    limit: int,
    after: str | None,
) -> dict[str, Any] | Response:
    """Read the bound session's whole cost tree and show one page of it.

    The browser's cursor is an id only Chat knows, so each page reads the tree
    from the start: one Omnigent read below 1,000 agents, at most three.
    """

    try:
        tree = await read_agent_cost_tree(
            lambda page_limit, page_after: facade.list_session_agent_costs(
                provider_session_id, limit=page_limit, after=page_after
            )
        )
    except OmnigentBridgeError as exc:
        # The tree changed between Omnigent's pages. A view that is paging
        # starts over; a first page has nothing to restart.
        if exc.code == "omnigent_bridge_stale_cursor" and after is not None:
            return _stale_agent_cursor()
        raise _breakdown_read_failed(exc) from exc
    if tree is None:
        raise _breakdown_error(CODE_BREAKDOWN_UNAVAILABLE)
    page = chat_agent_costs(
        tree,
        provider_session_id=provider_session_id,
        chat_binding_id=chat_binding_id,
        show_subagents=show_subagents,
        limit=limit,
        after=after,
    )
    return _stale_agent_cursor() if page is None else page


async def _context_breakdown(
    facade: Any,
    *,
    provider_session_id: str,
    chat_binding_id: str,
    show_attachments: bool,
) -> dict[str, Any]:
    try:
        body = await facade.get_session_context_breakdown(provider_session_id)
    except OmnigentBridgeError as exc:
        raise _breakdown_read_failed(exc) from exc
    shown = chat_context_breakdown(
        body,
        provider_session_id=provider_session_id,
        chat_binding_id=chat_binding_id,
        show_attachments=show_attachments,
    )
    if shown is None:
        raise _breakdown_error(CODE_BREAKDOWN_UNAVAILABLE)
    return shown


async def _session_breakdown(
    operation_name: str,
    facade: Any,
    *,
    request: Request,
    provider_session_id: str,
    chat_binding_id: str,
    capabilities: Mapping[str, bool],
) -> dict[str, Any] | Response:
    """Serve the bound session's agent costs or context breakdown.

    Only a native view's request reads them, never MoonMind itself, and the
    read stops when the browser leaves.
    """

    if facade is None:
        raise _breakdown_error(CODE_BREAKDOWN_UNSUPPORTED)
    if operation_name == "session_context_breakdown":
        read: Awaitable[dict[str, Any] | Response] = _context_breakdown(
            facade,
            provider_session_id=provider_session_id,
            chat_binding_id=chat_binding_id,
            show_attachments=capabilities.get(CAP_READ_RESOURCES, False),
        )
    else:
        try:
            limit, after = agent_cost_query(
                request.query_params.multi_items(), chat_binding_id=chat_binding_id
            )
        except BreakdownQueryError as exc:
            raise WorkflowChatFacadeError(
                f"The agent cost read is not supported: {exc}.",
                failure_class="user_error",
                status_code=status.HTTP_400_BAD_REQUEST,
                code=CODE_MALFORMED_PAYLOAD,
            ) from exc
        read = _agent_costs_page(
            facade,
            provider_session_id=provider_session_id,
            chat_binding_id=chat_binding_id,
            show_subagents=capabilities.get(CAP_VIEW_SUBAGENTS, False),
            limit=limit,
            after=after,
        )
    return await _read_while_the_browser_waits(request, read)


async def _durable_terminal_items_page(
    row: Any,
    *,
    chat_binding_id: str,
    query_params: Any,
) -> dict[str, Any] | Response | None:
    """Page captured terminal transcript items after provider cleanup."""

    limit, after, before, order = _terminal_items_query(query_params)
    provider_session_id = _durable_provider_session_id(row)
    if not provider_session_id:
        raise WorkflowChatFacadeError(
            "The captured terminal transcript cannot be safely virtualized.",
            failure_class="integration_error",
            status_code=503,
            code="omnigent_bridge_terminal_evidence_unavailable",
        )
    captured = await _captured_terminal_snapshot(row)
    if captured is None:
        if decode_embedded_retained_session(dict(row.metadata_ or {}))["isEmbedded"]:
            raise WorkflowChatFacadeError(
                "The capture contains diagnostics but no retained transcript.",
                failure_class="integration_error",
                status_code=503,
                code="omnigent_bridge_terminal_evidence_unavailable",
            )
        return None
    raw_items = captured.get("items") if isinstance(captured, dict) else None
    items = [item for item in (raw_items or []) if isinstance(item, dict)]
    ordered = list(items if order == "asc" else reversed(items))
    cursor = after or before
    if cursor:
        cursor_index = next(
            (
                index
                for index, item in enumerate(ordered)
                if str(item.get("id") or "") == cursor
            ),
            None,
        )
        if cursor_index is None:
            # An empty page would read as the end of the conversation. This is
            # the live route's refusal, whose code the native UI looks for.
            return JSONResponse(
                {
                    "error": {
                        "code": "stale_cursor",
                        "message": "The pagination cursor is not in this transcript.",
                    }
                },
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if after:
            ordered = ordered[cursor_index + 1 :]
        else:
            ordered = ordered[:cursor_index]
    has_more = len(ordered) > limit
    page = ordered[:limit]
    virtualized = _virtualize_facade_payload(
        page,
        provider_session_id=provider_session_id,
        chat_binding_id=chat_binding_id,
    )
    return {
        "object": "list",
        "data": virtualized,
        "first_id": (str(page[0].get("id") or "") or None) if page else None,
        "last_id": (str(page[-1].get("id") or "") or None) if page else None,
        "has_more": has_more,
    }


def _facade_idempotency_key(request: Request) -> str | None:
    """Return the caller-supplied ``Idempotency-Key`` for a facade mutation."""

    raw = str(request.headers.get("Idempotency-Key") or "").strip()
    return raw[:255] or None


def _enforce_native_outbound_scan(
    *,
    surface: NativeScanSurface,
    body: Any,
    idempotency_key: str | None,
    chat_binding_id: str,
    user: Any,
    operation: str,
) -> NativeScanEvidence:
    """Preserve the high-security outbound-scan guarantee at the native boundary.

    Runs the versioned native-scan contract (MoonLadderStudios/MoonMind#3637)
    before any provider forward and returns bounded, digest-bound evidence. A
    secret-like finding is rejected with a distinct content-blocked error that
    surfaces only the redacted finding category/location; an enforcement failure
    (unknown/uninspectable shape, undecodable field, binary part, or a scanner
    error) fails closed with a *separate* enforcement-unavailable error so the
    two conditions are never conflated. High-security mode disabled returns an
    allow result and the original payload is forwarded unchanged. The raised
    error and the audit record never echo the detected value or the message
    body.
    """

    try:
        evidence = scan_native_outbound(
            surface=surface,
            body=body or {},
            idempotency_key=idempotency_key,
        )
    except NativeScanBlockedError as exc:
        _audit_facade(
            outcome="content_blocked",
            operation=operation,
            chat_binding_id=chat_binding_id,
            user=user,
            reason="content_blocked",
            scan_evidence=exc.evidence,
        )
        raise WorkflowChatFacadeError(
            "The message contains content blocked by the security policy.",
            failure_class="user_error",
            status_code=status.HTTP_403_FORBIDDEN,
            code=CODE_CONTENT_BLOCKED,
            public_details={
                "findings": [
                    {"category": finding.category, "location": finding.location}
                    for finding in exc.evidence.findings
                ],
            },
        ) from exc
    except NativeScanEnforcementError as exc:
        _audit_facade(
            outcome="enforcement_unavailable",
            operation=operation,
            chat_binding_id=chat_binding_id,
            user=user,
            reason=exc.evidence.reason,
            scan_evidence=exc.evidence,
        )
        raise WorkflowChatFacadeError(
            "The security scan required for this request is unavailable.",
            failure_class="system_error",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code=CODE_ENFORCEMENT_UNAVAILABLE,
        ) from exc
    return evidence


async def _revalidate_binding_before_mutation(
    *,
    store: OmnigentBridgeSessionStore,
    chat_binding_id: str,
    expected_provider_session_id: str,
    expected_authority_digest: str,
    user: OperatorAdmission,
    expected_session_epoch: Any = None,
    expected_active_turn: Any = None,
    expected_elicitation: Any = None,
    expected_terminal_state: Any = None,
    expected_agent_profile_digest: Any = None,
    expected_provider_generation: Any = None,
    expected_launch_snapshot_ref: Any = None,
    expected_policy_digest: Any = None,
    allow_terminal_mutation: bool = False,
) -> tuple[Any, str, dict[str, bool]]:
    """Re-read and compare-and-set the binding state at the mutation handoff.

    The read-only decision and capabilities were computed from the row loaded at
    the start of the request, but the provider mutation is issued later — after
    the body is buffered and scanned. Re-resolve the durable binding immediately
    before the side effect so a session that terminalized, was replaced, or had
    its policy revoked mid-request cannot be mutated with stale authority. The
    fresh provider session id and fresh capabilities are returned for the caller
    to forward with and re-check.
    """

    fresh = await _resolve_chat_binding_row(
        chat_binding_id=chat_binding_id, store=store
    )
    if fresh is None:
        raise _binding_unknown_error()
    fresh_status = str(getattr(fresh, "status", "") or "")
    if (
        expected_terminal_state is not None
        and str(expected_terminal_state) != fresh_status
    ):
        raise WorkflowChatFacadeError(
            "The Workflow Chat session state does not match the request precondition.",
            failure_class="user_error",
            status_code=status.HTTP_409_CONFLICT,
            code=CODE_SESSION_NOT_READY,
        )
    if is_read_only(fresh_status) and not allow_terminal_mutation:
        raise WorkflowChatFacadeError(
            "This Workflow Chat session is terminal and read-only.",
            failure_class="user_error",
            status_code=status.HTTP_409_CONFLICT,
            code=CODE_SESSION_READ_ONLY,
        )
    fresh_provider = str(getattr(fresh, "omnigent_session_id", "") or "").strip()
    if fresh_provider != expected_provider_session_id:
        raise WorkflowChatFacadeError(
            "The Workflow Chat session changed before the request completed.",
            failure_class="user_error",
            status_code=status.HTTP_409_CONFLICT,
            code=CODE_SESSION_NOT_READY,
        )
    caller_grants = await _caller_capabilities(fresh, user)
    current_capabilities = resolve_bridge_row_capabilities(
        fresh, caller_capabilities=caller_grants
    )
    if current_capabilities.authority_digest != expected_authority_digest:
        raise WorkflowChatFacadeError(
            "The Workflow Chat authority changed before the request completed.",
            failure_class="user_error",
            status_code=status.HTTP_409_CONFLICT,
            code=CODE_SESSION_NOT_READY,
        )
    fresh_capabilities = resolve_bridge_row_capabilities(
        fresh,
        caller_capabilities=caller_grants,
        expected_session_epoch=expected_session_epoch,
        expected_active_turn=expected_active_turn,
        expected_elicitation=expected_elicitation,
        expected_agent_profile_digest=expected_agent_profile_digest,
        expected_provider_generation=expected_provider_generation,
        expected_launch_snapshot_ref=expected_launch_snapshot_ref,
        expected_policy_digest=expected_policy_digest,
    )
    has_request_precondition = any(
        value is not None
        for value in (
            expected_session_epoch,
            expected_active_turn,
            expected_elicitation,
            expected_agent_profile_digest,
            expected_provider_generation,
            expected_launch_snapshot_ref,
            expected_policy_digest,
        )
    )
    if has_request_precondition:
        stale_reasons = {
            "session_epoch_stale",
            "active_turn_stale",
            "elicitation_stale",
            "agent_profile_stale",
            "provider_generation_stale",
            "launch_snapshot_stale",
            "policy_snapshot_stale",
        }
        if any(
            item.reason in stale_reasons
            for item in fresh_capabilities.decisions.values()
        ):
            raise WorkflowChatFacadeError(
                "The Workflow Chat request precondition is stale.",
                failure_class="user_error",
                status_code=status.HTTP_409_CONFLICT,
                code=CODE_SESSION_NOT_READY,
            )
    return fresh, fresh_provider, fresh_capabilities.capabilities


def _mutation_preconditions(body: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return only caller-supplied canonical compare-and-set fields."""

    payload = body or {}
    return {
        "expected_session_epoch": payload.get("expectedSessionEpoch"),
        "expected_active_turn": payload.get("expectedActiveTurn"),
        "expected_elicitation": payload.get("expectedElicitation"),
        "expected_terminal_state": payload.get("expectedTerminalState"),
        "expected_agent_profile_digest": payload.get("expectedAgentProfileDigest"),
        "expected_provider_generation": payload.get(
            "expectedProviderProfileGeneration"
        ),
        "expected_launch_snapshot_ref": payload.get("expectedLaunchSnapshotRef"),
        "expected_policy_digest": payload.get("expectedPolicyDigest"),
    }


#: Explicit control-type -> closed canonical turn source (#3707). Instruction
#: bearing controls are Workflow Chat turns and elicitation resolution is an
#: approval response; every other native control is session-directed steering.
#: The mapping is exhaustive by construction (no substring matching): unmapped
#: control types are steering because they direct the session rather than submit
#: new instruction text.
_INSTRUCTION_CONTROL_TYPES: frozenset[str] = frozenset(
    {"message", "user.message", "workflow_chat_message"}
)
_APPROVAL_CONTROL_TYPES: frozenset[str] = frozenset({"resolve_elicitation"})


def _native_turn_source(event_type: str) -> "TurnSource":
    normalized = str(event_type or "").strip().lower()
    if normalized in _INSTRUCTION_CONTROL_TYPES:
        return TurnSource.WORKFLOW_CHAT
    if normalized in _APPROVAL_CONTROL_TYPES:
        return TurnSource.APPROVAL_RESPONSE
    return TurnSource.STEERING


async def _claim_facade_message(
    *,
    store: OmnigentBridgeSessionStore,
    row: Any,
    event_type: str,
    actor: str,
    operator_admission: OperatorAdmission | None = None,
    idempotency_key: str,
    payload_digest: str,
    turn_source: "TurnSource | None" = None,
    scan_evidence: NativeScanEvidence | None = None,
    request_time: str | None = None,
    request_preconditions: Mapping[str, Any] | None = None,
) -> bool:
    """Atomically claim a native message submission for exactly-once forwarding.

    Persists a durable, secret-safe control record keyed by the caller's
    idempotency key. Returns ``True`` for the one claimant that may forward the
    provider POST and ``False`` on a genuine replay (browser retry or
    double-submit) of the *same* payload, so the facade never issues a duplicate
    provider turn or duplicate billing. The scanned payload digest is recorded so
    the claim durably names the exact payload that passed the outbound scan.

    A repeated idempotency key bound to a *different* scanned payload digest is
    not a benign replay: reporting it as a successful deduplication would
    silently drop the changed message. Such a conflict fails closed with a
    distinct, redacted error rather than returning ``False``.
    """

    event_identity = f"workflow-chat-message:{idempotency_key}"
    canonical_claim = getattr(store, "claim_canonical_turn_command", None)
    if callable(canonical_claim):
        try:
            claim = await canonical_claim(
                row=row,
                command_type=event_type,
                turn_source=turn_source or _native_turn_source(event_type),
                idempotency_key=idempotency_key,
                payload_digest=payload_digest,
                # Converted-instance admission is independent of retained human
                # provenance. Keep every canonical scope/fence check, skipping
                # only the old person match for an actual admitted operator.
                actor_principal=(
                    None if isinstance(operator_admission, OperatorAdmission)
                    else str(actor) or None
                ),
            )
        except Exception as exc:
            from moonmind.omnigent.control_plane.records import (
                CommandIdempotencyConflictError,
            )
            from moonmind.omnigent.control_plane.turn_admission import (
                CanonicalTurnAdmissionRejected,
            )
            from moonmind.omnigent.control_plane.turn_commands import (
                CanonicalTurnAuthorityUnavailable,
            )

            if isinstance(exc, CommandIdempotencyConflictError):
                raise WorkflowChatFacadeError(
                    "This Idempotency-Key was already used for a different message.",
                    failure_class="user_error",
                    status_code=status.HTTP_409_CONFLICT,
                    code=CODE_IDEMPOTENCY_CONFLICT,
                ) from exc
            if isinstance(exc, CanonicalTurnAdmissionRejected):
                # A refused admission -- notably a session whose cleanup has
                # completed -- is the same actionable session-not-ready conflict
                # the provider-session endpoint already returns, not a server
                # error for Workflow Chat, steering, and facade approvals.
                raise WorkflowChatFacadeError(
                    "This session cannot accept the request without a new "
                    f"session ({exc.decision.value}).",
                    failure_class="system_error",
                    status_code=status.HTTP_409_CONFLICT,
                    code=CODE_SESSION_NOT_READY,
                ) from exc
            if isinstance(exc, CanonicalTurnAuthorityUnavailable):
                raise WorkflowChatFacadeError(
                    str(exc),
                    failure_class="system_error",
                    status_code=status.HTTP_409_CONFLICT,
                    code=CODE_SESSION_NOT_READY,
                ) from exc
            raise
        from moonmind.omnigent.control_plane.records import ControlPlaneOutcome

        if claim.outcome is ControlPlaneOutcome.ALREADY_APPLIED:
            # Canonical settlement is authoritative even if the facade's
            # compatibility ledger was lost or has not yet converged. Never
            # redeliver a provider turn (or duplicate billing) from a second
            # transport-local claim.
            return False
        if claim.outcome is not ControlPlaneOutcome.APPLIED:
            raise WorkflowChatFacadeError(
                "The canonical turn command is owned by another delivery.",
                failure_class="system_error",
                status_code=status.HTTP_409_CONFLICT,
                code=CODE_SESSION_NOT_READY,
            )
    now = request_time or datetime.now(tz=UTC).isoformat()
    launch = dict(getattr(row, "effective_launch_snapshot_json", None) or {})
    policy = dict(launch.get("policyAuthority") or {})
    authority = dict(
        dict(getattr(row, "metadata_", None) or {}).get("capabilityAuthority") or {}
    )
    state = dict(authority.get("state") or {})
    pending_receipt: dict[str, Any] = {
        "receiptSchemaVersion": "moonmind.omnigent.mutation-receipt.v1",
        "actor": actor,
        "controlType": event_type,
        "controlOutcome": "pending",
        "moonmindRequestId": idempotency_key,
        "workflowId": str(getattr(row, "moonmind_workflow_id", "") or ""),
        "runId": str(getattr(row, "moonmind_run_id", "") or ""),
        "stepExecutionId": str(getattr(row, "step_execution_id", "") or ""),
        "agentRunId": str(getattr(row, "moonmind_agent_run_id", "") or ""),
        "bridgeSessionId": str(getattr(row, "bridge_session_id", "") or ""),
        "providerSessionId": str(getattr(row, "omnigent_session_id", "") or ""),
        "providerProfileId": str(getattr(row, "provider_profile_id", "") or ""),
        "providerProfileGeneration": getattr(row, "credential_generation", None),
        "agentProfileRef": str(launch.get("executionProfileRef") or ""),
        "agentProfileDigest": str(launch.get("executionProfileDigest") or ""),
        "launchPolicyRef": str(launch.get("launchPolicyRef") or ""),
        "effectiveLaunchSnapshotRef": str(launch.get("snapshotRef") or ""),
        "policySnapshotRef": str(policy.get("snapshotRef") or ""),
        "policyDigest": str(policy.get("policyDigest") or ""),
        "expectedSessionEpoch": state.get("sessionEpoch"),
        "expectedActiveTurn": state.get("activeTurnId"),
        "expectedElicitation": state.get("elicitationId"),
        "expectedTerminalState": str(getattr(row, "status", "") or ""),
        "requestTime": now,
        "dispatchTime": None,
        "completionTime": None,
        "durableAuditRef": (
            f"omnigent-bridge-event://{getattr(row, 'bridge_session_id', '')}/"
            f"workflow-chat-control/{idempotency_key}"
        ),
        "controlIdempotencyKey": idempotency_key,
        "scannedPayloadDigest": payload_digest,
        "sourceMode": "workflow_chat_facade",
    }
    for receipt_key, argument_key in (
        ("expectedSessionEpoch", "expected_session_epoch"),
        ("expectedActiveTurn", "expected_active_turn"),
        ("expectedElicitation", "expected_elicitation"),
        ("expectedTerminalState", "expected_terminal_state"),
        ("expectedAgentProfileDigest", "expected_agent_profile_digest"),
        ("expectedProviderProfileGeneration", "expected_provider_generation"),
        ("expectedLaunchSnapshotRef", "expected_launch_snapshot_ref"),
        ("expectedPolicyDigest", "expected_policy_digest"),
    ):
        supplied = dict(request_preconditions or {}).get(argument_key)
        if supplied is not None:
            pending_receipt[receipt_key] = supplied
    if scan_evidence is not None:
        pending_receipt.update(scan_evidence.audit_metadata())
    claimed = await store.claim_lifecycle_event(
        row.idempotency_key,
        event_type="workflow_chat_message",
        event_identity=event_identity,
        summary=f"native chat {event_type}",
        metadata=pending_receipt,
    )
    if claimed:
        if (getattr(row, "metadata_", None) or {}).get("executionPlanRef"):
            # Claim acquisition awaits durable owners after the scan-time read.
            # Observe cleanup/revocation again at the final transport handoff;
            # keep a refused claim occupied so retries cannot redeliver it.
            fresh = await store.get_session_by_chat_binding_id(row.chat_binding_id)
            # Caller permission was checked before claim; compare only whether
            # any runtime/policy authority changed while it was being acquired.
            grants = dict.fromkeys(CAPABILITY_NAMES, True)
            admitted_digest = resolve_bridge_row_capabilities(
                row, caller_capabilities=grants
            ).authority_digest
            if (
                fresh is None
                or fresh.omnigent_session_id != row.omnigent_session_id
                or (fresh.metadata_ or {}).get("runtimeAuthority")
                != (row.metadata_ or {}).get("runtimeAuthority")
                or (fresh.metadata_ or {}).get("callerAuthorities")
                != (row.metadata_ or {}).get("callerAuthorities")
                or ((fresh.metadata_ or {}).get("capabilityAuthority") or {}).get(
                    "state"
                )
                != ((row.metadata_ or {}).get("capabilityAuthority") or {}).get("state")
                or resolve_bridge_row_capabilities(
                    fresh, caller_capabilities=grants
                ).authority_digest
                != admitted_digest
            ):
                raise WorkflowChatFacadeError(
                    "The session authority changed before delivery.",
                    failure_class="user_error",
                    status_code=status.HTTP_409_CONFLICT,
                    code=CODE_SESSION_NOT_READY,
                )
        return True

    # An existing claim for this key: reconcile against the digest it was first
    # bound to. A matching digest is a true replay; a different digest means the
    # same key was reused for changed content and must fail closed.
    existing = await store.get_lifecycle_event_metadata(
        row.idempotency_key, event_identity=event_identity
    )
    prior_digest = str((existing or {}).get("scannedPayloadDigest") or "")
    if prior_digest and prior_digest != payload_digest:
        raise WorkflowChatFacadeError(
            "This Idempotency-Key was already used for a different message.",
            failure_class="user_error",
            status_code=status.HTTP_409_CONFLICT,
            code=CODE_IDEMPOTENCY_CONFLICT,
        )
    # A process may have persisted the bridge receipt and then failed before
    # settling the canonical command. Reconcile that narrow handoff on replay;
    # never re-forward the provider mutation.
    canonical_settle = getattr(store, "settle_canonical_turn_command", None)
    if callable(canonical_settle):
        from moonmind.omnigent.control_plane.records import ControlPlaneOutcome

        for prior_outcome, canonical_outcome in (
            ("posted", ControlPlaneOutcome.APPLIED),
            ("delivery_unknown", ControlPlaneOutcome.DELIVERY_UNKNOWN),
        ):
            receipt = await store.get_lifecycle_event_metadata(
                row.idempotency_key,
                event_identity=(
                    f"workflow-chat-control:{event_type}:{prior_outcome}:"
                    f"{idempotency_key}"
                ),
            )
            if receipt is not None:
                await canonical_settle(
                    workflow_id=str(row.moonmind_workflow_id),
                    idempotency_key=idempotency_key,
                    outcome=canonical_outcome,
                    result_ref=str(receipt.get("durableAuditRef") or "") or None,
                )
                break
    return False


async def _record_facade_mutation_audit(
    *,
    store: OmnigentBridgeSessionStore,
    row: Any,
    control_type: str,
    outcome: str,
    actor: str,
    idempotency_key: str | None = None,
    scan_evidence: NativeScanEvidence | None = None,
    upstream_result: Any = None,
    request_time: str | None = None,
    dispatch_time: str | None = None,
    request_preconditions: Mapping[str, Any] | None = None,
) -> str:
    """Persist durable, secret-safe evidence of a facade mutation (OB-§19).

    A rotating process log is not durable evidence, so mutation outcomes are
    recorded in the binding's durable control/event ledger with the actor,
    control type, normalized outcome, and (when present) idempotency key. When
    the mutation ran the native outbound scan, the bounded, non-disclosing scan
    evidence (contract version, surface, effective mode, scanner policy ref,
    payload digest, and allow/block outcome) is persisted too so the durable
    record proves the exact payload was scanned even after process logs rotate —
    for message *and* elicitation/approval mutations alike.
    """

    now = datetime.now(tz=UTC).isoformat()
    launch = dict(getattr(row, "effective_launch_snapshot_json", None) or {})
    policy = dict(launch.get("policyAuthority") or {})
    request_id = idempotency_key or f"mm-{uuid4().hex}"
    metadata: dict[str, Any] = {
        "receiptSchemaVersion": "moonmind.omnigent.mutation-receipt.v1",
        "actor": actor,
        "controlType": control_type,
        "controlOutcome": outcome,
        "reasonCode": (
            None if outcome in {"posted", "completed", "accepted"} else outcome
        ),
        "moonmindRequestId": request_id,
        "workflowId": str(getattr(row, "moonmind_workflow_id", "") or ""),
        "runId": str(getattr(row, "moonmind_run_id", "") or ""),
        "stepExecutionId": str(getattr(row, "step_execution_id", "") or ""),
        "agentRunId": str(getattr(row, "moonmind_agent_run_id", "") or ""),
        "bridgeSessionId": str(getattr(row, "bridge_session_id", "") or ""),
        "providerSessionId": str(getattr(row, "omnigent_session_id", "") or ""),
        "providerProfileId": str(getattr(row, "provider_profile_id", "") or ""),
        "providerProfileGeneration": getattr(row, "credential_generation", None),
        "agentProfileRef": str(launch.get("executionProfileRef") or ""),
        "agentProfileDigest": str(launch.get("executionProfileDigest") or ""),
        "launchPolicyRef": str(launch.get("launchPolicyRef") or ""),
        "effectiveLaunchSnapshotRef": str(launch.get("snapshotRef") or ""),
        "policySnapshotRef": str(policy.get("snapshotRef") or ""),
        "policyDigest": str(policy.get("policyDigest") or ""),
        "expectedSessionEpoch": dict(
            dict(getattr(row, "metadata_", None) or {}).get("capabilityAuthority") or {}
        )
        .get("state", {})
        .get("sessionEpoch"),
        "expectedActiveTurn": dict(
            dict(getattr(row, "metadata_", None) or {}).get("capabilityAuthority") or {}
        )
        .get("state", {})
        .get("activeTurnId"),
        "expectedElicitation": dict(
            dict(getattr(row, "metadata_", None) or {}).get("capabilityAuthority") or {}
        )
        .get("state", {})
        .get("elicitationId"),
        "expectedTerminalState": str(getattr(row, "status", "") or ""),
        "requestTime": request_time or now,
        "dispatchTime": dispatch_time,
        "completionTime": None if outcome == "pending" else now,
        "durableAuditRef": (
            f"omnigent-bridge-event://{getattr(row, 'bridge_session_id', '')}/"
            f"workflow-chat-control/{request_id}"
        ),
        "sourceMode": "workflow_chat_facade",
    }
    supplied = dict(request_preconditions or {})
    for receipt_key, argument_key in (
        ("expectedSessionEpoch", "expected_session_epoch"),
        ("expectedActiveTurn", "expected_active_turn"),
        ("expectedElicitation", "expected_elicitation"),
        ("expectedTerminalState", "expected_terminal_state"),
        ("expectedAgentProfileDigest", "expected_agent_profile_digest"),
        ("expectedProviderProfileGeneration", "expected_provider_generation"),
        ("expectedLaunchSnapshotRef", "expected_launch_snapshot_ref"),
        ("expectedPolicyDigest", "expected_policy_digest"),
    ):
        if supplied.get(argument_key) is not None:
            metadata[receipt_key] = supplied[argument_key]
    if upstream_result is not None:
        normalized = _virtualize_facade_payload(
            upstream_result,
            provider_session_id=str(getattr(row, "omnigent_session_id", "") or ""),
            chat_binding_id=str(getattr(row, "chat_binding_id", "") or ""),
        )
        metadata["normalizedResult"] = normalized
        if isinstance(upstream_result, dict):
            metadata["upstreamCorrelation"] = (
                str(
                    upstream_result.get("request_id")
                    or upstream_result.get("requestId")
                    or upstream_result.get("id")
                    or ""
                )
                or None
            )
    if idempotency_key:
        metadata["controlIdempotencyKey"] = idempotency_key
    if scan_evidence is not None:
        metadata.update(scan_evidence.audit_metadata())
    identity_suffix = idempotency_key or actor
    # A mutation is not complete without its durable receipt.  Propagate a
    # terminal-row/idempotency conflict to the caller so the durable owner can
    # retry or reconcile it; silently dropping the audit would turn a provider
    # side effect into success without objective MoonMind evidence.
    await store.record_lifecycle_event(
        row.idempotency_key,
        event_type="workflow_chat_control",
        event_identity=(
            f"workflow-chat-control:{control_type}:{outcome}:{identity_suffix}"
        ),
        summary=f"workflow chat {control_type} {outcome}",
        metadata=metadata,
    )
    canonical_settle = getattr(store, "settle_canonical_turn_command", None)
    if callable(canonical_settle) and outcome in {
        "posted",
        "completed",
        "accepted",
        "delivery_unknown",
    }:
        from moonmind.omnigent.control_plane.records import ControlPlaneOutcome

        provider_receipt_id = str(metadata.get("upstreamCorrelation") or "") or None
        await canonical_settle(
            workflow_id=str(row.moonmind_workflow_id),
            idempotency_key=request_id,
            outcome=(
                ControlPlaneOutcome.DELIVERY_UNKNOWN
                if outcome == "delivery_unknown"
                else ControlPlaneOutcome.APPLIED
            ),
            provider_receipt_id=provider_receipt_id,
            result_ref=str(metadata["durableAuditRef"]),
        )
    return request_time or now


async def _reconcile_facade_mutation(
    *,
    store: OmnigentBridgeSessionStore,
    row: Any,
    facade: Any,
    control_type: str,
    idempotency_key: str,
    provider_session_id: str,
    chat_binding_id: str,
    actor: str,
    scan_evidence: NativeScanEvidence,
    request_preconditions: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Reconcile an occupied mutation claim without repeating its side effect.

    A completed receipt is authoritative.  For stop controls, a fresh upstream
    terminal snapshot is also objective terminal evidence and can safely close
    a request whose transport outcome was ambiguous.  Other controls remain
    occupied until their provider supplies equivalent correlation evidence;
    they are never retried speculatively.
    """

    posted_identity = f"workflow-chat-control:{control_type}:posted:{idempotency_key}"
    prior = await store.get_lifecycle_event_metadata(
        row.idempotency_key, event_identity=posted_identity
    )
    if isinstance(prior, dict) and "normalizedResult" in prior:
        result = prior["normalizedResult"]
        return result if isinstance(result, dict) else {"result": result}

    if control_type not in {"stop", "session.stop", "stop_session"}:
        return None
    try:
        snapshot = await facade.get_session(provider_session_id)
    except OmnigentBridgeError:
        return None
    terminal_statuses = {
        "completed",
        "failed",
        "canceled",
        "cancelled",
        "stopped",
        "terminated",
    }
    if (
        not isinstance(snapshot, dict)
        or str(snapshot.get("status") or "").lower() not in terminal_statuses
    ):
        return None

    reconciled = _virtualize_facade_payload(
        {**snapshot, "reconciled": True},
        provider_session_id=provider_session_id,
        chat_binding_id=chat_binding_id,
    )
    await _record_facade_mutation_audit(
        store=store,
        row=row,
        control_type=control_type,
        outcome="posted",
        actor=actor,
        idempotency_key=idempotency_key,
        scan_evidence=scan_evidence,
        upstream_result=reconciled,
        request_preconditions=request_preconditions,
    )
    return reconciled


def _event_is_chat_visible(row: Any) -> bool:
    """Return whether a journal row is meant for the browser transcript.

    Bridge lifecycle/control rows explicitly set
    ``metadata.moonmind.workflowChatVisible = False`` (they can carry internal
    control idempotency keys, cleanup details, and host-lease references). Those
    rows are excluded from the native SSE stream; anything without an explicit
    ``False`` remains visible.
    """

    metadata = getattr(row, "metadata_", None)
    if not isinstance(metadata, dict):
        return True
    moonmind = metadata.get("moonmind")
    if isinstance(moonmind, dict) and moonmind.get("workflowChatVisible") is False:
        return False
    return True


def _is_chat_conversation(
    conversation_id: Any, *, provider_session_id: str, chat_binding_id: str
) -> bool:
    """Return whether a recorded frame's conversation is the bound session.

    A frame that names no conversation belongs to it. Sub-agents and other
    sessions are shown through their own routes, so their frames neither reach
    the bound chat nor open or end its turn.
    """

    return conversation_id is None or chat_binding_id == _virtualize_identity(
        conversation_id,
        provider_session_id=provider_session_id,
        chat_binding_id=chat_binding_id,
    )


def _is_chat_row(row: Any, *, provider_session_id: str, chat_binding_id: str) -> bool:
    """Return whether a journal row belongs to the bound chat's stream."""

    recorded = (getattr(row, "metadata_", None) or {}).get("nativeFrame")
    conversation = (
        recorded.get("conversation_id") if isinstance(recorded, dict) else None
    )
    return _event_is_chat_visible(row) and _is_chat_conversation(
        conversation,
        provider_session_id=provider_session_id,
        chat_binding_id=chat_binding_id,
    )


# A cursorless chat stream replays at most this many rows: the open turn.
_CHAT_STREAM_CATCH_UP_ROWS = 2_000
# Turn outcomes; ``waiting`` leaves only background work.
_TURN_END_SESSION_STATUSES = frozenset({"idle", "waiting", "failed"})
# Streamed content that a committed item later replaces.
_CHAT_CONTENT_DELTA_TYPES = frozenset(
    {
        "response.function_call_output.delta",
        "response.output_text.delta",
        "response.reasoning.started",
        "response.reasoning_summary_text.delta",
        "response.reasoning_text.delta",
    }
)


def _chat_turn_edge(event_type: str, normalized_status: str | None) -> str | None:
    """Return ``"start"`` or ``"end"`` when a journal row opens or ends a turn."""

    status = str(normalized_status or "")
    if event_type in TURN_TERMINAL_EVENT_TYPES or (
        event_type == "session.status" and status in _TURN_END_SESSION_STATUSES
    ):
        return "end"
    if event_type in {"response.created", "turn.started"} or (
        event_type == "session.status" and status == "running"
    ):
        return "start"
    return None


class _ChatStreamStart(NamedTuple):
    after: int
    # Content at or before this row belongs to items the snapshot holds.
    committed_through: int
    turn_start_missing: bool


async def _chat_stream_start(
    store: OmnigentBridgeSessionStore,
    bridge_session_id: str,
    *,
    provider_session_id: str,
    chat_binding_id: str,
) -> _ChatStreamStart:
    """Choose where a stream without a cursor starts: the open turn only.

    Like Omnigent's own stream, the native client reads committed items from
    the session, so history is not replayed. Rows after the newest turn end
    rebuild the turn in progress, except content already committed as items.
    A turn that began before the window starts at the newest row instead.
    Only rows the stream would send can end the turn or commit its content.
    """

    kinds = await store.list_recent_event_kinds(
        bridge_session_id, limit=_CHAT_STREAM_CATCH_UP_ROWS
    )
    if not kinds:
        return _ChatStreamStart(0, 0, False)
    chat_kinds = [
        kind
        for kind in kinds
        if kind.chat_visible
        and _is_chat_conversation(
            kind.conversation_id,
            provider_session_id=provider_session_id,
            chat_binding_id=chat_binding_id,
        )
    ]
    ends = [
        index
        for index, kind in enumerate(chat_kinds)
        if _chat_turn_edge(kind.event_type, kind.normalized_status) == "end"
    ]
    if ends:
        after, open_turn = chat_kinds[ends[-1]].sequence, chat_kinds[ends[-1] + 1 :]
    elif len(kinds) < _CHAT_STREAM_CATCH_UP_ROWS:
        after, open_turn = kinds[0].sequence - 1, chat_kinds
    else:
        return _ChatStreamStart(kinds[-1].sequence, kinds[-1].sequence, True)
    committed = [
        kind.sequence
        for kind in open_turn
        if kind.event_type == "response.output_item.done"
    ]
    return _ChatStreamStart(after, max(committed, default=after), False)


def _native_sse(
    event_type: str, payload: dict[str, Any], *, event_id: int | None
) -> str:
    frame = json.dumps({"type": event_type, **payload}, separators=(",", ":"))
    prefix = f"id: {event_id}\n" if event_id is not None else ""
    return f"{prefix}event: {event_type}\ndata: {frame}\n\n"


def _native_session_status(
    status: str, *, chat_binding_id: str, error: dict[str, str] | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {"conversation_id": chat_binding_id, "status": status}
    if error is not None:
        payload["error"] = error
    return payload


def _native_chat_frame(
    row: Any, *, provider_session_id: str, chat_binding_id: str
) -> tuple[str, dict[str, Any]] | None:
    """Return the native frame to send for a visible journal row, if any.

    The frame recorded with the row is replayed with its identity virtualized.
    A status edge or turn outcome recorded without one becomes a session status,
    so the client still settles the turn and rereads its items. The caller has
    already left out rows of other sessions (``_is_chat_row``).
    """

    event_type = str(row.event_type or "")
    recorded = (getattr(row, "metadata_", None) or {}).get("nativeFrame")
    if isinstance(recorded, dict):
        return event_type, _virtualize_identity(
            recorded,
            provider_session_id=provider_session_id,
            chat_binding_id=chat_binding_id,
        )
    edge = _chat_turn_edge(event_type, row.normalized_status)
    status = str(row.normalized_status or "")
    if event_type == "session.status" and status in {
        "running",
        "idle",
        "waiting",
        "failed",
    }:
        return "session.status", _native_session_status(
            status, chat_binding_id=chat_binding_id
        )
    if edge == "end":
        return "session.status", _native_session_status(
            "failed" if status == "failed" else "idle",
            chat_binding_id=chat_binding_id,
        )
    return None


def _native_terminal_status(
    envelope: BridgeTerminalEnvelope, *, chat_binding_id: str
) -> dict[str, Any]:
    if envelope.status in {"failed", "timed_out"}:
        return _native_session_status(
            "failed",
            chat_binding_id=chat_binding_id,
            error={
                "code": envelope.failure_code
                or f"workflow_chat_session_{envelope.status}",
                "message": f"The agent session ended: {envelope.status.replace('_', ' ')}.",
            },
        )
    return _native_session_status("idle", chat_binding_id=chat_binding_id)


async def _stream_workflow_chat_events(
    *,
    request: Request,
    chat_binding_id: str,
    bridge_session_id: str,
    provider_session_id: str,
    response_provider_session_id: str,
    initial_cursor: int | None,
    user: OperatorAdmission,
    service: Any,
    store: OmnigentBridgeSessionStore,
):
    """Yield the durable journal as Omnigent's native session stream.

    Authorization already ran before this generator is returned. The generator
    additionally re-verifies binding authority on a bounded cadence so a stream
    cannot silently outlive revoked authority. Frames carry Omnigent's own
    event names and payloads, which the native client parses; journal rows the
    durable projection marks non-visible and frames of other sessions are
    skipped, and every frame is virtualized so no server-side identity reaches
    the browser.

    ``Last-Event-ID`` or a cursor resumes after a delivered row. Without one,
    only the turn in progress is replayed (see ``_chat_stream_start``). A bare
    ``data: [DONE]`` closes the stream only after durable terminal evidence;
    idle expiry, a retention gap and lost authority end it without one, so the
    client reconnects and rereads the session, and a revoked reconnect is
    refused. Journal reads use the resolved ``bridge_session_id``;
    reauthorization uses the ``chat_binding_id``.
    """

    if initial_cursor is None:
        start = await _chat_stream_start(
            store,
            bridge_session_id,
            provider_session_id=response_provider_session_id,
            chat_binding_id=chat_binding_id,
        )
    else:
        start = _ChatStreamStart(initial_cursor, initial_cursor, False)
    last_sequence = start.after
    # Without the open turn's earlier content, a partial message would show.
    # Its committed items still arrive, and the next turn streams normally.
    turn_open = content_gap = start.turn_start_missing
    idle_polls = 0
    polls_since_reauth = 0
    while True:
        if await request.is_disconnected():
            return
        polls_since_reauth += 1
        try:
            poll_timeout = workflow_chat_stream_timeout(
                request, user, _BRIDGE_STREAM_POLL_SECONDS
            )
            if polls_since_reauth >= _FACADE_STREAM_REAUTH_EVERY_POLLS:
                polls_since_reauth = 0
                await revalidate_workflow_chat_access(request, user)
                refreshed = await _resolve_and_authorize_chat_binding(
                    chat_binding_id=chat_binding_id,
                    operation="stream_events",
                    user=user,
                    service=service,
                    store=store,
                )
                if (
                    not (
                        await _effective_capabilities(refreshed, user)
                    ).capabilities.get("viewTranscript", False)
                    or str(getattr(refreshed, "bridge_session_id", "") or "")
                    != bridge_session_id
                    or str(getattr(refreshed, "omnigent_session_id", "") or "")
                    != provider_session_id
                ):
                    raise WorkflowChatFacadeError(
                        "Workflow Chat transcript authority is no longer valid.",
                        failure_class="user_error",
                        status_code=status.HTTP_403_FORBIDDEN,
                        code=CODE_OPERATION_DENIED,
                    )
        except (WorkflowChatFacadeError, OmnigentBridgeError, HTTPException):
            yield f": {CODE_BINDING_UNKNOWN}\n\n"
            return
        page = await store.list_event_page(
            bridge_session_id, after=last_sequence, limit=_BRIDGE_STREAM_PAGE_SIZE
        )
        if (
            page.earliest_sequence is not None
            and last_sequence + 1 < page.earliest_sequence
        ):
            yield (
                f": retention_gap requested_after={last_sequence} "
                f"earliest_available={page.earliest_sequence}\n\n"
            )
            return
        for row in page.rows:
            last_sequence = row.sequence
            idle_polls = 0
            if not _is_chat_row(
                row,
                provider_session_id=response_provider_session_id,
                chat_binding_id=chat_binding_id,
            ):
                continue
            event_type = str(row.event_type or "")
            edge = _chat_turn_edge(event_type, row.normalized_status)
            if event_type == "response.created" or (edge == "start" and not turn_open):
                content_gap = False
            turn_open = edge == "start" or (turn_open and edge != "end")
            native = _native_chat_frame(
                row,
                provider_session_id=response_provider_session_id,
                chat_binding_id=chat_binding_id,
            )
            if event_type in _CHAT_CONTENT_DELTA_TYPES:
                if row.sequence <= start.committed_through or content_gap:
                    continue
                if native is None:
                    content_gap = True
                    continue
            if native is not None:
                yield _native_sse(*native, event_id=row.sequence)
        if (
            page.session_status in _BRIDGE_TERMINAL_STATUSES
            and last_sequence >= page.latest_sequence
            and not page.has_more
        ):
            confirmation = await store.list_event_page(
                bridge_session_id, after=last_sequence, limit=1
            )
            if confirmation.rows or confirmation.latest_sequence > last_sequence:
                continue
            envelope = _terminal_envelope(
                await store.get_bridge_session(bridge_session_id)
            )
            if envelope is not None:
                yield _native_sse(
                    "session.status",
                    _native_terminal_status(envelope, chat_binding_id=chat_binding_id),
                    event_id=None,
                )
                yield "data: [DONE]\n\n"
                return
        if page.has_more:
            continue
        idle_polls += 1
        yield ": keepalive\n\n"
        if idle_polls >= _BRIDGE_STREAM_MAX_IDLE_POLLS:
            return
        await asyncio.sleep(poll_timeout)


def _initial_stream_cursor(
    *, cursor: int | None, since: int | None, last_event_id: str | None
) -> int | None:
    """Return the row a reconnect resumes after, or ``None`` when none is named."""

    header_cursor: int | None = None
    if last_event_id:
        try:
            header_cursor = int(last_event_id)
        except ValueError as exc:
            raise WorkflowChatFacadeError(
                "The Last-Event-ID cursor is invalid.",
                failure_class="user_error",
                status_code=status.HTTP_400_BAD_REQUEST,
                code=CODE_MALFORMED_PAYLOAD,
            ) from exc
    return max(
        (value for value in (cursor, header_cursor, since) if value is not None),
        default=None,
    )


async def workflow_chat_binding_facade(
    chat_binding_id: str,
    omnigent_path: str,
    request: Request,
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_workflow_chat_access),
    service: Any = Depends(_get_execution_service),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
    proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
    registry: RetrievalCapabilityRegistry = Depends(get_capability_registry),
):
    """Single binding-scoped entrypoint for the native Omnigent Workflow Chat UI.

    Not a generic reverse proxy: every request is matched against an explicit
    method + route allowlist, reauthorized against the durable binding, checked
    for identity substitution, capability-gated from recomputed trusted state,
    and forwarded only to the server-resolved provider session with MoonMind
    credentials stripped and upstream credentials injected server-side.
    """

    try:
        return await _dispatch_workflow_chat_facade(
            chat_binding_id=chat_binding_id,
            omnigent_path=omnigent_path,
            request=request,
            config=config,
            user=user,
            service=service,
            store=store,
            proxy=proxy,
            registry=registry,
        )
    except (WorkflowChatFacadeError, OmnigentBridgeError) as exc:
        raise _http_error_from_bridge(exc) from exc


async def _read_bounded_facade_body(request: Request) -> bytes:
    """Read a complete facade body with a hard cap on streamed bytes."""

    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            declared_size = int(declared)
            if declared_size < 0 or declared_size > _FACADE_MAX_BODY_BYTES:
                raise ValueError("too large")
        except ValueError as exc:
            raise WorkflowChatFacadeError(
                "The request body exceeds the Workflow Chat facade limit.",
                failure_class="user_error",
                status_code=413,
                code=CODE_PAYLOAD_TOO_LARGE,
            ) from exc
    chunks: list[bytes] = []
    received = 0
    try:
        async for chunk in request.stream():
            received += len(chunk)
            if received > _FACADE_MAX_BODY_BYTES:
                raise WorkflowChatFacadeError(
                    "The request body exceeds the Workflow Chat facade limit.",
                    failure_class="user_error",
                    status_code=413,
                    code=CODE_PAYLOAD_TOO_LARGE,
                )
            chunks.append(chunk)
    except ClientDisconnect as exc:
        # Navigation or an aborted upload is not an API failure. Never parse
        # or forward the partial body, and keep its contents out of diagnostics.
        raise WorkflowChatFacadeError(
            "The request body was interrupted before it finished.",
            failure_class="user_error",
            status_code=400,
            code=CODE_MALFORMED_PAYLOAD,
        ) from exc
    return b"".join(chunks)


def _validate_native_resource_path(value: str | None) -> None:
    """Reject encoded traversal, absolute, drive/UNC, and NUL-bearing paths."""

    from urllib.parse import unquote

    candidate = str(value or "")
    for _ in range(3):
        decoded = unquote(candidate)
        if decoded == candidate:
            break
        candidate = decoded
    normalized = candidate.replace("\\", "/")
    parts = normalized.split("/")
    if (
        "\x00" in normalized
        or normalized.startswith("/")
        or normalized.startswith("//")
        or (len(normalized) >= 2 and normalized[1] == ":")
        or any(part in {".", ".."} for part in parts)
    ):
        raise WorkflowChatFacadeError(
            "The requested resource path is not permitted.",
            failure_class="user_error",
            status_code=403,
            code=CODE_OPERATION_DENIED,
        )


def _validate_native_match_paths(match: Any) -> None:
    """Validate every caller-controlled captured or wildcard path segment."""

    for name, value in match.params.items():
        if name in {"session_id", "runner_id"}:
            continue
        _validate_native_resource_path(value)


def _identity_query_values(query_params: Any) -> list[dict[str, str]]:
    """Preserve duplicate query values while scanning server-owned identities."""

    return [{str(key): str(value)} for key, value in query_params.multi_items()]


def _rewrite_native_facade_location(
    location: str, *, chat_binding_id: str, provider_session_id: str
) -> str:
    """Keep an upstream native API redirect inside the binding-scoped facade."""

    import posixpath
    from urllib.parse import urlsplit

    base = (f"{WORKFLOW_CHAT_BINDINGS_MOUNT_PATH}/{chat_binding_id}/omnigent").rstrip(
        "/"
    )
    target = str(location or "").strip()
    if not target:
        return base + "/"
    split = urlsplit(target)
    suffix = (f"?{split.query}" if split.query else "") + (
        f"#{split.fragment}" if split.fragment else ""
    )
    path_segments = [
        chat_binding_id if segment == provider_session_id else segment
        for segment in split.path.split("/")
    ]
    scoped_path = "/".join(path_segments)
    if split.scheme or split.netloc or scoped_path.startswith("/"):
        combined = base + "/" + scoped_path.lstrip("/")
    else:
        combined = base + "/" + scoped_path
    normalized = posixpath.normpath(combined)
    if normalized != base and not normalized.startswith(base + "/"):
        return base + "/"
    return normalized + suffix


def _native_response_from_receipt(value: Any) -> Response | None:
    """Rebuild a bounded native mutation response from its durable receipt."""

    if not isinstance(value, Mapping):
        return None
    try:
        status_code = int(value.get("statusCode"))
    except (TypeError, ValueError):
        return None
    media_type = str(value.get("mediaType") or "application/json")
    headers = {
        str(key): str(item)
        for key, item in dict(value.get("headers") or {}).items()
        if key in {"Content-Disposition", "Location"}
    }
    json_value = value.get("json")
    content = (
        json.dumps(json_value, separators=(",", ":")).encode()
        if "json" in value
        else b""
    )
    return Response(
        content=content,
        status_code=status_code,
        media_type=media_type,
        headers=headers,
    )


async def _dispatch_native_ui_http(
    *,
    match: Any,
    row: Any,
    request: Request,
    chat_binding_id: str,
    user: Any,
    store: OmnigentBridgeSessionStore,
    config: OmnigentBridgeConfig,
):
    """Relay one explicitly inventoried HTTP operation through its binding."""

    route = match.route
    if route.disposition != DISPOSITION_SERVED:
        raise NativeUiCompatibilityError(
            "The requested native UI operation requires compatibility review.",
            failure_class="user_error",
            status_code=status.HTTP_409_CONFLICT,
            code=CODE_COMPAT_REVIEW_REQUIRED,
        )
    provider_session_id = str(getattr(row, "omnigent_session_id", "") or "").strip()
    session_status = str(getattr(row, "status", "") or "")
    body = await _read_bounded_facade_body(request)
    parsed_body: Any | None = None
    content_type = str(request.headers.get("content-type") or "").lower()
    if body and content_type.split(";", 1)[0].strip() == "application/json":
        try:
            def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                value: dict[str, Any] = {}
                for key, item in pairs:
                    if key in value:
                        raise ValueError("duplicate JSON field")
                    value[key] = item
                return value

            parsed_body = json.loads(body, object_pairs_hook=unique_object)
            if not isinstance(parsed_body, dict):
                raise ValueError("JSON object required")
        except (ValueError, UnicodeDecodeError) as exc:
            raise WorkflowChatFacadeError(
                "The request body is not valid JSON.",
                failure_class="user_error",
                status_code=400,
                code=CODE_MALFORMED_PAYLOAD,
            ) from exc
    elif body and route.name != "resource_upload":
        raise WorkflowChatFacadeError(
            "The native operation requires a reviewed JSON request.",
            failure_class="user_error",
            status_code=415,
            code=CODE_UNSUPPORTED_MEDIA_TYPE,
        )
    assert_no_identity_substitution(
        chat_binding_id=chat_binding_id,
        path_session_id=match.params.get("session_id"),
        query=_identity_query_values(request.query_params),
        body=parsed_body,
        headers=request.headers,
    )
    validate_native_ui_http_fields(
        match,
        method=request.method.upper(),
        query=list(request.query_params.multi_items()),
        body=parsed_body if body else (
            {} if route.mutation and request.method in {"POST", "PUT", "PATCH"}
            else None
        ),
    )
    if route.name == "resource_upload":
        from starlette.datastructures import UploadFile
        from starlette.formparsers import MultiPartException, MultiPartParser

        async def upload_stream():
            yield body

        try:
            if not content_type.startswith("multipart/form-data;"):
                raise ValueError("multipart required")
            form = await MultiPartParser(
                request.headers, upload_stream(), max_files=1, max_fields=0,
            ).parse()
            try:
                parts = list(form.multi_items())
                if (
                    len(parts) != 1
                    or parts[0][0] != "file"
                    or not isinstance(parts[0][1], UploadFile)
                    or not parts[0][1].filename
                ):
                    raise ValueError("one file part required")
            finally:
                await form.close()
        except (MultiPartException, ValueError) as exc:
            raise WorkflowChatFacadeError(
                "The upload requires exactly one file part.",
                failure_class="user_error",
                status_code=400,
                code=CODE_MALFORMED_PAYLOAD,
            ) from exc
    runner_alias = str(match.params.get("runner_id") or "")
    if runner_alias and runner_alias != chat_binding_id:
        raise WorkflowChatFacadeError(
            "The request attempts to supply a server-owned runner identity.",
            failure_class="user_error",
            status_code=403,
            code=CODE_OPERATION_DENIED,
        )
    _validate_native_match_paths(match)

    if config.host_protocol_mode != HOST_PROTOCOL_MODE_PROXY:
        raise WorkflowChatFacadeError(
            "The selected Omnigent host mode does not support this native route.",
            failure_class="user_error",
            status_code=status.HTTP_409_CONFLICT,
            code="omnigent_bridge_mode_unsupported",
        )

    capability_set = await _effective_capabilities(row, user)
    capabilities = capability_set.capabilities
    if route.capability and not capabilities.get(route.capability, False):
        raise WorkflowChatFacadeError(
            "The requested operation is not permitted for this binding.",
            failure_class="user_error",
            status_code=403,
            code=CODE_OPERATION_DENIED,
            public_details={
                "requiredCapability": route.capability,
                "disabledReason": str(
                    capability_set.disabled_reasons.get(
                        route.capability, "policy_or_capability_denied"
                    )
                    or "policy_or_capability_denied"
                )[:256],
            },
        )
    if route.mutation and is_read_only(session_status):
        raise WorkflowChatFacadeError(
            "This Workflow Chat session is terminal and read-only.",
            failure_class="user_error",
            status_code=409,
            code=CODE_SESSION_READ_ONLY,
        )

    # Topology/liveness and reconnect are projections of the durable binding;
    # browser-provided host, runner, profile, or endpoint identity is never used.
    if route.name == "host_liveness":
        return {
            "hosts": [{"id": chat_binding_id, "state": _facade_reconnect_state(row)}]
        }
    if route.name == "runner_liveness":
        return {
            "chatBindingId": chat_binding_id,
            "state": _facade_reconnect_state(row),
            "readOnly": is_read_only(session_status),
        }
    if (
        route.name == "session_items"
        and is_read_only(session_status)
        and (getattr(row, "final_snapshot_ref", None) or not provider_session_id)
    ):
        captured_page = await _durable_terminal_items_page(
            row,
            chat_binding_id=chat_binding_id,
            query_params=request.query_params,
        )
        if captured_page is not None:
            return captured_page
    if not provider_session_id and route.name != "session_reconnect":
        raise WorkflowChatFacadeError(
            "The Workflow Chat binding has no active provider session yet.",
            failure_class="user_error",
            status_code=409,
            code=CODE_SESSION_NOT_READY,
        )

    fresh_row = row
    scan_evidence: NativeScanEvidence | None = None
    effective_key: str | None = None
    request_time: str | None = None
    request_preconditions: dict[str, Any] = {}
    if route.mutation:
        effective_key = _facade_idempotency_key(request) or f"mm-{uuid4().hex}"
        scan_payload: Any = (
            parsed_body if parsed_body is not None else body if body else {}
        )
        scan_evidence = _enforce_native_outbound_scan(
            surface=NativeScanSurface.NATIVE_MUTATION,
            body=scan_payload,
            idempotency_key=effective_key,
            chat_binding_id=chat_binding_id,
            user=user,
            operation=route.name,
        )
        request_preconditions = _mutation_preconditions(
            parsed_body if isinstance(parsed_body, Mapping) else None
        )
        fresh_row, fresh_provider, fresh_capabilities = (
            await _revalidate_binding_before_mutation(
                store=store,
                chat_binding_id=chat_binding_id,
                expected_provider_session_id=provider_session_id,
                expected_authority_digest=capability_set.authority_digest,
                user=user,
                **request_preconditions,
            )
        )
        if route.capability and not fresh_capabilities.get(route.capability, False):
            raise WorkflowChatFacadeError(
                "The requested operation is not permitted for this binding.",
                failure_class="user_error",
                status_code=403,
                code=CODE_OPERATION_DENIED,
            )
        if canonical_payload_digest(scan_payload) != scan_evidence.payload_digest:
            raise WorkflowChatFacadeError(
                "The security scan required for this request is unavailable.",
                failure_class="system_error",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code=CODE_ENFORCEMENT_UNAVAILABLE,
            )
        provider_session_id = fresh_provider
        request_time = datetime.now(tz=UTC).isoformat()
        claimed = await _claim_facade_message(
            store=store,
            row=fresh_row,
            event_type=route.name,
            actor=workflow_chat_actor(user),
            operator_admission=user if isinstance(user, OperatorAdmission) else None,
            idempotency_key=effective_key,
            payload_digest=scan_evidence.payload_digest,
            scan_evidence=scan_evidence,
            request_time=request_time,
            request_preconditions=request_preconditions,
        )
        if not claimed:
            prior = await store.get_lifecycle_event_metadata(
                fresh_row.idempotency_key,
                event_identity=(
                    f"workflow-chat-control:{route.name}:posted:{effective_key}"
                ),
            )
            replay = _native_response_from_receipt(
                prior.get("normalizedResult") if isinstance(prior, dict) else None
            )
            if replay is not None:
                return replay
            raise WorkflowChatFacadeError(
                "The prior request is still pending or its delivery is unknown.",
                failure_class="system_error",
                status_code=status.HTTP_409_CONFLICT,
                code=CODE_SESSION_NOT_READY,
            )

    from urllib.parse import urlencode, urlsplit

    # Reconnect is a MoonMind-owned durable-state projection in the pinned
    # compatibility profile.  It still is a mutation: claim the idempotency key,
    # revalidate authority, and persist the same terminal receipt as an upstream
    # mutation before reporting success.  An early local return here previously
    # left this one stock native control without mutation evidence (#3632).
    if route.name == "session_reconnect":
        assert effective_key and scan_evidence and request_time
        dispatch_time = datetime.now(tz=UTC).isoformat()
        normalized = {
            "chatBindingId": chat_binding_id,
            "state": _facade_reconnect_state(fresh_row),
            "readOnly": is_read_only(str(getattr(fresh_row, "status", "") or "")),
        }
        encoded = json.dumps(normalized, separators=(",", ":")).encode()
        receipt_result = {
            "statusCode": status.HTTP_200_OK,
            "mediaType": "application/json",
            "headers": {},
            "bodyDigest": sha256(encoded).hexdigest(),
            "json": normalized,
        }
        await _record_facade_mutation_audit(
            store=store,
            row=fresh_row,
            control_type=route.name,
            outcome="posted",
            actor=workflow_chat_actor(user),
            idempotency_key=effective_key,
            scan_evidence=scan_evidence,
            upstream_result=receipt_result,
            request_time=request_time,
            dispatch_time=dispatch_time,
            request_preconditions=request_preconditions,
        )
        _audit_facade(
            outcome="mutation",
            operation=route.name,
            chat_binding_id=chat_binding_id,
            user=user,
            reason="binding_scoped_native_local",
        )
        return Response(
            content=encoded,
            status_code=status.HTTP_200_OK,
            media_type="application/json",
        )

    if isinstance(parsed_body, dict) and NATIVE_HTTP_PRECONDITIONS.intersection(
        parsed_body
    ):
        body = json.dumps(
            {
                key: value for key, value in parsed_body.items()
                if key not in NATIVE_HTTP_PRECONDITIONS
            },
            separators=(",", ":"),
        ).encode()

    upstream_path = upstream_http_path(match, provider_session_id)
    query = urlencode(list(request.query_params.multi_items()))
    base = urlsplit(resolved_server_url())
    upstream_url = f"{base.scheme}://{base.netloc}{upstream_path}"
    if query:
        upstream_url += "?" + query
    headers: dict[str, str] = {"Accept": str(request.headers.get("accept") or "*/*")}
    content_type = request.headers.get("content-type")
    if content_type:
        headers["Content-Type"] = str(content_type)
    idempotency_key = request.headers.get("idempotency-key")
    if idempotency_key:
        headers["Idempotency-Key"] = str(idempotency_key)[:256]

    dispatch_time = datetime.now(tz=UTC).isoformat() if route.mutation else None
    receipt_result: dict[str, Any] | None = None
    try:
        async with _authenticated_upstream(
            lambda client: client.request(
                request.method.upper(),
                upstream_url,
                data=body or None,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=30),
            ),
            headers=headers,
        ) as upstream:
            chunks: list[bytes] = []
            received = 0
            async for chunk in upstream.content.iter_chunked(64 * 1024):
                received += len(chunk)
                if received > _FACADE_MAX_BODY_BYTES:
                    raise WorkflowChatFacadeError(
                        "The upstream response exceeds the facade limit.",
                        failure_class="integration_error",
                        status_code=502,
                        code=CODE_PAYLOAD_TOO_LARGE,
                    )
                chunks.append(chunk)
            payload = b"".join(chunks)
            response_type = str(
                upstream.headers.get("content-type") or "application/octet-stream"
            )
            normalized_json: Any = None
            if "json" in response_type.lower() and upstream.status not in {
                204,
                304,
            }:
                try:
                    value = json.loads(payload)
                except (json.JSONDecodeError, ValueError) as exc:
                    raise WorkflowChatFacadeError(
                        "The upstream response is not valid JSON.",
                        failure_class="integration_error",
                        status_code=502,
                        code="omnigent_bridge_upstream_payload",
                    ) from exc
                if value is not None:
                    value = _virtualize_facade_payload(
                        value,
                        provider_session_id=provider_session_id,
                        chat_binding_id=chat_binding_id,
                    )
                    normalized_json = value
                    payload = json.dumps(value, separators=(",", ":")).encode()
            response_headers: dict[str, str] = {}
            disposition = str(upstream.headers.get("content-disposition") or "")
            if disposition and "\r" not in disposition and "\n" not in disposition:
                response_headers["Content-Disposition"] = disposition[:512]
            location = str(upstream.headers.get("location") or "")
            if location and "\r" not in location and "\n" not in location:
                response_headers["Location"] = _rewrite_native_facade_location(
                    location,
                    chat_binding_id=chat_binding_id,
                    provider_session_id=provider_session_id,
                )
            result = Response(
                content=payload,
                status_code=upstream.status,
                media_type=response_type.split(";", 1)[0],
                headers=response_headers,
            )
            receipt_result = {
                "statusCode": upstream.status,
                "mediaType": response_type.split(";", 1)[0],
                "headers": response_headers,
                "bodyDigest": sha256(payload).hexdigest(),
            }
            if normalized_json is not None:
                receipt_result["json"] = normalized_json
    except (aiohttp.ClientError, httpx.HTTPError, asyncio.TimeoutError) as exc:
        if route.mutation:
            assert effective_key and scan_evidence and request_time
            await _record_facade_mutation_audit(
                store=store,
                row=fresh_row,
                control_type=route.name,
                outcome="delivery_unknown",
                actor=workflow_chat_actor(user),
                idempotency_key=effective_key,
                scan_evidence=scan_evidence,
                request_time=request_time,
                dispatch_time=dispatch_time,
                request_preconditions=request_preconditions,
            )
        raise WorkflowChatFacadeError(
            "The upstream Omnigent route is unavailable.",
            failure_class="integration_error",
            status_code=502,
            code="omnigent_chat_upstream_unavailable",
        ) from exc
    except WorkflowChatFacadeError:
        if route.mutation:
            assert effective_key and scan_evidence and request_time
            await _record_facade_mutation_audit(
                store=store,
                row=fresh_row,
                control_type=route.name,
                outcome="delivery_unknown",
                actor=workflow_chat_actor(user),
                idempotency_key=effective_key,
                scan_evidence=scan_evidence,
                request_time=request_time,
                dispatch_time=dispatch_time,
                request_preconditions=request_preconditions,
            )
        raise
    except Exception:
        if route.mutation:
            assert effective_key and scan_evidence and request_time
            await _record_facade_mutation_audit(
                store=store,
                row=fresh_row,
                control_type=route.name,
                outcome="delivery_unknown",
                actor=workflow_chat_actor(user),
                idempotency_key=effective_key,
                scan_evidence=scan_evidence,
                request_time=request_time,
                dispatch_time=dispatch_time,
                request_preconditions=request_preconditions,
            )
        raise

    if route.mutation:
        assert effective_key and scan_evidence and request_time and receipt_result
        await _record_facade_mutation_audit(
            store=store,
            row=fresh_row,
            control_type=route.name,
            outcome="posted",
            actor=workflow_chat_actor(user),
            idempotency_key=effective_key,
            scan_evidence=scan_evidence,
            upstream_result=receipt_result,
            request_time=request_time,
            dispatch_time=dispatch_time,
            request_preconditions=request_preconditions,
        )
        _audit_facade(
            outcome="mutation",
            operation=route.name,
            chat_binding_id=chat_binding_id,
            user=user,
            reason="binding_scoped_native_http",
        )
    return result


# Register the single binding-scoped facade handler once per HTTP method with an
# explicit, method-suffixed operation id. A single ``api_route(methods=[...])``
# derives its OpenAPI operation id from ``route.methods`` (a set), so the
# exported operation id — and the frontend types generated from it — would flip
# between ``_get`` and ``_post`` across processes with different hash seeds,
# making the generated-contract check non-deterministic. One route per method
# keeps the exported contract stable (matching the proxy router idiom).
for _facade_method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
    workflow_chat_router.add_api_route(
        "/{chat_binding_id}/omnigent/{omnigent_path:path}",
        workflow_chat_binding_facade,
        methods=[_facade_method],
        operation_id=f"workflow_chat_binding_facade_{_facade_method.lower()}",
        responses=_PUBLIC_ERROR_RESPONSES,
    )


async def _dispatch_workflow_chat_facade(
    *,
    chat_binding_id: str,
    omnigent_path: str,
    request: Request,
    config: OmnigentBridgeConfig,
    user: OperatorAdmission,
    service: Any,
    store: OmnigentBridgeSessionStore,
    proxy: OmnigentBridgeSessionProxy | None,
    registry: RetrievalCapabilityRegistry,
):
    # 1. Resolve + authorize the durable binding first, so an unauthorized
    #    caller cannot even probe which routes exist (fully non-enumerating).
    match = match_facade_operation(request.method, omnigent_path)
    native_match = (
        None if match else classify_native_ui_http(request.method, omnigent_path)
    )
    operation_name = (
        match.operation.name
        if match
        else native_match.route.name if native_match else "unknown"
    )
    row = await _resolve_and_authorize_chat_binding(
        chat_binding_id=chat_binding_id,
        operation=operation_name,
        user=user,
        service=service,
        store=store,
    )

    # 2. Enforce the explicit method + route allowlist.
    if match is None and native_match is None:
        _audit_facade(
            outcome="denied",
            operation="unknown",
            chat_binding_id=chat_binding_id,
            user=user,
            reason="route_not_allowlisted",
        )
        raise WorkflowChatFacadeError(
            "The requested route is not available on this binding.",
            failure_class="user_error",
            status_code=status.HTTP_404_NOT_FOUND,
            code=CODE_ROUTE_NOT_ALLOWLISTED,
        )
    if native_match is not None:
        return await _dispatch_native_ui_http(
            match=native_match,
            row=row,
            request=request,
            chat_binding_id=chat_binding_id,
            user=user,
            store=store,
            config=config,
        )
    assert match is not None
    operation = match.operation
    params = match.params
    # Journal reads use the resolved durable bridge-session key; the browser only
    # ever names the opaque ``chat_binding_id`` (they are the same value today but
    # diverge once #3633 adds a dedicated binding column — see module note).
    bridge_session_id = str(getattr(row, "bridge_session_id", "") or "").strip()
    provider_session_id = str(getattr(row, "omnigent_session_id", "") or "").strip()
    session_status = str(getattr(row, "status", "") or "")
    # Capabilities are recomputed from trusted status *and* intersected with the
    # binding's stored policy so a disabled operation is never re-advertised or
    # re-authorized from status alone.
    capability_set = await _effective_capabilities(row, user)
    capabilities = capability_set.capabilities

    # 3. Read a bounded JSON body for mutations before the substitution guard.
    body: dict[str, Any] | None = None
    if request.method.upper() == "POST":
        body = await _read_facade_json_body(request)

    # 4. Reject any attempt to substitute a server-owned identity in the path,
    #    query, body, or headers (session id may only echo the bound id).
    try:
        assert_no_identity_substitution(
            chat_binding_id=chat_binding_id,
            path_session_id=params.get("session_id"),
            query=_identity_query_values(request.query_params),
            body=body,
            headers=request.headers,
        )
    except WorkflowChatFacadeError:
        _audit_facade(
            outcome="denied",
            operation=operation.name,
            chat_binding_id=chat_binding_id,
            user=user,
            reason="identity_substitution",
        )
        raise

    # 5. Liveness probe is served locally and never forwarded upstream.
    if operation.name == "liveness":
        return {
            "chatBindingId": chat_binding_id,
            "state": _facade_liveness_state(row),
            "readOnly": is_read_only(session_status),
            "capabilities": capabilities,
            "disabledReasons": capability_set.disabled_reasons,
            "capabilitySchemaVersion": capability_set.schema_version,
            "capabilityAuthorityDigest": capability_set.authority_digest,
        }

    # Stock Omnigent boot probes are projected locally. The native presentation
    # client needs these shapes to start, but it must not inherit the upstream
    # server's global account/session authority through a workflow binding.
    if operation.name == "native_server_info":
        return {
            "session_journal": await _journal_advertised(
                row, capabilities=capabilities, proxy=proxy
            ),
            "accounts_enabled": False,
            "single_user": False,
            "login_url": None,
            "needs_setup": False,
            "databricks_features": False,
            "managed_sandboxes_enabled": False,
            "sandbox_provider": None,
            "sharing_mode": "off",
            "public_sharing_enabled": False,
            "server_version": None,
            "smart_routing_enabled": False,
            "smart_routing_sources": [],
            "harness_install_enabled": False,
            "installable_harnesses": [],
            "dictation_available": False,
        }
    if operation.name == "native_current_user":
        return {"user_id": "workflow-owner", "is_admin": False}
    if operation.name == "list_projects":
        return []

    # 6. Recompute-driven capability + session-state gates.
    #    A terminal binding deliberately survives provider cleanup with durable
    #    final snapshots and event journals, so its read-only transcript bootstrap
    #    (``get_session``) is served from the durable projection rather than
    #    requiring a live upstream session id. Every other provider-session-backed
    #    operation still fails closed until a session is attached.
    serve_durable_terminal_snapshot = (
        operation.name in {"get_session", "list_sessions"}
        and is_read_only(session_status)
        and (
            getattr(row, "final_snapshot_ref", None) or not provider_session_id
            or decode_embedded_retained_session(dict(row.metadata_ or {}))["isEmbedded"]
        )
    )
    serve_saved_child_sessions = (
        operation.name == "list_child_sessions" and is_read_only(session_status)
    )
    if (
        operation.requires_provider_session
        and not provider_session_id
        and not serve_durable_terminal_snapshot
        and not serve_saved_child_sessions
    ):
        raise WorkflowChatFacadeError(
            "The Workflow Chat binding has no active provider session yet.",
            failure_class="user_error",
            status_code=status.HTTP_409_CONFLICT,
            code=CODE_SESSION_NOT_READY,
        )
    if operation.capability and not capabilities.get(operation.capability, False):
        _audit_facade(
            outcome="denied",
            operation=operation.name,
            chat_binding_id=chat_binding_id,
            user=user,
            reason="capability_denied",
        )
        # AC6: a denied essential read must explain itself visibly instead of
        # surfacing as an opaque 403. The envelope carries only the redacted
        # capability reason (never provider identity or transcript content) so
        # the native UI can render an access-denied state rather than a blank
        # panel (MoonLadderStudios/MoonMind#4013).
        raise WorkflowChatFacadeError(
            "The requested operation is not permitted for this binding.",
            failure_class="user_error",
            status_code=status.HTTP_403_FORBIDDEN,
            code=CODE_OPERATION_DENIED,
            public_details={
                "requiredCapability": operation.capability,
                "disabledReason": str(
                    capability_set.disabled_reasons.get(
                        operation.capability, "policy_or_capability_denied"
                    )
                    or "policy_or_capability_denied"
                )[:256],
            },
        )

    # Stock native-app boot reads served as bounded binding-local projections
    # (MoonLadderStudios/MoonMind#4013 AC5). They run before the facade-mode
    # gate because they never forward upstream: no provider credential, host,
    # or cross-binding enumeration is involved. Every identifier the browser
    # sees is the opaque chatBindingId.
    if operation.name == "list_harnesses":
        return {
            "object": "list",
            "data": [],
            "first_id": None,
            "last_id": None,
            "has_more": False,
        }
    if operation.name == "get_session_agent":
        return {
            "id": chat_binding_id,
            "sessionId": chat_binding_id,
            "session_id": chat_binding_id,
            "chatBindingId": chat_binding_id,
            "state": _facade_reconnect_state(row),
            "readOnly": is_read_only(session_status),
            "providerSessionAvailable": bool(provider_session_id),
        }
    if operation.name == "get_session_environment":
        return {
            "id": "default",
            "chatBindingId": chat_binding_id,
            "state": _facade_reconnect_state(row),
            "readOnly": is_read_only(session_status),
            "providerSessionAvailable": bool(provider_session_id),
        }
    if serve_saved_child_sessions:
        return await _saved_child_sessions_page(row, chat_binding_id=chat_binding_id)
    if (
        operation.name == "session_journal" or operation.name in _BREAKDOWN_READS
    ) and not provider_session_id:
        # Omnigent keeps these; MoonMind's capture does not copy them.
        if is_read_only(session_status):
            raise (
                _journal_error(CODE_JOURNAL_EXPIRED)
                if operation.name == "session_journal"
                else _breakdown_error(CODE_BREAKDOWN_EXPIRED)
            )
        raise WorkflowChatFacadeError(
            "The Workflow Chat binding has no active provider session yet.",
            failure_class="user_error",
            status_code=status.HTTP_409_CONFLICT,
            code=CODE_SESSION_NOT_READY,
        )

    # A retired transport never reconnects through the current proxy. Its
    # binding-local journal and captured terminal history remain readable.
    facade, facade_embedded = await _resolve_session_control_facade(
        session_id=provider_session_id,
        config=config,
        proxy=proxy,
        store=store,
    )
    if operation.name == "list_agents" and (
        facade_embedded or decode_embedded_retained_session(dict(row.metadata_ or {}))["isEmbedded"]
    ):
        return []
    if operation.name == "session_journal":
        return await _session_journal_page(
            facade,
            query_params=request.query_params,
            provider_session_id=provider_session_id,
            chat_binding_id=chat_binding_id,
        )
    if operation.name in _BREAKDOWN_READS:
        return await _session_breakdown(
            operation.name,
            facade,
            request=request,
            provider_session_id=provider_session_id,
            chat_binding_id=chat_binding_id,
            capabilities=capabilities,
        )
    if operation.name != "stream_events" and facade is None and not serve_durable_terminal_snapshot:
        raise WorkflowChatFacadeError(
            "The Omnigent bridge host protocol mode does not support this route.",
            failure_class="system_error",
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            code="omnigent_bridge_mode_unsupported",
        )

    if operation.name == "list_child_sessions":
        return await _live_child_sessions_page(
            facade,
            provider_session_id=provider_session_id,
            chat_binding_id=chat_binding_id,
        )

    # 7. Native session stream from the durable journal (cursor + reauth).
    if operation.name == "stream_events":
        initial_cursor = _initial_stream_cursor(
            cursor=_strict_query_cursor(request.query_params.get("cursor"), "cursor"),
            since=_strict_query_cursor(request.query_params.get("since"), "since"),
            last_event_id=request.headers.get("Last-Event-ID"),
        )
        return StreamingResponse(
            _stream_workflow_chat_events(
                request=request,
                chat_binding_id=chat_binding_id,
                bridge_session_id=bridge_session_id,
                provider_session_id=provider_session_id,
                response_provider_session_id=_durable_provider_session_id(row),
                initial_cursor=initial_cursor,
                user=user,
                service=service,
                store=store,
            ),
            media_type="text/event-stream",
            # As Omnigent's own stream: no proxy may hold frames back.
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # 8. Session metadata / catalog.
    if operation.name == "list_agents":
        agents = await facade.list_agents()
        return _virtualize_facade_payload(
            agents,
            provider_session_id=provider_session_id,
            chat_binding_id=chat_binding_id,
        )

    if operation.name == "list_sessions":
        snapshot = (
            await _terminal_bootstrap_snapshot(
                row,
                chat_binding_id=chat_binding_id,
                capabilities=capabilities,
                facade=facade,
            )
            if serve_durable_terminal_snapshot
            else await facade.get_session(provider_session_id)
        )
        virtualized = _virtualize_facade_payload(
            snapshot,
            provider_session_id=(
                _durable_provider_session_id(row)
                if serve_durable_terminal_snapshot
                else provider_session_id
            ),
            chat_binding_id=chat_binding_id,
        )
        if not isinstance(virtualized, dict):
            raise WorkflowChatFacadeError(
                "The bound session catalog has an unsupported response shape.",
                failure_class="integration_error",
                status_code=status.HTTP_502_BAD_GATEWAY,
                code="omnigent_bridge_upstream_payload",
            )
        virtualized["capabilities"] = capabilities
        virtualized["readOnly"] = is_read_only(session_status)
        return {
            "object": "list",
            "data": [virtualized],
            "first_id": chat_binding_id,
            "last_id": chat_binding_id,
            "has_more": False,
        }

    # 9. Session snapshot / bootstrap / history.
    if operation.name == "get_session":
        read_options = _session_read_options(request.query_params)
        if serve_durable_terminal_snapshot:
            # Captured history survives runtime and provider cleanup.
            snapshot = await _terminal_bootstrap_snapshot(
                row,
                chat_binding_id=chat_binding_id,
                capabilities=capabilities,
                facade=facade,
                read_options=read_options,
            )
            snapshot["capabilities"] = capabilities
            snapshot["readOnly"] = True
            return _virtualize_facade_payload(
                snapshot,
                provider_session_id=_durable_provider_session_id(row),
                chat_binding_id=chat_binding_id,
            )
        snapshot = await facade.get_session(provider_session_id, **read_options)
        virtualized = _virtualize_facade_payload(
            snapshot,
            provider_session_id=provider_session_id,
            chat_binding_id=chat_binding_id,
        )
        if isinstance(virtualized, dict):
            virtualized["capabilities"] = capabilities
            virtualized["readOnly"] = is_read_only(session_status)
        return virtualized

    # 10. Message / control events — routed through the shared control path.
    if operation.name == "post_event":
        request_preconditions = _mutation_preconditions(body)
        try:
            event = BridgeSessionEventRequest.model_validate(body or {})
        except ValidationError as exc:
            raise WorkflowChatFacadeError(
                "The control event body is not a supported shape.",
                failure_class="user_error",
                status_code=status.HTTP_400_BAD_REQUEST,
                code=CODE_MALFORMED_PAYLOAD,
            ) from exc
        required = required_capability_for_event(event.type)
        allow_terminal_mutation = required in {"harvestEvidence", "cleanupSession"}
        if is_read_only(session_status) and not allow_terminal_mutation:
            raise WorkflowChatFacadeError(
                "This Workflow Chat session is terminal and read-only.",
                failure_class="user_error",
                status_code=status.HTTP_409_CONFLICT,
                code=CODE_SESSION_READ_ONLY,
            )
        if not capabilities.get(required, False):
            _audit_facade(
                outcome="denied",
                operation="post_event",
                chat_binding_id=chat_binding_id,
                user=user,
                reason="capability_denied",
            )
            raise WorkflowChatFacadeError(
                "The requested control is not permitted for this binding.",
                failure_class="user_error",
                status_code=status.HTTP_403_FORBIDDEN,
                code=CODE_OPERATION_DENIED,
                public_details={
                    "requiredCapability": required,
                    "disabledReason": str(
                        capability_set.disabled_reasons.get(
                            required, "policy_or_capability_denied"
                        )
                        or "policy_or_capability_denied"
                    )[:256],
                },
            )

        # Idempotent submission: a caller-supplied ``Idempotency-Key`` makes a
        # browser retry or double-submit resolve to exactly one provider turn.
        # Resolved before the scan so the scan evidence binds the decision to
        # both the canonical payload digest and the idempotency key.
        client_key = _facade_idempotency_key(request)
        effective_key = client_key or f"mm-{uuid4().hex}"

        # Fail-closed outbound secret scan before any provider forward. The
        # digest-bound evidence proves which exact payload was scanned, so a
        # retry, queued flush, steer, reconnect replay, or reconciliation cannot
        # reuse an allow result after the content changes.
        scan_evidence = _enforce_native_outbound_scan(
            surface=NativeScanSurface.MESSAGE,
            body=body,
            idempotency_key=effective_key,
            chat_binding_id=chat_binding_id,
            user=user,
            operation="post_event",
        )

        # Revalidate the binding/session state at the mutation handoff (CAS):
        # the row was loaded before the body was buffered and scanned.
        fresh_row, fresh_provider, fresh_capabilities = (
            await _revalidate_binding_before_mutation(
                store=store,
                chat_binding_id=chat_binding_id,
                expected_provider_session_id=provider_session_id,
                expected_authority_digest=capability_set.authority_digest,
                user=user,
                allow_terminal_mutation=allow_terminal_mutation,
                **request_preconditions,
            )
        )
        if not fresh_capabilities.get(required, False):
            _audit_facade(
                outcome="denied",
                operation="post_event",
                chat_binding_id=chat_binding_id,
                user=user,
                reason="capability_revoked",
            )
            raise WorkflowChatFacadeError(
                "The requested control is not permitted for this binding.",
                failure_class="user_error",
                status_code=status.HTTP_403_FORBIDDEN,
                code=CODE_OPERATION_DENIED,
            )

        # The provider forward must carry the exact payload that was scanned. A
        # digest mismatch here means the payload changed after the scan (an
        # unscanned-forward attempt) and fails closed rather than forwarding.
        if canonical_payload_digest(body or {}) != scan_evidence.payload_digest:
            raise WorkflowChatFacadeError(
                "The security scan required for this request is unavailable.",
                failure_class="system_error",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code=CODE_ENFORCEMENT_UNAVAILABLE,
            )

        request_time = datetime.now(tz=UTC).isoformat()
        claimed = await _claim_facade_message(
            store=store,
            row=fresh_row,
            event_type=event.type,
            actor=workflow_chat_actor(user),
            operator_admission=user if isinstance(user, OperatorAdmission) else None,
            idempotency_key=effective_key,
            payload_digest=scan_evidence.payload_digest,
            scan_evidence=scan_evidence,
            request_time=request_time,
            request_preconditions=request_preconditions,
        )
        if not claimed:
            # Replay of a previously accepted key: reconcile without re-posting.
            _audit_facade(
                outcome="deduplicated",
                operation=f"post_event:{event.type}",
                chat_binding_id=chat_binding_id,
                user=user,
            )
            prior = await store.get_lifecycle_event_metadata(
                fresh_row.idempotency_key,
                event_identity=(
                    f"workflow-chat-control:{event.type}:posted:{effective_key}"
                ),
            )
            if isinstance(prior, dict) and "normalizedResult" in prior:
                return prior["normalizedResult"]
            reconciled = await _reconcile_facade_mutation(
                store=store,
                row=fresh_row,
                facade=facade,
                control_type=event.type,
                idempotency_key=effective_key,
                provider_session_id=fresh_provider,
                chat_binding_id=chat_binding_id,
                actor=workflow_chat_actor(user),
                scan_evidence=scan_evidence,
                request_preconditions=request_preconditions,
            )
            if reconciled is not None:
                return reconciled
            raise WorkflowChatFacadeError(
                "The prior request is still pending or its delivery is unknown.",
                failure_class="system_error",
                status_code=status.HTTP_409_CONFLICT,
                code=CODE_SESSION_NOT_READY,
            )
        dispatch_time = datetime.now(tz=UTC).isoformat()

        try:
            result = await _apply_owned_session_control(
                control_facade=facade,
                session_id=fresh_provider,
                payload=event,
                config=config,
                actor=workflow_chat_actor(user),
                proxy=proxy,
                registry=registry,
                store=store,
            )
        except Exception:
            # The provider may have accepted the request before the transport
            # failed. Persist the ambiguity and leave the claim occupied so a
            # retry reconciles instead of repeating the side effect.
            await _record_facade_mutation_audit(
                store=store,
                row=fresh_row,
                control_type=event.type,
                outcome="delivery_unknown",
                actor=workflow_chat_actor(user),
                idempotency_key=effective_key,
                scan_evidence=scan_evidence,
                request_time=request_time,
                dispatch_time=dispatch_time,
                request_preconditions=request_preconditions,
            )
            raise
        await _record_facade_mutation_audit(
            store=store,
            row=fresh_row,
            control_type=event.type,
            outcome="posted",
            actor=workflow_chat_actor(user),
            idempotency_key=effective_key,
            scan_evidence=scan_evidence,
            upstream_result=result,
            request_time=request_time,
            dispatch_time=dispatch_time,
            request_preconditions=request_preconditions,
        )
        _audit_facade(
            outcome="mutation",
            operation=f"post_event:{event.type}",
            chat_binding_id=chat_binding_id,
            user=user,
        )
        return _virtualize_facade_payload(
            result,
            provider_session_id=fresh_provider,
            chat_binding_id=chat_binding_id,
        )

    # 11. Elicitation / approval resolution.
    if operation.name == "resolve_elicitation":
        request_preconditions = _mutation_preconditions(body)
        if is_read_only(session_status):
            raise WorkflowChatFacadeError(
                "This Workflow Chat session is terminal and read-only.",
                failure_class="user_error",
                status_code=status.HTTP_409_CONFLICT,
                code=CODE_SESSION_READ_ONLY,
            )
        # Approval resolution requires its own capability (intersected with the
        # binding policy), not merely a non-terminal session. A workflow owner
        # whose effective policy denies approval must not resolve elicitations.
        if not capabilities.get(CAP_RESOLVE_ELICITATION, False):
            _audit_facade(
                outcome="denied",
                operation="resolve_elicitation",
                chat_binding_id=chat_binding_id,
                user=user,
                reason="capability_denied",
            )
            raise WorkflowChatFacadeError(
                "Approval resolution is not permitted for this binding.",
                failure_class="user_error",
                status_code=status.HTTP_403_FORBIDDEN,
                code=CODE_OPERATION_DENIED,
            )

        # Fail-closed outbound secret scan of the operator-authored approval
        # response text before any provider forward, on the same contract as the
        # message path (brief §1: elicitation/approval response text is a
        # supported text-bearing native surface).
        elicitation_scan_evidence = _enforce_native_outbound_scan(
            surface=NativeScanSurface.ELICITATION_RESPONSE,
            body=body,
            idempotency_key=_facade_idempotency_key(request),
            chat_binding_id=chat_binding_id,
            user=user,
            operation="resolve_elicitation",
        )

        # Revalidate the binding/session state at the mutation handoff so a
        # revoked policy or replaced session cannot be resolved with stale
        # authority (stale/replayed resolutions are also rejected upstream by
        # the provider's pending-elicitation check).
        fresh_row, fresh_provider, fresh_capabilities = (
            await _revalidate_binding_before_mutation(
                store=store,
                chat_binding_id=chat_binding_id,
                expected_provider_session_id=provider_session_id,
                expected_authority_digest=capability_set.authority_digest,
                user=user,
                **request_preconditions,
            )
        )
        if not fresh_capabilities.get(CAP_RESOLVE_ELICITATION, False):
            _audit_facade(
                outcome="denied",
                operation="resolve_elicitation",
                chat_binding_id=chat_binding_id,
                user=user,
                reason="capability_revoked",
            )
            raise WorkflowChatFacadeError(
                "Approval resolution is not permitted for this binding.",
                failure_class="user_error",
                status_code=status.HTTP_403_FORBIDDEN,
                code=CODE_OPERATION_DENIED,
            )
        elicitation_key = _facade_idempotency_key(request) or f"mm-{uuid4().hex}"
        request_time = datetime.now(tz=UTC).isoformat()
        claimed = await _claim_facade_message(
            store=store,
            row=fresh_row,
            event_type="resolve_elicitation",
            turn_source=TurnSource.APPROVAL_RESPONSE,
            actor=workflow_chat_actor(user),
            operator_admission=user if isinstance(user, OperatorAdmission) else None,
            idempotency_key=elicitation_key,
            payload_digest=elicitation_scan_evidence.payload_digest,
            scan_evidence=elicitation_scan_evidence,
            request_time=request_time,
            request_preconditions=request_preconditions,
        )
        if not claimed:
            prior = await store.get_lifecycle_event_metadata(
                fresh_row.idempotency_key,
                event_identity=(
                    "workflow-chat-control:resolve_elicitation:posted:"
                    f"{elicitation_key}"
                ),
            )
            if isinstance(prior, dict) and "normalizedResult" in prior:
                return prior["normalizedResult"]
            raise WorkflowChatFacadeError(
                "The prior request is still pending or its delivery is unknown.",
                failure_class="system_error",
                status_code=status.HTTP_409_CONFLICT,
                code=CODE_SESSION_NOT_READY,
            )
        dispatch_time = datetime.now(tz=UTC).isoformat()
        try:
            result = await facade.resolve_elicitation(
                session_id=fresh_provider,
                elicitation_id=params["elicitation_id"],
                payload=body or {},
            )
        except Exception:
            await _record_facade_mutation_audit(
                store=store,
                row=fresh_row,
                control_type="resolve_elicitation",
                outcome="delivery_unknown",
                actor=workflow_chat_actor(user),
                idempotency_key=elicitation_key,
                scan_evidence=elicitation_scan_evidence,
                request_time=request_time,
                dispatch_time=dispatch_time,
                request_preconditions=request_preconditions,
            )
            raise
        await _record_facade_mutation_audit(
            store=store,
            row=fresh_row,
            control_type="resolve_elicitation",
            outcome="posted",
            actor=workflow_chat_actor(user),
            idempotency_key=elicitation_key,
            scan_evidence=elicitation_scan_evidence,
            upstream_result=result,
            request_time=request_time,
            dispatch_time=dispatch_time,
            request_preconditions=request_preconditions,
        )
        _audit_facade(
            outcome="mutation",
            operation="resolve_elicitation",
            chat_binding_id=chat_binding_id,
            user=user,
        )
        return _virtualize_facade_payload(
            result,
            provider_session_id=fresh_provider,
            chat_binding_id=chat_binding_id,
        )

    # 12. Read-only resource indexes and content.
    resource_value = params.get("res_path") or params.get("file_id")
    _validate_native_resource_path(resource_value)
    result = await facade.get_resource(
        operation.name, provider_session_id, resource_value
    )
    if operation.binary and isinstance(result, bytes):
        media_type = (
            "text/x-diff"
            if operation.name == "workspace_diff"
            else "application/octet-stream"
        )
        return Response(content=result, media_type=media_type)
    return _virtualize_facade_payload(
        result,
        provider_session_id=provider_session_id,
        chat_binding_id=chat_binding_id,
    )


def _strict_query_cursor(value: Any, field: str) -> int | None:
    """Parse a stream ``cursor``/``since`` query value, or fail closed.

    A missing value returns ``None``. Unlike a silently-coerced cursor, a
    nonnumeric or negative value is rejected with the stable malformed-cursor
    error rather than resuming the stream from zero and replaying the entire
    retained journal, which would duplicate already-rendered transcript events.
    """

    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = int(text)
    except ValueError as exc:
        raise WorkflowChatFacadeError(
            f"The {field} cursor is invalid.",
            failure_class="user_error",
            status_code=status.HTTP_400_BAD_REQUEST,
            code=CODE_MALFORMED_PAYLOAD,
        ) from exc
    if parsed < 0:
        raise WorkflowChatFacadeError(
            f"The {field} cursor is invalid.",
            failure_class="user_error",
            status_code=status.HTTP_400_BAD_REQUEST,
            code=CODE_MALFORMED_PAYLOAD,
        )
    return parsed


# ---------------------------------------------------------------------------
# Binding-scoped Workflow Chat WebSocket facade (MoonLadderStudios/MoonMind#3635)
#
# The native Omnigent UI also drives live surfaces over WebSocket: session
# control/event channels, terminal/PTY streams, execution logs, browser panes,
# sub-agent/task trees, and reconnect/wake flows. Leaving any of them pointed at
# the upstream server would bypass the scoped HTTP facade, so every WebSocket
# connection *and every reconnect* independently authenticates the caller,
# resolves the durable binding, authorizes against the bound Workflow Execution,
# rejects caller-supplied identity, recomputes capabilities from trusted state,
# validates the requested transport against the versioned native-UI
# compatibility map, and negotiates only an allowlisted subprotocol — all
# *before* the socket is accepted. A successful earlier HTTP bootstrap never
# authorizes a later WebSocket (this handler reauthorizes from scratch).
#
# The pinned compatibility profile supplies the exact reviewed upstream paths.
# Unknown or changed transports remain absent from that map and fail closed;
# reviewed transports are identity-virtualized and relayed with bounded,
# renewable authority.
# ---------------------------------------------------------------------------

# Application-defined WebSocket close codes (4000-4999 private range), mirroring
# the host/runner tunnel convention above. The close ``reason`` carries the
# stable, non-enumerating diagnostic code.
WS_CLOSE_BINDING_UNKNOWN = 4404
WS_CLOSE_CAPABILITY_DENIED = 4403
WS_CLOSE_IDENTITY_SUBSTITUTION = 4403
WS_CLOSE_READ_ONLY = 4410
WS_CLOSE_SESSION_NOT_READY = 4409
WS_CLOSE_SUBPROTOCOL_REJECTED = 4406
WS_CLOSE_TRANSPORT_UNSUPPORTED = 4400
WS_CLOSE_COMPAT_REVIEW = 4451
WS_CLOSE_UPSTREAM_UNAVAILABLE = 1013
WS_CLOSE_LIMIT_EXCEEDED = 1009

# Omnigent refuses the upgrade for a machine token on these native transports.
MACHINE_TOKEN_REFUSED_WEBSOCKETS = frozenset({"dictation_stream"})

_NATIVE_WS_MAX_MESSAGE_BYTES = 1 * 1024 * 1024
_NATIVE_WS_IDLE_SECONDS = 60.0
_NATIVE_WS_LIFETIME_SECONDS = 60.0 * 60.0
_NATIVE_WS_REAUTH_SECONDS = 2.0
_NATIVE_WS_MESSAGES_PER_MINUTE = 240


def _websocket_origin_allowed(websocket: WebSocket) -> bool:
    """Apply a same-origin check without trusting forwarded topology headers."""

    origin = str(websocket.headers.get("origin") or "").strip()
    if not origin:  # non-browser clients authenticate through the normal dependency
        return True
    try:
        from urllib.parse import urlsplit

        parsed = urlsplit(origin)
    except ValueError:
        return False
    host = str(websocket.headers.get("host") or "").strip().lower()
    return parsed.scheme in {"http", "https"} and parsed.netloc.lower() == host


def _upstream_ws_url(path: str) -> str:
    from urllib.parse import urlsplit, urlunsplit

    configured = urlsplit(resolved_server_url())
    scheme = "wss" if configured.scheme == "https" else "ws"
    return urlunsplit((scheme, configured.netloc, path, "", ""))


@asynccontextmanager
async def _authenticated_upstream(
    connect: Callable[[aiohttp.ClientSession], Any],
    *,
    headers: Mapping[str, str] | None = None,
) -> AsyncIterator[Any]:
    """Open one Omnigent exchange, replacing a refused machine token once.

    Omnigent answers an unknown caller with 401, or with 403 when it refuses a
    WebSocket upgrade, before it acts on the request.
    """

    credential = resolved_api_token()
    token = await bearer_token(credential)
    replaced = isinstance(credential, str)
    while True:
        sent = dict(headers or {})
        if token:
            sent["Authorization"] = f"Bearer {token}"
        async with AsyncExitStack() as stack:
            client = await stack.enter_async_context(aiohttp.ClientSession(headers=sent))
            try:
                upstream = await stack.enter_async_context(connect(client))
                refused = getattr(upstream, "status", None) == 401
            except aiohttp.WSServerHandshakeError as exc:
                if replaced or exc.status not in {401, 403}:
                    raise
                refused = True
                upstream = None
            if refused and not replaced:
                replaced = True
                token = await credential.replace(token)
                continue
            yield upstream
            return


async def _relay_native_websocket(
    *,
    browser: WebSocket,
    upstream_url: str,
    subprotocol: str | None,
    still_authorized: Any,
    revalidation_timeout: Any | None = None,
    browser_frame_filter: Any | None = None,
    upstream_frame_filter: Any | None = None,
    browser_frame_guard: Any | None = None,
    browser_frame_audit: Any | None = None,
    browser_read_only: bool = False,
) -> None:
    """Relay one reviewed native transport with bounded, renewable authority."""

    started = time.monotonic()
    recent_messages: list[float] = []
    try:
        async with _authenticated_upstream(
            lambda client: client.ws_connect(
                upstream_url,
                protocols=([subprotocol] if subprotocol else ()),
                max_msg_size=_NATIVE_WS_MAX_MESSAGE_BYTES,
                heartbeat=_NATIVE_WS_IDLE_SECONDS / 2,
                receive_timeout=None,
            ),
        ) as upstream:
            await browser.accept(subprotocol=subprotocol)

            async def browser_to_upstream() -> None:
                while True:
                    # Server-to-browser sockets can be healthy indefinitely
                    # without browser input. Lifetime and authority monitors,
                    # plus the upstream heartbeat, own bounded termination.
                    message = await browser.receive()
                    kind = message.get("type")
                    if kind == "websocket.disconnect":
                        await upstream.close()
                        return
                    if browser_read_only and (
                        message.get("text") is not None
                        or message.get("bytes") is not None
                    ):
                        # The facade owns terminal read-only enforcement;
                        # an upstream query flag is not an input boundary.
                        await browser.close(
                            code=WS_CLOSE_READ_ONLY,
                            reason=CODE_SESSION_READ_ONLY,
                        )
                        return
                    now = time.monotonic()
                    recent_messages[:] = [
                        t for t in recent_messages if now - t < 60
                    ]
                    if len(recent_messages) >= _NATIVE_WS_MESSAGES_PER_MINUTE:
                        await browser.close(
                            code=WS_CLOSE_LIMIT_EXCEEDED,
                            reason="omnigent_chat_ws_rate_limited",
                        )
                        return
                    recent_messages.append(now)
                    if message.get("text") is not None:
                        payload = str(message["text"])
                        if (
                            len(payload.encode("utf-8"))
                            > _NATIVE_WS_MAX_MESSAGE_BYTES
                        ):
                            raise ValueError("message too large")
                        if browser_frame_filter is not None:
                            payload = browser_frame_filter(payload)
                            if payload is None:
                                continue
                        receipt = None
                        if browser_frame_guard is not None:
                            payload, receipt = await browser_frame_guard(
                                payload, False
                            )
                        try:
                            await upstream.send_str(payload)
                        except Exception:
                            if (
                                browser_frame_audit is not None
                                and receipt is not None
                            ):
                                await browser_frame_audit(
                                    receipt, "delivery_unknown"
                                )
                            raise
                        if browser_frame_audit is not None and receipt is not None:
                            await browser_frame_audit(receipt, "posted")
                    elif message.get("bytes") is not None:
                        payload = bytes(message["bytes"])
                        if len(payload) > _NATIVE_WS_MAX_MESSAGE_BYTES:
                            raise ValueError("message too large")
                        receipt = None
                        if browser_frame_guard is not None:
                            payload, receipt = await browser_frame_guard(
                                payload, True
                            )
                        try:
                            await upstream.send_bytes(payload)
                        except Exception:
                            if (
                                browser_frame_audit is not None
                                and receipt is not None
                            ):
                                await browser_frame_audit(
                                    receipt, "delivery_unknown"
                                )
                            raise
                        if browser_frame_audit is not None and receipt is not None:
                            await browser_frame_audit(receipt, "posted")

            async def upstream_to_browser() -> None:
                async for message in upstream:
                    if message.type == aiohttp.WSMsgType.TEXT:
                        payload = message.data
                        if upstream_frame_filter is not None:
                            payload = upstream_frame_filter(payload)
                            if payload is None:
                                continue
                        await browser.send_text(payload)
                    elif message.type == aiohttp.WSMsgType.BINARY:
                        await browser.send_bytes(message.data)
                    elif message.type in {
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.ERROR,
                    }:
                        return

            async def authority_monitor() -> None:
                while True:
                    try:
                        timeout = (
                            revalidation_timeout(_NATIVE_WS_REAUTH_SECONDS)
                            if revalidation_timeout is not None
                            else _NATIVE_WS_REAUTH_SECONDS
                        )
                    except HTTPException:
                        await browser.close(
                            code=WS_CLOSE_CAPABILITY_DENIED,
                            reason=CODE_OPERATION_DENIED,
                        )
                        await upstream.close()
                        return
                    await asyncio.sleep(timeout)
                    if time.monotonic() - started >= _NATIVE_WS_LIFETIME_SECONDS:
                        await browser.close(
                            code=1000, reason="omnigent_chat_ws_lifetime"
                        )
                        return
                    if not await still_authorized():
                        await browser.close(
                            code=WS_CLOSE_CAPABILITY_DENIED,
                            reason=CODE_OPERATION_DENIED,
                        )
                        await upstream.close()
                        return

            tasks = [
                asyncio.create_task(browser_to_upstream()),
                asyncio.create_task(upstream_to_browser()),
                asyncio.create_task(authority_monitor()),
            ]
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                task.result()
            if not upstream.closed:
                await upstream.close()
            try:
                await browser.close(code=1000)
            except RuntimeError:
                # Another relay task may already have closed the browser;
                # closing a WebSocket is intentionally idempotent here.
                return
    except (aiohttp.ClientError, httpx.HTTPError, asyncio.TimeoutError):
        await browser.close(
            code=WS_CLOSE_UPSTREAM_UNAVAILABLE,
            reason="omnigent_chat_upstream_unavailable",
        )
    except PermissionError:
        await browser.close(
            code=WS_CLOSE_IDENTITY_SUBSTITUTION,
            reason=CODE_SESSION_SUBSTITUTION,
        )
    except HTTPException:
        await browser.close(
            code=WS_CLOSE_CAPABILITY_DENIED,
            reason=CODE_OPERATION_DENIED,
        )
    except WorkflowChatFacadeError as exc:
        await browser.close(
            code=WS_CLOSE_CAPABILITY_DENIED,
            reason=exc.code,
        )
    except ValueError:
        await browser.close(
            code=WS_CLOSE_LIMIT_EXCEEDED,
            reason="omnigent_chat_ws_message_too_large",
        )
    except WebSocketDisconnect:
        # A browser disconnect is normal terminal evidence for this bounded
        # relay; no payload or terminal input is logged.
        return


def _facade_reconnect_state(row: Any) -> str:
    """Return a truthful native reconnect/liveness state (OB §17, brief §5).

    The browser never selects a host, runner, endpoint, profile, or credential
    generation; the state is derived only from the durable binding so the native
    UI can distinguish a still-starting session from a terminal one and from one
    that has no live provider session to reconnect to.
    """

    status_value = str(getattr(row, "status", "") or "").strip().lower()
    metadata = getattr(row, "metadata_", None)
    metadata = metadata if isinstance(metadata, dict) else {}
    if is_read_only(status_value):
        return "terminal"
    if metadata.get("compatibilityUnsupported") is True:
        return "unsupported"
    if metadata.get("localStranded") is True:
        return "local-stranded"
    if metadata.get("hostOnline") is False:
        return "wakeable" if metadata.get("hostWakeable") is True else "host-offline"
    if not str(getattr(row, "omnigent_session_id", "") or "").strip():
        return "starting"
    return "available"


def _filter_session_updates_watch_frame(
    payload: str, *, chat_binding_id: str, provider_session_id: str
) -> str:
    """Validate and virtualize the client-authored updates watch set."""

    try:
        frame = json.loads(payload)
    except (json.JSONDecodeError, TypeError) as exc:
        raise PermissionError("invalid session updates frame") from exc
    if not isinstance(frame, dict) or frame.get("type") != "watch":
        raise PermissionError("unrecognized session updates frame")
    session_ids = frame.get("session_ids")
    if not isinstance(session_ids, list) or any(
        item != chat_binding_id for item in session_ids
    ):
        raise PermissionError("session updates identity substitution")
    frame["session_ids"] = [provider_session_id] if session_ids else []
    return json.dumps(frame, separators=(",", ":"))


def _virtualize_session_updates_frame(
    payload: str, *, chat_binding_id: str, provider_session_id: str
) -> str | None:
    """Virtualize provider identity in an updates frame; drop malformed data."""

    try:
        frame = json.loads(payload)
    except (json.JSONDecodeError, TypeError):
        return None
    virtualized = _virtualize_facade_payload(
        frame,
        provider_session_id=provider_session_id,
        chat_binding_id=chat_binding_id,
    )
    return json.dumps(virtualized, separators=(",", ":"))


async def workflow_chat_binding_facade_ws(
    websocket: WebSocket,
    chat_binding_id: str,
    omnigent_path: str,
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_workflow_chat_access),
    service: Any = Depends(_get_execution_service),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store),
) -> None:
    """Authenticate, authorize, and validate a native-UI WebSocket before upgrade.

    Fails closed with a specific, non-enumerating close code for every rejection
    path; recognized-but-unreviewed transports are closed with the compatibility
    diagnostic instead of being proxied. The socket is only ever accepted after
    the full per-connection authorization succeeds.
    """

    journal_match = match_facade_operation("WEBSOCKET", omnigent_path)
    if journal_match is not None:
        await _stream_workflow_chat_events_websocket(
            websocket=websocket,
            chat_binding_id=chat_binding_id,
            match=journal_match,
            user=user,
            service=service,
            store=store,
        )
        return

    match = classify_native_ui_websocket(omnigent_path)
    operation = match.route.name if match else "unknown"

    # 1. Authenticate (dependency) + resolve/authorize the durable binding. An
    #    unknown binding and an unauthorized caller collapse to one close code so
    #    the browser cannot enumerate which bindings exist.
    try:
        row = await _resolve_and_authorize_chat_binding(
            chat_binding_id=chat_binding_id,
            operation=operation,
            user=user,
            service=service,
            store=store,
        )
    except (WorkflowChatFacadeError, OmnigentBridgeError, HTTPException):
        await websocket.close(
            code=WS_CLOSE_BINDING_UNKNOWN, reason=CODE_BINDING_UNKNOWN
        )
        return

    # 2. Reject any caller-supplied server-owned identity in the path or query
    #    (the only session id the browser may name is the bound chatBindingId).
    try:
        assert_no_identity_substitution(
            chat_binding_id=chat_binding_id,
            path_session_id=(match.params.get("session_id") if match else None),
            query=_identity_query_values(websocket.query_params),
            headers=websocket.headers,
        )
    except WorkflowChatFacadeError as exc:
        _audit_facade(
            outcome="denied",
            operation=operation,
            chat_binding_id=chat_binding_id,
            user=user,
            reason="identity_substitution",
        )
        await websocket.close(code=WS_CLOSE_IDENTITY_SUBSTITUTION, reason=exc.code)
        return

    # 3. Unknown transport class fails closed with a compatibility diagnostic;
    #    it is never generically proxied (issue §1, acceptance criterion 8).
    if match is None:
        _audit_facade(
            outcome="denied",
            operation="unknown",
            chat_binding_id=chat_binding_id,
            user=user,
            reason="transport_unsupported",
        )
        await websocket.close(
            code=WS_CLOSE_TRANSPORT_UNSUPPORTED, reason=CODE_TRANSPORT_UNSUPPORTED
        )
        return
    route = match.route
    try:
        _validate_native_match_paths(match)
    except WorkflowChatFacadeError:
        await websocket.close(
            code=WS_CLOSE_CAPABILITY_DENIED, reason=CODE_OPERATION_DENIED
        )
        return

    if config.host_protocol_mode != HOST_PROTOCOL_MODE_PROXY:
        await websocket.close(
            code=WS_CLOSE_TRANSPORT_UNSUPPORTED,
            reason="omnigent_bridge_mode_unsupported",
        )
        return

    if route.disposition != DISPOSITION_SERVED:
        await websocket.close(
            code=WS_CLOSE_COMPAT_REVIEW, reason=CODE_COMPAT_REVIEW_REQUIRED
        )
        return

    if route.name in MACHINE_TOKEN_REFUSED_WEBSOCKETS and resolved_machine_principal():
        _audit_facade(
            outcome="denied",
            operation=operation,
            chat_binding_id=chat_binding_id,
            user=user,
            reason="machine_token_unsupported",
        )
        await websocket.close(
            code=WS_CLOSE_TRANSPORT_UNSUPPORTED, reason=CODE_TRANSPORT_UNSUPPORTED
        )
        return

    if not _websocket_origin_allowed(websocket):
        _audit_facade(
            outcome="denied",
            operation=operation,
            chat_binding_id=chat_binding_id,
            user=user,
            reason="origin_rejected",
        )
        await websocket.close(
            code=WS_CLOSE_CAPABILITY_DENIED,
            reason="omnigent_chat_ws_origin_rejected",
        )
        return

    # 4. A terminal/revoked binding cannot open a new live transport; close it
    #    rather than letting a WebSocket outlive terminal authority (criterion 10).
    session_status = str(getattr(row, "status", "") or "")
    if is_read_only(session_status):
        await websocket.close(code=WS_CLOSE_READ_ONLY, reason=CODE_SESSION_READ_ONLY)
        return

    # 5. Capability gate from recomputed trusted state intersected with policy.
    #    Terminal create/attach/input/resize/close and browser-pane control
    #    require capabilities the facade never grants, so a read-only viewer or a
    #    nonowner is denied here before the transport is opened (criteria 4, 5).
    capabilities = (await _effective_capabilities(row, user)).capabilities
    terminal_read_only = (
        operation == "terminal_attach"
        and str(websocket.query_params.get("read_only") or "").lower() == "true"
    )
    required_capabilities = (route.capability,) if route.capability else ()
    if operation == "terminal_attach":
        required_capabilities = (
            ("viewTerminal",)
            if terminal_read_only
            else ("attachTerminal", "writeTerminal")
        )
    if any(
        not capabilities.get(capability, False) for capability in required_capabilities
    ):
        _audit_facade(
            outcome="denied",
            operation=operation,
            chat_binding_id=chat_binding_id,
            user=user,
            reason="capability_denied",
        )
        await websocket.close(
            code=WS_CLOSE_CAPABILITY_DENIED, reason=CODE_OPERATION_DENIED
        )
        return

    # 6. Negotiate only an allowlisted subprotocol before upgrade.
    offered = [
        part.strip()
        for part in str(websocket.headers.get("sec-websocket-protocol") or "").split(
            ","
        )
        if part.strip()
    ]
    try:
        selected_subprotocol = negotiate_ws_subprotocol(offered, route=route)
    except NativeUiCompatibilityError:
        _audit_facade(
            outcome="denied",
            operation=operation,
            chat_binding_id=chat_binding_id,
            user=user,
            reason="subprotocol_rejected",
        )
        await websocket.close(
            code=WS_CLOSE_SUBPROTOCOL_REJECTED, reason=CODE_WS_SUBPROTOCOL_REJECTED
        )
        return

    # 7. A live provider session must exist before any live transport (the
    #    reconnect probe is exempt: it truthfully reports a still-starting state).
    provider_session_id = str(getattr(row, "omnigent_session_id", "") or "").strip()
    if not provider_session_id and route.operation_class != "reconnect":
        await websocket.close(
            code=WS_CLOSE_SESSION_NOT_READY, reason=CODE_SESSION_NOT_READY
        )
        return

    if not provider_session_id:
        await websocket.accept(subprotocol=selected_subprotocol)
        await websocket.send_json({"state": _facade_reconnect_state(row)})
        await websocket.close(code=1000)
        return

    # 8. Replace the browser-visible binding alias with the server-owned provider
    #    identity and relay through MoonMind. Browser headers, credentials, and
    #    query parameters are never forwarded upstream.
    upstream_path = upstream_websocket_path(match, provider_session_id)
    browser_frame_filter = None
    upstream_frame_filter = None
    if operation == "ws_session_updates":

        def browser_frame_filter(payload: str) -> str:
            return _filter_session_updates_watch_frame(
                payload,
                chat_binding_id=chat_binding_id,
                provider_session_id=provider_session_id,
            )

        def upstream_frame_filter(payload: str) -> str | None:
            return _virtualize_session_updates_frame(
                payload,
                chat_binding_id=chat_binding_id,
                provider_session_id=provider_session_id,
            )

    if operation == "terminal_attach":
        from urllib.parse import urlencode

        query = {"read_only": "true" if terminal_read_only else "false"}
        transport = str(websocket.query_params.get("transport") or "").strip()
        if transport:
            if transport not in {"control", "pty"}:
                await websocket.close(
                    code=WS_CLOSE_CAPABILITY_DENIED,
                    reason=CODE_OPERATION_DENIED,
                )
                return
            query["transport"] = transport
        # Stock UI attaches while its terminal create request is in flight.
        # Forward only the bounded wait hint, never arbitrary browser query data.
        if str(websocket.query_params.get("await_launch") or "").lower() == "true":
            query["await_launch"] = "true"
        upstream_path += "?" + urlencode(query)

    async def still_authorized() -> bool:
        try:
            await revalidate_workflow_chat_access(websocket, user)
            refreshed = await _resolve_and_authorize_chat_binding(
                chat_binding_id=chat_binding_id,
                operation=operation,
                user=user,
                service=service,
                store=store,
            )
        except (WorkflowChatFacadeError, OmnigentBridgeError, HTTPException):
            return False
        if is_read_only(str(getattr(refreshed, "status", "") or "")):
            return False
        if (
            str(getattr(refreshed, "omnigent_session_id", "") or "").strip()
            != provider_session_id
        ):
            return False
        refreshed_capabilities = (
            await _effective_capabilities(refreshed, user)
        ).capabilities
        return all(
            refreshed_capabilities.get(capability, False)
            for capability in required_capabilities
        )

    browser_frame_guard = None
    browser_frame_audit = None
    if route.mutation:

        async def browser_frame_guard(
            payload: str | bytes, is_binary: bool
        ) -> tuple[str | bytes, dict[str, Any]]:
            await revalidate_workflow_chat_access(websocket, user)
            refreshed = await _resolve_and_authorize_chat_binding(
                chat_binding_id=chat_binding_id,
                operation=operation,
                user=user,
                service=service,
                store=store,
            )
            refreshed_capabilities = (
                await _effective_capabilities(refreshed, user)
            ).capabilities
            if (
                is_read_only(str(getattr(refreshed, "status", "") or ""))
                or str(getattr(refreshed, "omnigent_session_id", "") or "").strip()
                != provider_session_id
                or any(
                    not refreshed_capabilities.get(capability, False)
                    for capability in required_capabilities
                )
            ):
                raise WorkflowChatFacadeError(
                    "The WebSocket frame is no longer authorized.",
                    failure_class="user_error",
                    status_code=status.HTTP_403_FORBIDDEN,
                    code=CODE_OPERATION_DENIED,
                )
            scan_payload: Any = payload if is_binary else {"frame": payload}
            frame_key = f"ws-{uuid4().hex}"
            evidence = _enforce_native_outbound_scan(
                surface=NativeScanSurface.WEBSOCKET_FRAME,
                body=scan_payload,
                idempotency_key=frame_key,
                chat_binding_id=chat_binding_id,
                user=user,
                operation=f"{operation}:frame",
            )
            if canonical_payload_digest(scan_payload) != evidence.payload_digest:
                raise WorkflowChatFacadeError(
                    "The security scan required for this frame is unavailable.",
                    failure_class="system_error",
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    code=CODE_ENFORCEMENT_UNAVAILABLE,
                )
            request_time = datetime.now(tz=UTC).isoformat()
            claimed = await _claim_facade_message(
                store=store,
                row=refreshed,
                event_type=f"{operation}_frame",
                # The pinned WebSocket classes are terminal attach/input/resize,
                # dictation, and the session update stream. None of them submit
                # chat instruction text, so each frame is session-directed
                # steering in the closed #3707 vocabulary.
                turn_source=TurnSource.STEERING,
                actor=workflow_chat_actor(user),
                operator_admission=user if isinstance(user, OperatorAdmission) else None,
                idempotency_key=frame_key,
                payload_digest=evidence.payload_digest,
                scan_evidence=evidence,
                request_time=request_time,
            )
            if not claimed:
                raise WorkflowChatFacadeError(
                    "The WebSocket frame could not be durably claimed.",
                    failure_class="system_error",
                    status_code=status.HTTP_409_CONFLICT,
                    code=CODE_SESSION_NOT_READY,
                )
            return payload, {
                "row": refreshed,
                "key": frame_key,
                "evidence": evidence,
                "requestTime": request_time,
                "dispatchTime": datetime.now(tz=UTC).isoformat(),
            }

        async def browser_frame_audit(receipt: Mapping[str, Any], outcome: str) -> None:
            await _record_facade_mutation_audit(
                store=store,
                row=receipt["row"],
                control_type=f"{operation}_frame",
                outcome=outcome,
                actor=workflow_chat_actor(user),
                idempotency_key=str(receipt["key"]),
                scan_evidence=receipt["evidence"],
                upstream_result=({"accepted": True} if outcome == "posted" else None),
                request_time=str(receipt["requestTime"]),
                dispatch_time=str(receipt["dispatchTime"]),
            )

    _audit_facade(
        outcome="connected",
        operation=f"{operation}:{_facade_reconnect_state(row)}",
        chat_binding_id=chat_binding_id,
        user=user,
        reason="binding_scoped_websocket",
    )
    await _relay_native_websocket(
        browser=websocket,
        upstream_url=_upstream_ws_url(upstream_path),
        subprotocol=selected_subprotocol,
        still_authorized=still_authorized,
        revalidation_timeout=lambda maximum: workflow_chat_stream_timeout(
            websocket, user, maximum
        ),
        browser_frame_filter=browser_frame_filter,
        upstream_frame_filter=upstream_frame_filter,
        browser_frame_guard=browser_frame_guard,
        browser_frame_audit=browser_frame_audit,
        browser_read_only=terminal_read_only,
    )


async def _stream_workflow_chat_events_websocket(
    *,
    websocket: WebSocket,
    chat_binding_id: str,
    match: Any,
    user: OperatorAdmission,
    service: Any,
    store: OmnigentBridgeSessionStore,
) -> None:
    """Serve the durable binding journal over the scoped native WebSocket."""

    origin = str(websocket.headers.get("origin") or "").rstrip("/")
    host = str(websocket.headers.get("host") or "")
    if not host or origin not in {f"http://{host}", f"https://{host}"}:
        await websocket.close(code=4403, reason="omnigent_chat_origin_denied")
        return
    try:
        row = await _resolve_and_authorize_chat_binding(
            chat_binding_id=chat_binding_id,
            operation=match.operation.name,
            user=user,
            service=service,
            store=store,
        )
        assert_no_identity_substitution(
            chat_binding_id=chat_binding_id,
            path_session_id=match.params.get("session_id"),
            query=_identity_query_values(websocket.query_params),
            headers=websocket.headers,
        )
    except (WorkflowChatFacadeError, OmnigentBridgeError, HTTPException) as exc:
        await websocket.close(
            code=WS_CLOSE_BINDING_UNKNOWN,
            reason=getattr(exc, "code", CODE_BINDING_UNKNOWN),
        )
        return

    bridge_session_id = str(getattr(row, "bridge_session_id", "") or "")
    provider_session_id = str(getattr(row, "omnigent_session_id", "") or "")
    response_provider_session_id = _durable_provider_session_id(row)
    if not (await _effective_capabilities(row, user)).capabilities.get(
        "viewTranscript", False
    ):
        await websocket.close(
            code=WS_CLOSE_CAPABILITY_DENIED, reason=CODE_OPERATION_DENIED
        )
        return
    try:
        cursor = (
            _strict_query_cursor(websocket.query_params.get("cursor"), "cursor") or 0
        )
    except WorkflowChatFacadeError as exc:
        await websocket.close(code=WS_CLOSE_TRANSPORT_UNSUPPORTED, reason=exc.code)
        return

    await websocket.accept()
    polls_since_reauth = 0
    try:
        while True:
            poll_timeout = workflow_chat_stream_timeout(
                websocket, user, _BRIDGE_STREAM_POLL_SECONDS
            )
            polls_since_reauth += 1
            if polls_since_reauth >= _FACADE_STREAM_REAUTH_EVERY_POLLS:
                polls_since_reauth = 0
                await revalidate_workflow_chat_access(websocket, user)
                refreshed = await _resolve_and_authorize_chat_binding(
                    chat_binding_id=chat_binding_id,
                    operation=match.operation.name,
                    user=user,
                    service=service,
                    store=store,
                )
                if (
                    not (
                        await _effective_capabilities(refreshed, user)
                    ).capabilities.get("viewTranscript", False)
                    or str(getattr(refreshed, "bridge_session_id", "") or "")
                    != bridge_session_id
                    or str(getattr(refreshed, "omnigent_session_id", "") or "")
                    != provider_session_id
                ):
                    raise WorkflowChatFacadeError(
                        "Workflow Chat transcript authority is no longer valid.",
                        failure_class="user_error",
                        status_code=status.HTTP_403_FORBIDDEN,
                        code=CODE_OPERATION_DENIED,
                    )
            page = await store.list_event_page(
                bridge_session_id,
                after=cursor,
                limit=_BRIDGE_STREAM_PAGE_SIZE,
            )
            if (
                page.earliest_sequence is not None
                and cursor + 1 < page.earliest_sequence
            ):
                gap = BridgeRetentionGap(
                    requested_after=cursor,
                    earliest_available=page.earliest_sequence,
                )
                await websocket.send_json(
                    {
                        "type": "retention_gap",
                        "data": gap.model_dump(by_alias=True),
                    }
                )
                await websocket.close(code=1000)
                return
            for event in page.rows:
                cursor = event.sequence
                if not _event_is_chat_visible(event):
                    continue
                payload = _bridge_event_payload(event)
                for key in ("bridgeSessionId", "sessionId", "session_id"):
                    if key in payload:
                        payload[key] = chat_binding_id
                await websocket.send_json(
                    {
                        "type": "bridge_event",
                        "sequence": event.sequence,
                        "data": _virtualize_facade_payload(
                            payload,
                            provider_session_id=response_provider_session_id,
                            chat_binding_id=chat_binding_id,
                        ),
                    }
                )
            if (
                page.session_status in _BRIDGE_TERMINAL_STATUSES
                and cursor >= page.latest_sequence
                and not page.has_more
            ):
                confirmation = await store.list_event_page(
                    bridge_session_id, after=cursor, limit=1
                )
                if confirmation.rows or confirmation.latest_sequence > cursor:
                    continue
                envelope = _terminal_envelope(
                    await store.get_bridge_session(bridge_session_id)
                )
                if envelope is not None:
                    await websocket.send_json(
                        {"type": "terminal", "data": envelope.model_dump(by_alias=True)}
                    )
                    await websocket.close(code=1000)
                    return
            if page.has_more:
                continue
            try:
                await asyncio.wait_for(
                    websocket.receive_text(), timeout=poll_timeout
                )
            except asyncio.TimeoutError:
                continue
    except WebSocketDisconnect:
        return
    except WorkflowChatFacadeError as exc:
        await websocket.close(
            code=WS_CLOSE_CAPABILITY_DENIED,
            reason=exc.code,
        )
    except (OmnigentBridgeError, HTTPException):
        await websocket.close(
            code=WS_CLOSE_CAPABILITY_DENIED,
            reason=CODE_BINDING_UNKNOWN,
        )


workflow_chat_router.add_api_websocket_route(
    "/{chat_binding_id}/omnigent/{omnigent_path:path}",
    workflow_chat_binding_facade_ws,
)


__all__ = [
    "OMNIGENT_BRIDGE_MOUNT_PATH",
    "WORKFLOW_CHAT_BINDINGS_MOUNT_PATH",
    "router",
    "workflow_chat_router",
]
