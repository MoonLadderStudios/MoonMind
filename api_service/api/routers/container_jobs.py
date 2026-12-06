"""Authenticated owner-scoped HTTP surface for container jobs (MoonMind#3259).

These handlers perform no long-running Docker work and never wait for terminal
completion: submit starts a durable Temporal job and returns immediately, while
status/logs/artifacts/cancel are bounded owner-scoped operations over the same
``ContainerJobService`` the MCP transport calls. Docker authority stays in the
trusted worker.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession

from api_service.auth_providers import get_instance_access, instance_operator_principal
from api_service.db.base import get_async_session
from api_service.services.container_jobs import ContainerJobService
from api_service.temporal_client import get_temporal_client_adapter
from moonmind.workflows.temporal.artifacts import ArtifactTransactionOwnership
from moonmind.config.settings import settings
from moonmind.mcp.container_job_tool_registry import (
    classify_container_job_error,
    classify_gpu_request_error,
)
from moonmind.schemas.container_job_models import (
    MAX_ARTIFACT_PAGE_ENTRIES,
    MAX_LOG_PAGE_ENTRIES,
    ContainerJobAccepted,
    ContainerJobArtifactPage,
    ContainerJobCancelRequest,
    ContainerJobCancelResult,
    ContainerJobLogPage,
    ContainerJobLogQuery,
    ContainerJobStatus,
    ContainerJobSubmitRequest,
    OwnerIdentity,
)
from moonmind.security.operator_admission import OperatorAdmission
from moonmind.workflows import get_temporal_artifact_service
from moonmind.workflows.temporal.client import TemporalClientAdapter

logger = logging.getLogger(__name__)

class _RedactedValidationRoute(APIRoute):
    """Keep rejected request values out of container-job error responses."""

    def get_route_handler(self):
        route_handler = super().get_route_handler()

        async def redacted_route_handler(request: Request):
            try:
                return await route_handler(request)
            except RequestValidationError as exc:
                # A refused GPU resource request keeps its stable generic class
                # so an HTTP caller classifies it exactly as an MCP caller does.
                # Only the class and a fixed message are returned; the rejected
                # value never leaves the service.
                normalized = classify_gpu_request_error(exc)
                return JSONResponse(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    content={
                        "detail": {
                            "code": (
                                normalized.code
                                if normalized is not None
                                else "invalid_request"
                            ),
                            "message": (
                                normalized.message
                                if normalized is not None
                                else "Container-job request validation failed."
                            ),
                        }
                    },
                )

        return redacted_route_handler


router = APIRouter(
    prefix="/api/v1/container-jobs",
    tags=["container-jobs"],
    route_class=_RedactedValidationRoute,
)


def container_jobs_ready() -> bool:
    """Return whether the authenticated container-job surface is enabled/ready."""

    return bool(settings.feature_flags.container_jobs_enabled)


def _require_ready() -> None:
    if not container_jobs_ready():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "backend_unavailable",
                "message": (
                    "The container-job service is not enabled on this "
                    "deployment."
                ),
            },
        )


def container_job_owner(access: OperatorAdmission) -> OwnerIdentity:
    """Preserve durable job ownership/idempotency without resolving a person."""
    if not isinstance(access, OperatorAdmission):
        raise HTTPException(status_code=401, detail={"code": "auth_required"})
    return OwnerIdentity(
        principalId=instance_operator_principal(), principalType="user"
    )


def _build_service(
    session: AsyncSession,
    operator: OperatorAdmission,
    temporal: TemporalClientAdapter,
) -> ContainerJobService:
    return ContainerJobService(
        session,
        artifacts=get_temporal_artifact_service(
            session, transaction_ownership=ArtifactTransactionOwnership.CALLER
        ),
        operator=operator,
        temporal=temporal,
    )


def _raise_from(exc: Exception) -> HTTPException:
    normalized = classify_container_job_error(exc)
    return HTTPException(
        status_code=normalized.http_status,
        detail={"code": normalized.code, "message": normalized.message},
    )


def _audit(
    request: Request, user: OperatorAdmission, action: str, job_id: str | None
) -> None:
    logger.info(
        "container_job_http action=%s transport=http actor=%s owner=user:%s "
        "request_id=%s job_id=%s",
        action,
        "operator",
        container_job_owner(user).principal_id,
        request.headers.get("x-request-id"),
        job_id,
    )


@router.post("", response_model=ContainerJobAccepted, response_model_by_alias=True)
async def submit_container_job(
    payload: ContainerJobSubmitRequest,
    request: Request,
    user: OperatorAdmission = Depends(get_instance_access),
    session: AsyncSession = Depends(get_async_session),
    temporal: TemporalClientAdapter = Depends(get_temporal_client_adapter),
) -> ContainerJobAccepted:
    """Create-or-replay a durable container job and start its Temporal workflow."""

    try:
        _require_ready()
        service = _build_service(session, user, temporal)
        accepted = await service.submit(owner=container_job_owner(user), request=payload)
    except Exception as exc:  # noqa: BLE001 - normalized to a stable problem detail
        raise _raise_from(exc) from exc
    _audit(request, user, "submit", accepted.job_id)
    return accepted


@router.get(
    "/{job_id}", response_model=ContainerJobStatus, response_model_by_alias=True
)
async def get_container_job_status(
    job_id: str,
    request: Request,
    user: OperatorAdmission = Depends(get_instance_access),
    session: AsyncSession = Depends(get_async_session),
    temporal: TemporalClientAdapter = Depends(get_temporal_client_adapter),
) -> ContainerJobStatus:
    _require_ready()
    service = _build_service(session, user, temporal)
    try:
        snapshot = await service.status(owner=container_job_owner(user), job_id=job_id)
    except Exception as exc:  # noqa: BLE001 - normalized to a stable problem detail
        raise _raise_from(exc) from exc
    _audit(request, user, "status", job_id)
    return snapshot


@router.get(
    "/{job_id}/logs", response_model=ContainerJobLogPage, response_model_by_alias=True
)
async def get_container_job_logs(
    job_id: str,
    request: Request,
    cursor: str | None = Query(None, max_length=512),
    limit: int = Query(100, ge=1, le=MAX_LOG_PAGE_ENTRIES),
    user: OperatorAdmission = Depends(get_instance_access),
    session: AsyncSession = Depends(get_async_session),
    temporal: TemporalClientAdapter = Depends(get_temporal_client_adapter),
) -> ContainerJobLogPage:
    _require_ready()
    service = _build_service(session, user, temporal)
    try:
        page = await service.logs(
            owner=container_job_owner(user),
            job_id=job_id,
            query=ContainerJobLogQuery(cursor=cursor, limit=limit),
        )
    except Exception as exc:  # noqa: BLE001 - normalized to a stable problem detail
        raise _raise_from(exc) from exc
    _audit(request, user, "logs", job_id)
    return page


@router.get(
    "/{job_id}/artifacts",
    response_model=ContainerJobArtifactPage,
    response_model_by_alias=True,
)
async def get_container_job_artifacts(
    job_id: str,
    request: Request,
    cursor: str | None = Query(None, max_length=512),
    limit: int = Query(MAX_ARTIFACT_PAGE_ENTRIES, ge=1, le=MAX_ARTIFACT_PAGE_ENTRIES),
    user: OperatorAdmission = Depends(get_instance_access),
    session: AsyncSession = Depends(get_async_session),
    temporal: TemporalClientAdapter = Depends(get_temporal_client_adapter),
) -> ContainerJobArtifactPage:
    _require_ready()
    service = _build_service(session, user, temporal)
    try:
        page = await service.artifacts(
            owner=container_job_owner(user), job_id=job_id, cursor=cursor, limit=limit
        )
    except Exception as exc:  # noqa: BLE001 - normalized to a stable problem detail
        raise _raise_from(exc) from exc
    _audit(request, user, "artifacts", job_id)
    return page


@router.post(
    "/{job_id}/cancel",
    response_model=ContainerJobCancelResult,
    response_model_by_alias=True,
)
async def cancel_container_job(
    job_id: str,
    payload: ContainerJobCancelRequest,
    request: Request,
    user: OperatorAdmission = Depends(get_instance_access),
    session: AsyncSession = Depends(get_async_session),
    temporal: TemporalClientAdapter = Depends(get_temporal_client_adapter),
) -> ContainerJobCancelResult:
    _require_ready()
    service = _build_service(session, user, temporal)
    try:
        result = await service.cancel(
            owner=container_job_owner(user), job_id=job_id, request=payload
        )
    except Exception as exc:  # noqa: BLE001 - normalized to a stable problem detail
        raise _raise_from(exc) from exc
    _audit(request, user, "cancel", job_id)
    return result


__all__ = ["router", "container_jobs_ready"]
