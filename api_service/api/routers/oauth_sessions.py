import asyncio
import codecs
import json
import logging
import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from moonmind.provider_profiles.volume_mounts import credential_volume_mount

from api_service.api.schemas_oauth_sessions import (
    CreateOAuthSessionRequest,
    OAuthTerminalAttachResponse,
    OAuthSessionResponse,
    ProviderProfileSummary,
)
from api_service.auth_providers import get_instance_access
from api_service.db.base import get_async_session, get_async_session_context
from api_service.temporal_client import get_temporal_client_adapter
from api_service.services.provider_profile_service import (
    apply_oauth_connected_state,
    apply_oauth_validation_failure,
    get_first_party_oauth_profile,
    normalize_runtime_default_profile,
    owned_credential_volume,
    sync_provider_profile_manager,
)
from api_service.db.models import (
    ManagedAgentOAuthSession,
    OAuthSessionStatus,
    ManagedAgentProviderProfile,
    ProviderCredentialSource,
    ProviderProfileAuthMethod,
    ProviderProfileAuthState,
    RuntimeMaterializationMode,
    ManagedAgentRateLimitPolicy,
)
from moonmind.schemas.agent_runtime_models import validate_codex_oauth_profile_refs
from moonmind.provider_profiles.oauth_policy import (
    effective_oauth_capacity_for_finalization,
)
from moonmind.security.resource_owner import (
    OPERATOR_OWNER_ID,
    admitted_owner_id,
    recorded_owner_id,
)
from moonmind.utils.logging import redact_sensitive_text
from moonmind.workflows.temporal.client import TemporalClientAdapter
from moonmind.workflows.temporal.runtime.providers.registry import get_provider_default
from moonmind.workflows.temporal.runtime.terminal_bridge import (
    TerminalBridgeConnection,
    TerminalBridgeFrameError,
    attach_login_pty,
    create_docker_exec_pty_adapter,
)

router = APIRouter(prefix="/oauth-sessions", tags=["oauth-sessions"])
logger = logging.getLogger(__name__)
_ACTIVE_SESSION_STATUSES = (
    OAuthSessionStatus.PENDING,
    OAuthSessionStatus.STARTING,
    OAuthSessionStatus.BRIDGE_READY,
    OAuthSessionStatus.AWAITING_USER,
    OAuthSessionStatus.VERIFYING,
    OAuthSessionStatus.REGISTERING_PROFILE,
)
_STALE_ACTIVE_SESSION_MINUTES = 45
_TERMINAL_ATTACH_STATUSES = (
    OAuthSessionStatus.BRIDGE_READY,
    OAuthSessionStatus.AWAITING_USER,
    OAuthSessionStatus.VERIFYING,
)
_FINALIZE_SUPERSEDING_STATUSES = (
    OAuthSessionStatus.PENDING,
    OAuthSessionStatus.STARTING,
    OAuthSessionStatus.BRIDGE_READY,
    OAuthSessionStatus.AWAITING_USER,
    OAuthSessionStatus.VERIFYING,
    OAuthSessionStatus.REGISTERING_PROFILE,
    OAuthSessionStatus.SUCCEEDED,
)
_SUPPORTED_SESSION_TRANSPORTS = {"none", "moonmind_pty_ws", "tmate"}
_oauth_terminal_pty_adapter_factory = create_docker_exec_pty_adapter


def _make_terminal_output_sender(websocket: WebSocket):
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    async def _send_terminal_output(chunk: bytes) -> None:
        text = decoder.decode(chunk)
        if text:
            await websocket.send_text(text)

    return _send_terminal_output


def _resolve_session_transport(runtime_id: str, requested_transport: str | None) -> str:
    default_transport = _oauth_default(runtime_id, "session_transport") or "none"
    raw_transport = (
        requested_transport if requested_transport is not None else default_transport
    )
    session_transport = str(raw_transport).strip() or "none"
    if session_transport not in _SUPPORTED_SESSION_TRANSPORTS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "Unsupported OAuth session transport. "
                "Expected one of: moonmind_pty_ws, none, tmate."
            ),
        )
    return session_transport


async def _close_for_pty_io_error(
    websocket: WebSocket,
) -> tuple[bool, str]:
    logger.info("OAuth terminal PTY disconnected during websocket I/O", exc_info=True)
    await websocket.send_json(
        {"type": "error", "detail": "OAuth terminal PTY disconnected."}
    )
    await websocket.close(code=1011)
    return True, "pty_disconnected"


async def _handle_oauth_terminal_ws_message(
    message,
    *,
    bridge: TerminalBridgeConnection,
    pty_adapter,
    websocket: WebSocket,
) -> tuple[bool, str | None]:
    if message.get("type") == "websocket.disconnect":
        return True, "client_disconnected"
    if message.get("bytes") is not None:
        data = message["bytes"] or b""
        try:
            await pty_adapter.write_bytes(data)
        except OSError:
            return await _close_for_pty_io_error(websocket)
        bridge.input_event_count += 1
        await websocket.send_json({"type": "input_ack", "bytes": len(data)})
        return False, None
    text = message.get("text")
    if text is None:
        await websocket.send_json(
            {"type": "error", "detail": "Frame must be text, bytes, or JSON"}
        )
        await websocket.close(code=4400)
        return True, "invalid_frame_format"
    try:
        frame = json.loads(text)
    except json.JSONDecodeError:
        data = text.encode("utf-8")
        try:
            await pty_adapter.write_bytes(data)
        except OSError:
            return await _close_for_pty_io_error(websocket)
        bridge.input_event_count += 1
        await websocket.send_json({"type": "input_ack", "bytes": len(data)})
        return False, None
    if not isinstance(frame, dict):
        await websocket.send_json(
            {"type": "error", "detail": "Frame must be a JSON object"}
        )
        await websocket.close(code=4400)
        return True, "invalid_frame_format"
    try:
        response = await bridge.handle_frame_for_pty(frame, pty_adapter)
    except TerminalBridgeFrameError as exc:
        await websocket.send_json({"type": "error", "detail": str(exc)})
        await websocket.close(code=4400)
        return True, str(exc)
    except OSError:
        return await _close_for_pty_io_error(websocket)
    await websocket.send_json(response)
    if response.get("type") == "close_ack":
        await websocket.close(code=1000)
        return True, "client_closed"
    return False, None


async def _persist_oauth_terminal_close_metadata(
    session_id: str,
    *,
    close_reason: str,
    bridge: TerminalBridgeConnection | None,
) -> None:
    async with get_async_session_context() as db:
        result = await db.execute(
            select(ManagedAgentOAuthSession).where(
                ManagedAgentOAuthSession.session_id == session_id
            )
        )
        session_obj = result.scalars().first()
        if session_obj:
            metadata = dict(session_obj.metadata_json or {})
            metadata["terminal_close_reason"] = close_reason
            metadata["terminal_disconnected_at"] = _utcnow().isoformat()
            if bridge is not None:
                metadata.update(bridge.safe_metadata())
            session_obj.metadata_json = metadata
            session_obj.disconnected_at = _utcnow()
            await db.commit()


def _hash_attach_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _oauth_session_is_expired(session: ManagedAgentOAuthSession) -> bool:
    return (
        session.expires_at is not None
        and _as_aware_utc(session.expires_at) <= _utcnow()
    )


def _oauth_terminal_is_connected(session: ManagedAgentOAuthSession) -> bool:
    if session.connected_at is None:
        return False
    if session.disconnected_at is None:
        return True
    return _as_aware_utc(session.connected_at) > _as_aware_utc(session.disconnected_at)


def _oauth_default(runtime_id: str, key: str) -> str | None:
    return get_provider_default(runtime_id, key)


def _provider_profile_summary(
    profile: ManagedAgentProviderProfile | None,
) -> ProviderProfileSummary | None:
    if profile is None:
        return None
    return ProviderProfileSummary(
        profile_id=profile.profile_id,
        runtime_id=profile.runtime_id,
        provider_id=profile.provider_id,
        provider_label=profile.provider_label,
        credential_source=profile.credential_source.value,
        runtime_materialization_mode=profile.runtime_materialization_mode.value,
        account_label=profile.account_label,
        enabled=profile.enabled,
        is_default=profile.is_default,
        rate_limit_policy=profile.rate_limit_policy.value,
    )


def _oauth_session_response(
    session: ManagedAgentOAuthSession,
    *,
    profile: ManagedAgentProviderProfile | None = None,
) -> OAuthSessionResponse:
    return OAuthSessionResponse(
        session_id=session.session_id,
        runtime_id=session.runtime_id,
        profile_id=session.profile_id,
        status=session.status,
        expires_at=session.expires_at,
        terminal_session_id=session.terminal_session_id,
        terminal_bridge_id=session.terminal_bridge_id,
        session_transport=session.session_transport,
        failure_reason=redact_sensitive_text(session.failure_reason),
        created_at=session.created_at,
        profile_summary=_provider_profile_summary(profile),
    )


async def _get_profile_for_session(
    db: AsyncSession,
    session: ManagedAgentOAuthSession,
    *,
    current_user: Any = None,
) -> ManagedAgentProviderProfile | None:
    """The session's profile, when the caller owns it."""

    if not session.profile_id:
        return None
    result = await db.execute(
        select(ManagedAgentProviderProfile).where(
            ManagedAgentProviderProfile.profile_id == session.profile_id,
            ManagedAgentProviderProfile.owner_id == admitted_owner_id(current_user),
        )
    )
    return result.scalars().first()


async def _owned_session(
    db: AsyncSession,
    session_id: str,
    user: Any,
) -> ManagedAgentOAuthSession:
    """Load a sign-in session of the caller's; another owner's reads as missing.

    A session belongs to its profile's owner. Only the operator starts one
    before its profile exists, and a session that outlives its profile keeps
    the owner it was started for.
    """

    result = await db.execute(
        select(ManagedAgentOAuthSession).where(
            ManagedAgentOAuthSession.session_id == session_id
        )
    )
    session = result.scalars().first()
    if session is not None:
        profile_owner = await db.scalar(
            select(ManagedAgentProviderProfile.owner_id).where(
                ManagedAgentProviderProfile.profile_id == session.profile_id
            )
        )
        recorded = profile_owner or (session.metadata_json or {}).get("owner_id")
        if recorded_owner_id(recorded) == admitted_owner_id(user):
            return session
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="Session not found"
    )


async def _oauth_session_is_superseded(
    db: AsyncSession,
    session: ManagedAgentOAuthSession,
) -> bool:
    # Single-user (#4349): supersession is per-profile credential state,
    # not per-requester identity.
    if not session.profile_id or not session.created_at:
        return False
    result = await db.execute(
        select(ManagedAgentOAuthSession.session_id).where(
            ManagedAgentOAuthSession.session_id != session.session_id,
            ManagedAgentOAuthSession.profile_id == session.profile_id,
            ManagedAgentOAuthSession.created_at > session.created_at,
            ManagedAgentOAuthSession.status.in_(_FINALIZE_SUPERSEDING_STATUSES),
        )
    )
    return result.first() is not None


async def _expire_stale_active_sessions(db: AsyncSession, *, profile_id: str) -> None:
    """Expire stale non-terminal sessions so ghost rows don't block new starts."""
    cutoff = datetime.now(timezone.utc) - timedelta(
        minutes=_STALE_ACTIVE_SESSION_MINUTES
    )
    result = await db.execute(
        select(ManagedAgentOAuthSession).where(
            ManagedAgentOAuthSession.profile_id == profile_id,
            ManagedAgentOAuthSession.status.in_(_ACTIVE_SESSION_STATUSES),
            ManagedAgentOAuthSession.created_at < cutoff,
        )
    )
    stale_sessions = result.scalars().all()
    if not stale_sessions:
        return

    completed_at = datetime.now(timezone.utc)
    for stale_session in stale_sessions:
        stale_session.status = OAuthSessionStatus.EXPIRED
        stale_session.completed_at = completed_at
        if not stale_session.failure_reason:
            stale_session.failure_reason = (
                "Session expired before new start: stale active session"
            )
    await db.commit()


@router.post(
    "", response_model=OAuthSessionResponse, status_code=status.HTTP_201_CREATED
)
async def create_oauth_session(
    request: CreateOAuthSessionRequest,
    response: Response,
    db: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
    temporal: TemporalClientAdapter = Depends(get_temporal_client_adapter),
):
    owner_id = admitted_owner_id(current_user)
    profile_result = await db.execute(
        select(ManagedAgentProviderProfile).where(
            ManagedAgentProviderProfile.profile_id == request.profile_id
        )
    )
    existing_profile = profile_result.scalars().first()
    # Only the operator signs in before the profile exists: anyone else's
    # sign-in is owned through a profile they created first.
    if (
        recorded_owner_id(existing_profile.owner_id) != owner_id
        if existing_profile is not None
        else owner_id != OPERATOR_OWNER_ID
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Profile not found"
        )
    default_volume_ref = _oauth_default(request.runtime_id, "volume_ref")
    volume_ref = await owned_credential_volume(
        db,
        owner_id=owner_id,
        runtime_id=request.runtime_id,
        profile_id=request.profile_id,
        requested=request.volume_ref,
        default=default_volume_ref,
    )
    if volume_ref is None and (request.volume_ref or default_volume_ref):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Credential volume not found",
        )
    volume_mount_path = request.volume_mount_path or _oauth_default(
        request.runtime_id, "volume_mount_path"
    )
    if not volume_ref:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="volume_ref is required for OAuth sessions.",
        )
    if not volume_mount_path:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="volume_mount_path is required for OAuth sessions.",
        )
    try:
        credential_volume_mount(volume_ref, volume_mount_path)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    session_transport = _resolve_session_transport(
        request.runtime_id,
        request.session_transport,
    )

    await _expire_stale_active_sessions(db, profile_id=request.profile_id)

    # Check for existing active session for this profile
    result = await db.execute(
        select(ManagedAgentOAuthSession)
        .where(
            ManagedAgentOAuthSession.profile_id == request.profile_id,
            ManagedAgentOAuthSession.status.in_(_ACTIVE_SESSION_STATUSES),
        )
        .order_by(
            ManagedAgentOAuthSession.created_at.desc(),
            ManagedAgentOAuthSession.session_id.desc(),
        )
    )
    existing_session = result.scalars().first()
    if existing_session:
        # Single-user (#4349): one operator, one active enrollment per
        # profile credential. Session identity is credential/runtime state.
        from api_service.services.oauth_session_service import (
            get_oauth_session_workflow_status,
        )

        try:
            workflow_status = await get_oauth_session_workflow_status(
                existing_session.session_id, temporal_client_adapter=temporal
            )
        except RuntimeError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Unable to verify the active OAuth session. Please retry.",
            ) from exc

        if workflow_status == "RUNNING":
            if (
                existing_session.session_transport == "moonmind_pty_ws"
                and _oauth_terminal_is_connected(existing_session)
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "OAuth terminal is already connected for this profile."
                    ),
                )
            response.status_code = status.HTTP_200_OK
            return _oauth_session_response(
                existing_session,
                profile=existing_profile,
            )

        existing_session.status = OAuthSessionStatus.FAILED
        existing_session.completed_at = _utcnow()
        existing_session.failure_reason = "OAuth session workflow is not running"
        await db.commit()
        await _stop_oauth_auth_runner(existing_session)

    session_id = f"oas_{uuid.uuid4().hex[:12]}"

    new_session = ManagedAgentOAuthSession(
        session_id=session_id,
        runtime_id=request.runtime_id,
        profile_id=request.profile_id,
        volume_ref=volume_ref,
        volume_mount_path=volume_mount_path,
        session_transport=session_transport,
        account_label=request.account_label,
        status=OAuthSessionStatus.PENDING,
        # Single-user (#4349): session identity is credential/runtime
        # provenance ("operator"), not a MoonMind login. Legacy rows keep
        # their recorded requester; new rows never encode user identity.
        requested_by_user_id="operator",
        metadata_json={
            "provider_id": request.provider_id
            or _oauth_default(request.runtime_id, "provider_id")
            or "unknown",
            "provider_label": request.provider_label
            or _oauth_default(request.runtime_id, "provider_label"),
            "max_parallel_runs": request.max_parallel_runs,
            "cooldown_after_429_seconds": request.cooldown_after_429_seconds,
            "rate_limit_policy": request.rate_limit_policy.value,
            **({"owner_id": owner_id} if owner_id != OPERATOR_OWNER_ID else {}),
        },
    )
    db.add(new_session)
    await db.commit()
    await db.refresh(new_session)

    from api_service.services.oauth_session_service import start_oauth_session_workflow

    try:
        await start_oauth_session_workflow(
            new_session, temporal_client_adapter=temporal
        )
    except Exception as exc:
        new_session.status = OAuthSessionStatus.FAILED
        new_session.completed_at = datetime.now(timezone.utc)
        new_session.failure_reason = "Failed to start OAuth session workflow"
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to start OAuth session workflow. Please retry.",
        ) from exc

    return _oauth_session_response(new_session, profile=existing_profile)


@router.get("/{session_id}", response_model=OAuthSessionResponse)
async def get_oauth_session(
    session_id: str,
    db: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
):
    session = await _owned_session(db, session_id, current_user)

    profile = await _get_profile_for_session(db, session, current_user=current_user)
    return _oauth_session_response(session, profile=profile)


@router.post("/{session_id}/cancel")
async def cancel_oauth_session(
    session_id: str,
    db: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
    temporal: TemporalClientAdapter = Depends(get_temporal_client_adapter),
):
    session = await _owned_session(db, session_id, current_user)

    if session.status not in [
        OAuthSessionStatus.PENDING,
        OAuthSessionStatus.STARTING,
        OAuthSessionStatus.BRIDGE_READY,
        OAuthSessionStatus.AWAITING_USER,
        OAuthSessionStatus.VERIFYING,
    ]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Session cannot be cancelled in its current state",
        )

    session.status = OAuthSessionStatus.CANCELLED
    session.cancelled_at = datetime.now(timezone.utc)
    await db.commit()

    from api_service.services.oauth_session_service import cancel_oauth_session_workflow

    await cancel_oauth_session_workflow(session_id, temporal_client_adapter=temporal)

    return {"status": "cancelled"}


@router.post(
    "/{session_id}/terminal/attach",
    response_model=OAuthTerminalAttachResponse,
)
async def attach_oauth_terminal(
    session_id: str,
    db: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
):
    session_obj = await _owned_session(db, session_id, current_user)
    if session_obj.status not in _TERMINAL_ATTACH_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OAuth terminal is not attachable in its current state.",
        )
    if _oauth_session_is_expired(session_obj):
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="OAuth terminal session has expired.",
        )
    if (
        session_obj.session_transport == "moonmind_pty_ws"
        and _oauth_terminal_is_connected(session_obj)
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="OAuth terminal already has an active connection.",
        )
    if not session_obj.terminal_session_id or not session_obj.terminal_bridge_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="OAuth terminal bridge is not ready.",
        )

    token = secrets.token_urlsafe(32)
    metadata = dict(session_obj.metadata_json or {})
    metadata["terminal_attach_token_sha256"] = _hash_attach_token(token)
    metadata["terminal_attach_token_used"] = False
    metadata["terminal_attach_issued_at"] = datetime.now(timezone.utc).isoformat()
    session_obj.metadata_json = metadata
    await db.commit()

    return OAuthTerminalAttachResponse(
        session_id=session_obj.session_id,
        terminal_session_id=session_obj.terminal_session_id,
        terminal_bridge_id=session_obj.terminal_bridge_id,
        websocket_url=(
            f"/api/v1/oauth-sessions/{session_obj.session_id}/terminal/ws?token={token}"
        ),
        attach_token=token,
        expires_at=session_obj.expires_at,
    )


@router.websocket("/{session_id}/terminal/ws")
async def oauth_terminal_websocket(
    websocket: WebSocket,
    session_id: str,
    token: str,
):
    bridge: TerminalBridgeConnection | None = None
    output_task: asyncio.Task | None = None
    close_reason = "client_disconnected"
    async with get_async_session_context() as db:
        result = await db.execute(
            select(ManagedAgentOAuthSession)
            .where(ManagedAgentOAuthSession.session_id == session_id)
            .with_for_update()
        )
        session_obj = result.scalars().first()
        metadata = dict(session_obj.metadata_json or {}) if session_obj else {}
        expected_digest = metadata.get("terminal_attach_token_sha256")
        token_used = metadata.get("terminal_attach_token_used") is True
        if (
            not session_obj
            or session_obj.status not in _TERMINAL_ATTACH_STATUSES
            or _oauth_session_is_expired(session_obj)
            or _oauth_terminal_is_connected(session_obj)
            or not session_obj.container_name
            or not expected_digest
            or token_used
            or not secrets.compare_digest(expected_digest, _hash_attach_token(token))
        ):
            await websocket.close(code=4403)
            return

        metadata["terminal_attach_token_used"] = True
        metadata["terminal_connected_at"] = _utcnow().isoformat()
        session_obj.metadata_json = metadata
        session_obj.connected_at = _utcnow()
        await db.commit()
        bridge = TerminalBridgeConnection(
            session_id=session_obj.session_id,
            terminal_bridge_id=session_obj.terminal_bridge_id or "",
            owner_user_id=session_obj.requested_by_user_id,
        )
        container_name = session_obj.container_name
        runtime_id = session_obj.runtime_id
        expires_at = session_obj.expires_at

    await websocket.accept()
    try:
        try:
            # Reconnects reach the login already running for this session.
            pty_adapter = await attach_login_pty(
                session_id,
                expires_at=expires_at,
                create_adapter=lambda: _oauth_terminal_pty_adapter_factory(
                    container_name=container_name,
                    runtime_id=runtime_id,
                ),
            )
        except Exception:
            close_reason = "pty_connect_failed"
            logger.warning(
                "Failed to connect OAuth terminal PTY for session %s",
                session_id,
                exc_info=True,
            )
            await websocket.send_json(
                {"type": "error", "detail": "OAuth terminal bridge is not ready."}
            )
            await websocket.close(code=1011)
            return

        await websocket.send_json(
            {
                "type": "ready",
                "session_id": session_id,
                "transport": "moonmind_pty_ws",
            }
        )

        output_task = asyncio.create_task(
            bridge.stream_pty_output(
                pty_adapter,
                _make_terminal_output_sender(websocket),
            )
        )
        while True:
            message = await websocket.receive()
            (
                should_close,
                message_close_reason,
            ) = await _handle_oauth_terminal_ws_message(
                message,
                bridge=bridge,
                pty_adapter=pty_adapter,
                websocket=websocket,
            )
            if message_close_reason is not None:
                close_reason = message_close_reason
            if should_close:
                break
    except WebSocketDisconnect:
        close_reason = "client_disconnected"
    finally:
        if output_task is not None:
            output_task.cancel()
            try:
                await output_task
            except asyncio.CancelledError:
                # Cancellation is expected while shutting down the terminal bridge.
                pass
            except Exception:
                logger.debug("OAuth terminal output task failed", exc_info=True)
        await _persist_oauth_terminal_close_metadata(
            session_id,
            close_reason=close_reason,
            bridge=bridge,
        )


async def _reconcile_registered_credential_generation(
    db: AsyncSession,
    *,
    session_obj: ManagedAgentOAuthSession,
    profile_obj: ManagedAgentProviderProfile,
) -> None:
    """Finish host-generation side effects after the profile commit.

    The session metadata is the retry marker: a crash after committing the
    profile row can safely resume this reconciliation from REGISTERING_PROFILE.
    """

    from moonmind.omnigent.oauth_hosts import OmnigentOAuthHostRepository

    metadata = dict(session_obj.metadata_json or {})
    repository = OmnigentOAuthHostRepository(get_async_session_context)
    await repository.refresh_binding_generation(profile_obj.profile_id)
    if metadata.get("credential_generation_changed") is True and not metadata.get(
        "credential_generation_reconciled"
    ):
        await repository.mark_generation_stale(
            profile_id=profile_obj.profile_id,
            credential_generation=profile_obj.credential_generation,
        )
        metadata["credential_generation_reconciled"] = True
        session_obj.metadata_json = metadata
        await db.commit()


@router.post("/{session_id}/finalize", response_model=OAuthSessionResponse)
async def finalize_oauth_session(
    session_id: str,
    db: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
    temporal: TemporalClientAdapter = Depends(get_temporal_client_adapter),
):
    session_obj = await _owned_session(db, session_id, current_user)

    if (
        _oauth_session_is_expired(session_obj)
        and session_obj.status
        not in {OAuthSessionStatus.SUCCEEDED, OAuthSessionStatus.REGISTERING_PROFILE}
    ):
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="OAuth session has expired.",
        )

    if (
        session_obj.status != OAuthSessionStatus.SUCCEEDED
        and await _oauth_session_is_superseded(db, session_obj)
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="OAuth session has been superseded by a newer session.",
        )

    if session_obj.status == OAuthSessionStatus.SUCCEEDED:
        profile = await _get_profile_for_session(
            db, session_obj, current_user=current_user
        )
        return _oauth_session_response(session_obj, profile=profile)

    skip_verification = False
    if session_obj.status == OAuthSessionStatus.REGISTERING_PROFILE:
        profile = await _get_profile_for_session(
            db, session_obj, current_user=current_user
        )
        if profile is not None:
            await _reconcile_registered_credential_generation(
                db,
                session_obj=session_obj,
                profile_obj=profile,
            )
            await _stop_oauth_auth_runner(session_obj)
            await _complete_oauth_session_workflow(
                session_obj.session_id, temporal_client_adapter=temporal
            )
            return _oauth_session_response(session_obj, profile=profile)
        skip_verification = True

    if session_obj.status not in [
        OAuthSessionStatus.AWAITING_USER,
        OAuthSessionStatus.VERIFYING,
        OAuthSessionStatus.REGISTERING_PROFILE,
    ]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot finalize session in {session_obj.status.name} state",
        )

    if not skip_verification:
        session_obj.status = OAuthSessionStatus.VERIFYING
        await db.commit()
        await db.refresh(session_obj)

        try:
            from moonmind.workflows.temporal.runtime.providers.volume_verifiers import (
                verify_volume_credentials,
            )

            verification = await verify_volume_credentials(
                runtime_id=session_obj.runtime_id,
                volume_ref=session_obj.volume_ref or "",
                volume_mount_path=session_obj.volume_mount_path,
            )
            if not verification.get("verified", False):
                session_obj.status = OAuthSessionStatus.FAILED
                session_obj.completed_at = datetime.now(timezone.utc)
                session_obj.failure_reason = (
                    "Volume verification failed: "
                    f"{verification.get('reason', 'unknown')}"
                )
                await _disable_profile_after_failed_verification(
                    db,
                    session_obj,
                    reason=verification.get("reason"),
                    current_user=current_user,
                    temporal_client_adapter=temporal,
                )
                await db.commit()
                await _stop_oauth_auth_runner(session_obj)
                await _fail_oauth_session_workflow(
                    session_obj.session_id,
                    session_obj.failure_reason,
                    temporal_client_adapter=temporal,
                )
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=session_obj.failure_reason,
                )
        except HTTPException:
            raise
        except Exception:
            logger.warning(
                "Volume verification unavailable for session %s",
                session_id,
                exc_info=True,
            )
            session_obj.status = OAuthSessionStatus.FAILED
            session_obj.completed_at = datetime.now(timezone.utc)
            session_obj.failure_reason = "Volume verification unavailable"
            await db.commit()
            await _stop_oauth_auth_runner(session_obj)
            await _fail_oauth_session_workflow(
                session_obj.session_id,
                session_obj.failure_reason,
                temporal_client_adapter=temporal,
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=session_obj.failure_reason,
            )

    profile_result = await db.execute(
        select(ManagedAgentProviderProfile).where(
            ManagedAgentProviderProfile.profile_id == session_obj.profile_id
        )
    )
    existing_profile = profile_result.scalars().first()

    metadata = dict(session_obj.metadata_json or {})
    policy_str = metadata.get(
        "rate_limit_policy", ManagedAgentRateLimitPolicy.BACKOFF.value
    )

    try:
        policy_enum = ManagedAgentRateLimitPolicy(policy_str)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported rate_limit_policy: {policy_str}",
        )

    connected_at = datetime.now(timezone.utc)
    try:
        effective_max_parallel_runs = effective_oauth_capacity_for_finalization(
            runtime_id=session_obj.runtime_id,
            requested_capacity=metadata.get("max_parallel_runs", 1),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    profile_data = {
        "runtime_id": session_obj.runtime_id,
        "provider_id": metadata.get("provider_id")
        or _oauth_default(session_obj.runtime_id, "provider_id")
        or "unknown",
        "provider_label": metadata.get("provider_label")
        or _oauth_default(session_obj.runtime_id, "provider_label"),
        "credential_source": ProviderCredentialSource.OAUTH_VOLUME,
        "runtime_materialization_mode": RuntimeMaterializationMode.OAUTH_HOME,
        "volume_ref": session_obj.volume_ref,
        "volume_mount_path": session_obj.volume_mount_path,
        "account_label": session_obj.account_label,
        "max_parallel_runs": effective_max_parallel_runs,
        "cooldown_after_429_seconds": metadata.get("cooldown_after_429_seconds", 900),
        "rate_limit_policy": policy_enum,
        "enabled": True,
        "auth_state": ProviderProfileAuthState.CONNECTED,
        "disabled_reason": None,
        "first_authenticated_at": existing_profile.first_authenticated_at
        if existing_profile and existing_profile.first_authenticated_at
        else connected_at,
        "last_validated_at": connected_at,
        "last_auth_method": ProviderProfileAuthMethod.OAUTH_VOLUME,
    }
    if metadata.get("max_parallel_runs", 1) != effective_max_parallel_runs:
        metadata["max_parallel_runs"] = effective_max_parallel_runs
        metadata["capacity_normalized_to_exclusive"] = True
        session_obj.metadata_json = metadata
    try:
        validate_codex_oauth_profile_refs(
            runtime_id=session_obj.runtime_id,
            credential_source=ProviderCredentialSource.OAUTH_VOLUME.value,
            runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME.value,
            volume_ref=session_obj.volume_ref,
            volume_mount_path=session_obj.volume_mount_path,
            max_parallel_runs=effective_max_parallel_runs,
            volume_ref_field_name="volume_ref",
            volume_mount_path_field_name="volume_mount_path",
        )
    except ValueError as exc:
        session_obj.status = OAuthSessionStatus.FAILED
        session_obj.completed_at = datetime.now(timezone.utc)
        session_obj.failure_reason = str(exc)
        await db.commit()
        await _stop_oauth_auth_runner(session_obj)
        await _fail_oauth_session_workflow(
            session_obj.session_id, str(exc), temporal_client_adapter=temporal
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    session_obj.status = OAuthSessionStatus.REGISTERING_PROFILE
    await db.commit()
    await db.refresh(session_obj)

    profile_obj: ManagedAgentProviderProfile
    if existing_profile:
        reconnecting = bool(
            metadata.get("registered_credential_generation") is None
            and existing_profile.first_authenticated_at
            and existing_profile.last_auth_method
            == ProviderProfileAuthMethod.OAUTH_VOLUME
        )
        for key, value in profile_data.items():
            setattr(existing_profile, key, value)
        if reconnecting:
            existing_profile.credential_generation += 1
        effective_generation = existing_profile.credential_generation
        profile_obj = existing_profile
    else:
        new_profile = ManagedAgentProviderProfile(
            profile_id=session_obj.profile_id,
            owner_id=admitted_owner_id(current_user),
            **profile_data,
        )
        db.add(new_profile)
        profile_obj = new_profile
        reconnecting = False
        effective_generation = 1

    metadata["registered_credential_generation"] = effective_generation
    if reconnecting:
        metadata["credential_generation_changed"] = True
    session_obj.metadata_json = metadata

    # Stamp the documented OAuth-after-setup metadata (home_path_overrides and
    # connected credential-method readiness) for first-party Claude/Codex
    # profiles so the persisted row matches the canonical OAuth profile shape.
    apply_oauth_connected_state(
        profile_obj,
        mapping=get_first_party_oauth_profile(
            profile_obj.runtime_id, profile_obj.provider_id
        ),
        validated_at=connected_at,
    )

    await db.commit()

    await _reconcile_registered_credential_generation(
        db,
        session_obj=session_obj,
        profile_obj=profile_obj,
    )

    await sync_provider_profile_manager(
        session=db,
        runtime_id=session_obj.runtime_id,
        temporal_client_adapter=temporal,
    )

    await _stop_oauth_auth_runner(session_obj)
    await _complete_oauth_session_workflow(
        session_obj.session_id, temporal_client_adapter=temporal
    )

    return _oauth_session_response(session_obj, profile=profile_obj)


async def _disable_profile_after_failed_verification(
    db: AsyncSession,
    session_obj: ManagedAgentOAuthSession,
    *,
    reason: str | None,
    temporal_client_adapter: TemporalClientAdapter,
    current_user: Any = None,
) -> None:
    """Leave the OAuth profile visibly disabled after failed verification.

    The OAuth session is failed independently, but the user-visible Provider
    Profile must also be marked ``auth_state=validation_failed`` /
    ``disabled_reason=auth_invalid`` (not only session/command_behavior
    metadata) so it stays visible in Settings with a retry action. Applies to
    any first-party OAuth profile (Claude or Codex) flowing through
    finalize, not just the Claude-only validate endpoint.
    """
    if not session_obj.profile_id:
        return
    profile = await db.get(ManagedAgentProviderProfile, session_obj.profile_id)
    if profile is None:
        return
    apply_oauth_validation_failure(
        profile,
        mapping=get_first_party_oauth_profile(profile.runtime_id, profile.provider_id),
        reason=reason,
        failed_at=datetime.now(timezone.utc),
    )
    await normalize_runtime_default_profile(
        session=db,
        runtime_id=profile.runtime_id,
        owner_id=recorded_owner_id(profile.owner_id),
    )
    await sync_provider_profile_manager(
        session=db,
        runtime_id=profile.runtime_id,
        temporal_client_adapter=temporal_client_adapter,
    )


async def _stop_oauth_auth_runner(session_obj: ManagedAgentOAuthSession) -> None:
    if not session_obj.container_name:
        return
    try:
        from api_service.services.oauth_auth_runner import (
            stop_auth_runner_container,
        )

        await stop_auth_runner_container(
            session_id=session_obj.session_id,
            container_name=session_obj.container_name,
        )
    except Exception:
        logger.warning(
            "Failed to stop OAuth auth runner for session %s",
            session_obj.session_id,
            exc_info=True,
        )


async def _complete_oauth_session_workflow(
    session_id: str, *, temporal_client_adapter: TemporalClientAdapter
) -> None:
    from api_service.services.oauth_session_service import (
        complete_oauth_session_workflow,
    )

    try:
        await complete_oauth_session_workflow(
            session_id, temporal_client_adapter=temporal_client_adapter
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Profile saved, but host validation could not be scheduled. Retry Finalize.",
        ) from exc


async def _fail_oauth_session_workflow(
    session_id: str, reason: str, *, temporal_client_adapter: TemporalClientAdapter
) -> None:
    from api_service.services.oauth_session_service import fail_oauth_session_workflow

    await fail_oauth_session_workflow(
        session_id, reason, temporal_client_adapter=temporal_client_adapter
    )


@router.post(
    "/{session_id}/reconnect",
    response_model=OAuthSessionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def reconnect_oauth_session(
    session_id: str,
    db: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
    temporal: TemporalClientAdapter = Depends(get_temporal_client_adapter),
):
    """Create a new session from an expired, failed, or cancelled predecessor.

    Copies the profile and volume settings from the previous session.
    """
    old_session = await _owned_session(db, session_id, current_user)

    reconnectable_statuses = [
        OAuthSessionStatus.EXPIRED,
        OAuthSessionStatus.FAILED,
        OAuthSessionStatus.CANCELLED,
    ]
    if old_session.status not in reconnectable_statuses:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot reconnect from {old_session.status.name} state. Only expired/failed/cancelled sessions can be reconnected.",
        )

    new_session_id = f"oas_{uuid.uuid4().hex[:12]}"
    new_session = ManagedAgentOAuthSession(
        session_id=new_session_id,
        profile_id=old_session.profile_id,
        runtime_id=old_session.runtime_id,
        volume_ref=old_session.volume_ref,
        volume_mount_path=old_session.volume_mount_path,
        session_transport=old_session.session_transport
        or _oauth_default(old_session.runtime_id, "session_transport")
        or "none",
        account_label=old_session.account_label,
        # Single-user (#4349): credential/runtime provenance, not login.
        requested_by_user_id="operator",
        status=OAuthSessionStatus.PENDING,
        created_at=datetime.now(timezone.utc),
        metadata_json={
            **dict(old_session.metadata_json or {}),
            "maintenance_purpose": "oauth_reconnect",
        },
    )
    db.add(new_session)
    await db.commit()
    await db.refresh(new_session)

    try:
        from api_service.services.oauth_session_service import (
            start_oauth_session_workflow,
        )

        await start_oauth_session_workflow(
            new_session, temporal_client_adapter=temporal
        )
    except Exception:
        logger.exception(
            "Failed to start workflow for reconnected session %s",
            new_session_id,
        )

    profile = await _get_profile_for_session(
        db,
        new_session,
        current_user=current_user,
    )
    return _oauth_session_response(new_session, profile=profile)
