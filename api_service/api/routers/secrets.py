import structlog
from typing import Any
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from api_service.db.base import get_async_session
from api_service.auth_providers import get_instance_access
from api_service.api.schemas import (
    SecretCreateRequest,
    SecretListResponse,
    SecretMetadataResponse,
    SecretStatusUpdateRequest,
    SecretUpdateRequest,
    SecretUsageResponse,
)
from api_service.db.models import SecretStatus
from api_service.services.secrets import (
    SecretConflictError,
    SecretFencedError,
    SecretReferenceProtectedError,
    SecretRepairRequiredError,
    SecretsService,
)
from moonmind.security.resource_owner import admitted_owner_id
from moonmind.utils.logging import redact_sensitive_payload


logger = structlog.get_logger(__name__)

router = APIRouter()


def _mutation_conflict(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=detail,
    )


async def _run_mutation(fn, *args, **kwargs):
    """Translate revision-fenced secret errors into 409 Conflict responses."""
    try:
        return await fn(*args, **kwargs)
    except (SecretConflictError, SecretFencedError, SecretRepairRequiredError) as exc:
        raise _mutation_conflict(str(exc)) from exc


async def _metadata_response(secret: Any) -> SecretMetadataResponse:
    """Build a metadata response tolerant of mocks and Row mappings."""
    mapping: dict[str, Any]
    if hasattr(secret, "_mapping"):
        mapping = dict(secret._mapping)
        slug = mapping.get("slug", getattr(secret, "slug", None))
        status = mapping.get("status", getattr(secret, "status", None))
        payload = {
            "slug": slug,
            "status": status.value if hasattr(status, "value") else status,
            "credentialRevision": mapping.get("credential_revision", 1) or 1,
            "policyRevision": mapping.get("policy_revision", 1) or 1,
            "details": mapping.get("details", {}) or {},
            "createdAt": mapping.get("created_at"),
            "updatedAt": mapping.get("updated_at"),
        }
        return SecretMetadataResponse.model_validate(payload)
    return SecretMetadataResponse.model_validate(secret)


def _non_empty_validator(candidate: str) -> bool:
    return bool(candidate and candidate.strip())


def _uuid_attr(value: Any) -> UUID | None:
    if isinstance(value, UUID):
        return value
    if value is None:
        return None
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        return None

@router.post(
    "",
    response_model=SecretMetadataResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new managed secret",
    tags=["Secrets"],
)
async def create_secret(
    request: SecretCreateRequest,
    db: AsyncSession = Depends(get_async_session),
    user: Any = Depends(get_instance_access),
) -> SecretMetadataResponse:
    # Check if exists first? Or rely on DB constraints?
    # Usually slug is unique, let's just try to get it.
    owner_id = admitted_owner_id(user)
    existing = await SecretsService.get_secret(
        db, request.slug, owner_id=owner_id
    )
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Secret with slug '{request.slug}' already exists.",
        )

    secret = await SecretsService.create_secret(
        db=db,
        slug=request.slug,
        plaintext=request.plaintext,
        details=request.details,
        owner_id=owner_id,
    )
    return await _metadata_response(secret)

@router.get(
    "",
    response_model=SecretListResponse,
    summary="List metadata for all managed secrets",
    tags=["Secrets"],
)
async def list_secrets(
    db: AsyncSession = Depends(get_async_session),
    user: Any = Depends(get_instance_access),
) -> SecretListResponse:
    metadata = await SecretsService.list_metadata(
        db, owner_id=admitted_owner_id(user)
    )
    items = [await _metadata_response(m) for m in metadata]
    return SecretListResponse(items=items)

@router.put(
    "/{slug}",
    response_model=SecretMetadataResponse,
    summary="Update an existing secret",
    tags=["Secrets"],
)
async def update_secret(
    slug: str,
    request: SecretUpdateRequest,
    db: AsyncSession = Depends(get_async_session),
    user: Any = Depends(get_instance_access),
) -> SecretMetadataResponse:
    secret = await _run_mutation(
        SecretsService.update_secret,
        db,
        slug,
        request.plaintext,
        expected_credential_revision=request.expected_credential_revision,
        expected_policy_revision=request.expected_policy_revision,
        request_id=request.request_id,
        owner_id=admitted_owner_id(user),
    )
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Secret not found"
        )
    return await _metadata_response(secret)

@router.post(
    "/{slug}/rotate",
    response_model=SecretMetadataResponse,
    summary="Rotate an existing secret",
    tags=["Secrets"],
)
async def rotate_secret(
    slug: str,
    request: SecretUpdateRequest,
    db: AsyncSession = Depends(get_async_session),
    user: Any = Depends(get_instance_access),
) -> SecretMetadataResponse:
    secret = await _run_mutation(
        SecretsService.rotate_secret,
        db,
        slug,
        request.plaintext,
        expected_credential_revision=request.expected_credential_revision,
        expected_policy_revision=request.expected_policy_revision,
        validator=_non_empty_validator,
        request_id=request.request_id,
        owner_id=admitted_owner_id(user),
    )
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Secret not found"
        )
    return await _metadata_response(secret)

@router.put(
    "/{slug}/status",
    response_model=SecretMetadataResponse,
    summary="Update the status of a secret",
    tags=["Secrets"],
)
async def update_secret_status(
    slug: str,
    request: SecretStatusUpdateRequest,
    db: AsyncSession = Depends(get_async_session),
    user: Any = Depends(get_instance_access),
) -> SecretMetadataResponse:
    new_status = SecretStatus(request.status)
    secret = await _run_mutation(
        SecretsService.set_status,
        db,
        slug,
        new_status,
        actor_user_id=_uuid_attr(getattr(user, "id", None)),
        request_id=request.request_id,
        owner_id=admitted_owner_id(user),
    )
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Secret not found"
        )
    return await _metadata_response(secret)

@router.delete(
    "/{slug}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a secret entirely",
    tags=["Secrets"],
)
async def delete_secret(
    slug: str,
    db: AsyncSession = Depends(get_async_session),
    user: Any = Depends(get_instance_access),
) -> None:
    try:
        deleted = await SecretsService.delete_secret(
            db, slug, strict=True, owner_id=admitted_owner_id(user)
        )
    except SecretReferenceProtectedError as exc:
        raise _mutation_conflict(str(exc)) from exc
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Secret not found"
        )

@router.get(
    "/{slug}/usage",
    response_model=SecretUsageResponse,
    summary="List redacted consumers of a managed secret",
    tags=["Secrets"],
)
async def get_secret_usage(
    slug: str,
    db: AsyncSession = Depends(get_async_session),
    user: Any = Depends(get_instance_access),
) -> SecretUsageResponse:
    result = await SecretsService.list_secret_usage(
        db, slug, owner_id=admitted_owner_id(user)
    )
    return SecretUsageResponse.model_validate(redact_sensitive_payload(result))

@router.get(
    "/{slug}/validate",
    summary="Validate that a secret reference is resolvable",
    tags=["Secrets"],
)
async def validate_secret(
    slug: str,
    db: AsyncSession = Depends(get_async_session),
    user: Any = Depends(get_instance_access),
) -> dict[str, Any]:
    result = await SecretsService.validate_secret_ref(
        db, slug, owner_id=admitted_owner_id(user)
    )
    return redact_sensitive_payload(result)
