"""Temporal artifact service and storage helpers for local/dev runtime."""

from __future__ import annotations

import asyncio
import base64
import contextvars
import functools
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from io import BytesIO
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Callable,
    Iterable,
    Mapping,
    NoReturn,
)
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID, uuid4

if TYPE_CHECKING:
    from moonmind.schemas.temporal_activity_models import (
        ArtifactReadInput,
        ArtifactWriteCompleteInput,
    )

import boto3
from botocore.config import Config as S3ClientConfig
from botocore.exceptions import ClientError
from botocore.exceptions import ConnectionError as S3ConnectionError
from botocore.exceptions import ReadTimeoutError
from sqlalchemy import (
    Select,
    all_,
    and_,
    case,
    cast,
    delete,
    exists,
    func,
    insert,
    literal,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.exc import (
    DBAPIError,
    DisconnectionError,
    InterfaceError,
    OperationalError,
)
from sqlalchemy.exc import TimeoutError as SQLTimeoutError
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    AsyncSessionTransaction,
)

from api_service.db import models as db_models
from moonmind.config.settings import DEFAULT_ATTACHMENT_CONTENT_TYPES, settings
from moonmind.core.artifacts import assert_model_agnostic_metadata
from moonmind.schemas import saved_work_retention as _saved_work_retention
from moonmind.schemas.saved_work_models import (
    assert_complete_payload_matches as _assert_saved_work_complete_matches,
)
from moonmind.workflows.temporal.storage_io import (
    record_storage_operation,
    storage_io_scope,
)
from moonmind.provider_profiles.ownership import REQUESTER_OWNER_KEY
from moonmind.security.acting_owner import current_owner_id, recorded_execution_owner
from moonmind.security.resource_owner import (
    OPERATOR_OWNER_ID,
    names_owner,
    recorded_owner_id,
)
from moonmind.utils.logging import (
    EVIDENCE_TRANSFORMATION_LIMITATIONS,
    EVIDENCE_TRANSFORMATION_VERSION,
    redact_evidence_payload,
    redact_evidence_text,
)

logger = logging.getLogger(__name__)

_CROCKFORD_BASE32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_PREVIEW_MAX_BYTES = 16 * 1024
_PREVIEW_INPUT_MAX_BYTES = 4 * 1024 * 1024
_STREAM_CHUNK_BYTES = 64 * 1024
_DELEGATED_INPUT_LINK_TYPE = "input.artifact.admitted"
_DELEGATED_RAW_LINK_TYPE = "input.artifact.raw"
_OPERATOR_OUTPUT_LINK_TYPE = "output.artifact.operator"
_RETENTION_DAYS_METADATA_KEY = "retention_days"
_RESERVED_READ_LINK_TYPES = frozenset(
    {_DELEGATED_INPUT_LINK_TYPE, _DELEGATED_RAW_LINK_TYPE, _OPERATOR_OUTPUT_LINK_TYPE}
)
_SCHEDULE_ARTIFACT_REF_PATHS = (
    ("inputArtifactRef",),
    ("planArtifactRef",),
    ("manifestArtifactRef",),
    ("initialParameters", "inputArtifactRef"),
    ("initialParameters", "planArtifactRef"),
    ("initialParameters", "manifestArtifactRef"),
    ("initialParameters", "resolvedSkillsetRef"),
    ("initialParameters", "omnigentExecutionPlan", "planArtifactRef"),
    ("initialParameters", "omnigentExecutionPlan", "taskInputSnapshotRef"),
)


_MULTIPART_WRITE_CHUNK_BYTES = 8 * 1024 * 1024
_RUN_DIGEST_PERSIST_TIMEOUT_SECONDS = 10
_RUN_DIGEST_ARTIFACT_LINK_TYPE = "output.summary"
_RUN_DIGEST_ARTIFACT_NAME = "run_digest.json"
_RUN_DIGEST_PERSIST_PRINCIPAL = "service:temporal-finalize"
_PROVIDER_PROFILE_MANAGER_QUERY_TIMEOUT_SECONDS = 2.0
_SINGLE_PUT_READ_RETRY_DELAYS_SECONDS = (0.1, 0.2, 0.4, 0.8, 1.6)
_SINGLE_PUT_READ_RETRYABLE_S3_ERROR_CODES = {"404", "NoSuchKey", "NotFound"}
_TASK_INPUT_ATTACHMENT_SOURCES = frozenset(
    {"workflow-start-step-attachment", "workflow-start"}
)
_RESERVED_INPUT_ATTACHMENT_PREFIXES = (
    "inputs/",
    "/inputs/",
    ".moonmind/inputs/",
    "/.moonmind/inputs/",
)
_NORMALIZED_RESERVED_INPUT_ATTACHMENT_PREFIXES: frozenset[str]
# Dashboard evidence collections, by link-type prefix. An artifact with any
# report or observability link is listed there, not under "artifacts".
COLLECTION_CATEGORY_LINK_PREFIXES: dict[str, tuple[str, ...]] = {
    "artifacts": (),
    "reports": ("report.",),
    "observability": (
        "output.logs",
        "debug.",
        "observability.",
        "runtime.stderr",
        "runtime.diagnostics",
    ),
}

class TemporalArtifactError(Exception):
    """Base class for Temporal artifact service errors."""

    retryable = False

class TemporalArtifactNotFoundError(TemporalArtifactError):
    """Raised when a requested artifact does not exist."""

    def __init__(self, artifact_id: str) -> None:
        super().__init__(f"Artifact {artifact_id} was not found")
        self.artifact_id = artifact_id

class TemporalArtifactExpiredError(TemporalArtifactNotFoundError):
    """A missing artifact old enough for lifecycle retention to have reclaimed it.

    Reclaimed tombstones leave no row, so the explanation is derived from the
    creation time encoded in the artifact ID rather than from a per-artifact
    audit record that would grow without bound.
    """

    def __init__(self, artifact_id: str, *, created_at: datetime) -> None:
        super().__init__(artifact_id)
        self.created_at = created_at
        self.args = (
            f"Artifact {artifact_id} was not found: it was created at "
            f"{created_at.isoformat(timespec='seconds')}, beyond the metadata "
            "retention horizon, so it most likely expired and its metadata "
            "was reclaimed after its content was deleted",
        )

class TemporalArtifactStateError(TemporalArtifactError):
    """Raised when an operation is invalid for current artifact state."""


class TemporalArtifactReadbackError(TemporalArtifactStateError):
    """The remote publication differs from the candidate or locked row."""


class TemporalArtifactValidationError(TemporalArtifactError):
    """Raised when an artifact request is malformed or exceeds policy."""

class TemporalArtifactAuthorizationError(TemporalArtifactError):
    """Raised when principal is not permitted to access an artifact."""


@dataclass(frozen=True, init=False)
class ArtifactAccessContext:
    """Read authority issued by a trusted admission owner, never a payload.

    Creator strings remain provenance. Operator admission, a service reading
    its own records, and a verified execution delegation are distinct grants.
    This object stays process-local; Activities rebind it to their real identity.
    """

    principal: str
    execution_principal: str | None
    is_operator: bool
    admission: Any  # The admitted HTTP caller, or None for a machine.
    operator_recovery: bool
    admitted_inputs: frozenset[str]
    _recorded_publication_inputs: frozenset[str]

    @classmethod
    def _issue(cls, principal, execution=None, *, admission=None, recovery=False):
        principal = str(principal or "").strip()
        if not principal:
            raise TemporalArtifactAuthorizationError(
                "artifact access identity required"
            )
        context = object.__new__(cls)
        for name, value in (
            ("principal", principal),
            ("execution_principal", execution),
            ("is_operator", admission is not None),
            ("admission", admission),
            ("operator_recovery", recovery),
            ("admitted_inputs", frozenset()),
            ("_recorded_publication_inputs", frozenset()),
        ):
            object.__setattr__(context, name, value)
        return context

    def _with_verified_inputs(
        self, artifact_ids: Iterable[str]
    ) -> "ArtifactAccessContext":
        """Read the immutable closure the existing persisted-plan owner verified.

        Used by that owner before it installs durable execution links. This
        grants metadata/ordinary bytes only, not restricted raw or recovery.
        A ref or digest supplied by an Activity payload is not this proof.
        """
        context = self._issue(
            self.principal,
            self.execution_principal,
            admission=self.admission,
            recovery=self.operator_recovery,
        )
        object.__setattr__(
            context, "admitted_inputs", self.admitted_inputs | frozenset(artifact_ids)
        )
        object.__setattr__(
            context, "_recorded_publication_inputs", self._recorded_publication_inputs
        )
        return context

    def _with_recorded_publication_inputs(
        self, artifact_ids: Iterable[str]
    ) -> "ArtifactAccessContext":
        """Translate a verified v1 API-start receipt into its exact input rights.

        Only the publication admission decoder uses this before persisting the
        existing execution links. No creator, payload principal, operator role,
        recovery grant or quarantine exception is inferred from that receipt.
        """
        if self.execution_principal is None or self.is_operator:
            raise TemporalArtifactAuthorizationError(
                "recorded publication requires its execution"
            )
        ids = frozenset(artifact_ids)
        context = self._with_verified_inputs(ids)
        object.__setattr__(
            context,
            "_recorded_publication_inputs",
            self._recorded_publication_inputs | ids,
        )
        return context

    @property
    def candidates(self) -> frozenset[str]:
        # A service identity on an execution context is accounting provenance,
        # not a second grant to every artifact that service ever produced.
        return frozenset((self.execution_principal or self.principal,))

    @classmethod
    def for_service(cls, principal: str) -> "ArtifactAccessContext":
        """A trusted service owner reading its own artifacts, without escalation."""
        if TemporalArtifactService._is_instance_operator_principal(principal):
            raise TemporalArtifactAuthorizationError(
                "operator reads require operator admission"
            )
        if str(principal).startswith("workflow:"):
            raise TemporalArtifactAuthorizationError(
                "workflow reads require execution admission"
            )
        return cls._issue(principal)

    @classmethod
    def for_execution(
        cls, workflow_id: str, *, principal: str = "service:temporal-artifacts"
    ) -> "ArtifactAccessContext":
        """Bind the execution already verified by the calling admission owner."""
        workflow_id = str(workflow_id or "").strip()
        if not workflow_id:
            raise TemporalArtifactAuthorizationError(
                "admitted artifact execution required"
            )
        # The supplied principal is provenance only; candidates contains just
        # this verified execution, and never grants an operator/service role.
        return cls._issue(principal, f"workflow:{workflow_id}")

    @classmethod
    def for_activity(
        cls, *, principal: str = "service:temporal-artifacts"
    ) -> "ArtifactAccessContext":
        from temporalio import activity

        if not activity.in_activity():
            raise TemporalArtifactAuthorizationError(
                "artifact read requires Activity admission"
            )
        return cls.for_execution(activity.info().workflow_id, principal=principal)

    @classmethod
    def for_operator(
        cls, admission, *, recovery: bool = False
    ) -> "ArtifactAccessContext":
        from moonmind.security.operator_admission import OperatorAdmission

        if not isinstance(admission, OperatorAdmission):
            raise TemporalArtifactAuthorizationError(
                "artifact read requires operator admission"
            )
        return cls._issue(admission.owner_id, admission=admission, recovery=recovery)

    @staticmethod
    def require(context: "ArtifactAccessContext") -> "ArtifactAccessContext":
        if not isinstance(context, ArtifactAccessContext):
            raise TemporalArtifactAuthorizationError(
                "trusted artifact access context required"
            )
        return context


class TemporalArtifactUnavailableError(TemporalArtifactError):
    """A dependency failed to establish authority or serve retained bytes."""

    retryable = True

    def __init__(self, artifact_id: str, *, dependency: str, operation: str) -> None:
        self.artifact_id = artifact_id
        self.dependency = dependency
        self.operation = operation
        self.code = f"artifact_{dependency}_unavailable"
        super().__init__(f"Artifact {dependency} is temporarily unavailable")


class TemporalArtifactStorageFullError(TemporalArtifactUnavailableError):
    """The storage transport has no free space; it returns after a cleanup.

    It stays an unavailability so every owner waits it out the same way, but
    keeps its own code so diagnostics say "disk full" instead of a vague outage.
    """

    def __init__(self, artifact_id: str, *, operation: str) -> None:
        super().__init__(artifact_id, dependency="storage", operation=operation)
        self.code = "artifact_storage_full"

    def __str__(self) -> str:
        return "Artifact storage is full (disk full)"


#: MinIO reports a full drive as ``XMinioStorageFull`` with HTTP 507.
_STORAGE_FULL_CODES = frozenset(
    {"XMinioStorageFull", "StorageFull", "InsufficientStorage"}
)

class TemporalArtifactStorageAccessError(TemporalArtifactError):
    """The storage transport rejected its configured access, not the reader."""

    code = "artifact_storage_forbidden"

    def __init__(self, artifact_id: str, *, operation: str) -> None:
        self.artifact_id = artifact_id
        self.operation = operation
        super().__init__("Artifact storage access was rejected")

class TemporalArtifactBytesMissingError(TemporalArtifactStateError):
    """The storage transport confirmed that the requested object is absent."""

    code = "artifact_bytes_missing"

    def __init__(
        self, artifact_id: str, *, operation: str, message: str | None = None
    ) -> None:
        self.artifact_id = artifact_id
        self.operation = operation
        # This text becomes the run's failure. The worker log that also names
        # the artifact is gone once its container is recreated.
        super().__init__(
            message
            or "artifact bytes are missing" + (f": {artifact_id}" if artifact_id else "")
        )


def _artifact_authority_boundary(function):
    """Classify database failures at repository operations, never blob I/O."""
    @functools.wraps(function)
    async def wrapped(self, *args, **kwargs):
        try:
            return await function(self, *args, **kwargs)
        except (OperationalError, InterfaceError, DisconnectionError, SQLTimeoutError,
                ConnectionError, TimeoutError) as exc:
            artifact = kwargs.get("artifact") or (args[0] if args else None)
            if isinstance(artifact, list) and len(artifact) == 1:
                artifact = artifact[0]  # A bulk reader asked about one artifact.
            artifact_id = kwargs.get("artifact_id") or (
                artifact if isinstance(artifact, str) else getattr(artifact, "artifact_id", "")
            )
            raise TemporalArtifactUnavailableError(
                artifact_id, dependency="authority", operation=function.__name__
            ) from exc
    return wrapped


def _raise_storage_error(exc: Exception, *, artifact_id: str, operation: str, read: bool = False) -> NoReturn:
    """Translate only known storage outcomes; unknown errors retain their type."""
    missing = read and isinstance(exc, FileNotFoundError)
    denied = isinstance(exc, PermissionError)
    unavailable = isinstance(exc, (ConnectionError, TimeoutError, S3ConnectionError, ReadTimeoutError))
    full = False
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", ""))
        missing = read and code in {"NoSuchKey", "NotFound", "404"}
        denied = code in {"AccessDenied", "403", "InvalidAccessKeyId", "SignatureDoesNotMatch", "ExpiredToken", "InvalidToken"}
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
        full = code in _STORAGE_FULL_CODES or status == 507
        # IncompleteBody: the store got fewer bytes than declared, so nothing
        # was written and the same bytes can be sent again.
        unavailable = code in {"SlowDown", "RequestTimeout", "RequestTimeoutException", "IncompleteBody", "InternalError", "InternalFailure", "ServiceUnavailable", "Throttling", "NoSuchBucket"} or status == 429 or status >= 500
    if missing:
        raise TemporalArtifactBytesMissingError(artifact_id, operation=operation) from exc
    if denied:
        raise TemporalArtifactStorageAccessError(artifact_id, operation=operation) from exc
    if full:
        raise TemporalArtifactStorageFullError(
            artifact_id, operation=operation
        ) from exc
    if unavailable:
        raise TemporalArtifactUnavailableError(
            artifact_id, dependency="storage", operation=operation
        ) from exc
    raise exc


@contextmanager
def _closing_artifact_stream(stream):
    try:
        yield stream
    except BaseException as primary:
        try:
            stream.close()
        except BaseException as cleanup:
            primary.add_note(f"Artifact stream close also failed: {type(cleanup).__name__}")
            logger.warning("Artifact stream close failed cleanup_type=%s", type(cleanup).__name__)
        raise
    else:
        stream.close()

def _is_retryable_single_put_read_error(exc: Exception) -> bool:
    if isinstance(exc, (FileNotFoundError, KeyError)):
        return True
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", ""))
        return code in _SINGLE_PUT_READ_RETRYABLE_S3_ERROR_CODES
    return False

@dataclass(slots=True, frozen=True)
class ExecutionRef:
    """Execution linkage used by Temporal artifacts."""

    namespace: str
    workflow_id: str
    run_id: str
    link_type: str
    label: str | None = None
    created_by_activity_type: str | None = None
    created_by_worker: str | None = None

@dataclass(slots=True, frozen=True)
class ArtifactRef:
    """Canonical ArtifactRef payload passed to workflows/activities."""

    artifact_ref_v: int
    artifact_id: str
    sha256: str | None
    size_bytes: int | None
    content_type: str | None
    encryption: str

@dataclass(slots=True, frozen=True)
class ArtifactUploadDescriptor:
    """Upload descriptor returned by create endpoint."""

    mode: str
    upload_url: str | None
    upload_id: str | None
    expires_at: datetime
    max_size_bytes: int
    required_headers: dict[str, str]

@dataclass(slots=True, frozen=True)
class ArtifactReadPolicy:
    """Resolved read policy metadata for UI-safe reads."""

    raw_access_allowed: bool
    preview_artifact_ref: ArtifactRef | None
    default_read_ref: ArtifactRef

# One hourly Activity window, including queue time and retries. Its recorded
# timeouts leave headroom for the final page and result delivery.
LIFECYCLE_SWEEP_TIME_BUDGET = timedelta(minutes=40)

@dataclass(slots=True, frozen=True)
class LifecycleSweepSummary:
    """Lifecycle sweep results."""

    run_id: str
    expired_candidate_count: int
    soft_deleted_count: int
    hard_deleted_count: int
    skipped_in_use_count: int = 0
    reconciled_deletion_count: int = 0
    pruned_claim_count: int = 0
    hard_delete_candidate_count: int = 0
    pages: int = 1
    # False when expired, soft-deleted, deletion-intent or purge work remains
    # for the next pass.
    drained: bool = True
    # Tombstones past the purge horizon whose metadata was examined, reclaimed,
    # withheld by a protection (pin, live claim, active journal or remediation
    # context), or handed back to deletion reconciliation because the object
    # was still present or the store could not report it.
    purge_candidate_count: int = 0
    purged_count: int = 0
    purged_link_count: int = 0
    purge_protected_count: int = 0
    purge_unconfirmed_count: int = 0
    purge_error_count: int = 0

@dataclass(slots=True, frozen=True)
class _StorageLifecycleConfig:
    hard_delete_after: timedelta
    purge_after: timedelta

def _encode_base32(value: int, length: int) -> str:
    chars = ["0"] * length
    for idx in range(length - 1, -1, -1):
        chars[idx] = _CROCKFORD_BASE32[value & 0x1F]
        value >>= 5
    return "".join(chars)

def generate_artifact_id(now: datetime | None = None) -> str:
    """Return an opaque ``art_<ULID>`` identifier."""

    timestamp = int((now or datetime.now(UTC)).timestamp() * 1000)
    timestamp_bits = timestamp & ((1 << 48) - 1)
    random_bits = secrets.randbits(80)
    ulid_value = (timestamp_bits << 80) | random_bits
    ulid = _encode_base32(ulid_value, 26)
    return f"art_{ulid}"

def artifact_id_created_at(artifact_id: str) -> datetime | None:
    """Return the creation time encoded in an ``art_<ULID>`` ID, if any."""

    ulid = artifact_id[4:] if artifact_id.startswith("art_") else ""
    if len(ulid) != 26:
        return None
    value = 0
    for char in ulid.upper():
        index = _CROCKFORD_BASE32.find(char)
        if index < 0:
            return None
        value = (value << 5) | index
    try:
        return datetime.fromtimestamp((value >> 80) / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None

def _missing_artifact_error(artifact_id: str) -> TemporalArtifactNotFoundError:
    # Purge requires hard deletion past the horizon, so an artifact created
    # within the horizon cannot have been reclaimed.
    created_at = artifact_id_created_at(artifact_id)
    horizon = timedelta(
        seconds=settings.workflow.temporal_artifact_lifecycle_purge_after_seconds
    )
    if created_at is not None and created_at <= datetime.now(UTC) - horizon:
        return TemporalArtifactExpiredError(artifact_id, created_at=created_at)
    return TemporalArtifactNotFoundError(artifact_id)

def _validate_sha256(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    if not normalized:
        return None
    if not re.fullmatch(r"[0-9a-f]{64}", normalized):
        raise TemporalArtifactValidationError(
            "sha256 must be a 64-character hex string"
        )
    return normalized

def _derive_retention(
    explicit: db_models.TemporalArtifactRetentionClass | None,
    link_type: str | None,
) -> db_models.TemporalArtifactRetentionClass:
    if explicit is not None:
        return explicit
    link = (link_type or "").strip().lower()
    if link in {
        "report.primary",
        "report.summary",
        "report.appendix",
        "report.findings_index",
        "report.export",
        "review.set",
    }:
        return db_models.TemporalArtifactRetentionClass.LONG
    if link in {"report.structured", "report.evidence"}:
        return db_models.TemporalArtifactRetentionClass.STANDARD
    if link in {
        "output.logs",
        "debug.trace",
        "debug.skill_resolution_trace",
        "runtime.stdout",
        "runtime.stderr",
        "runtime.merged_logs",
        "runtime.diagnostics",
        "runtime.omnigent.sse.raw",
        "runtime.omnigent.sse.normalized",
    }:
        return db_models.TemporalArtifactRetentionClass.EPHEMERAL
    if link in {"input.instructions", "input.plan", "input.manifest"}:
        return db_models.TemporalArtifactRetentionClass.STANDARD
    if link in {"output.primary", "output.patch", "output.summary"}:
        return db_models.TemporalArtifactRetentionClass.STANDARD
    return db_models.TemporalArtifactRetentionClass.STANDARD

def _strongest_retention_class(
    values: Iterable[db_models.TemporalArtifactRetentionClass],
) -> db_models.TemporalArtifactRetentionClass:
    rank = {
        db_models.TemporalArtifactRetentionClass.EPHEMERAL: 0,
        db_models.TemporalArtifactRetentionClass.STANDARD: 1,
        db_models.TemporalArtifactRetentionClass.LONG: 2,
        db_models.TemporalArtifactRetentionClass.PINNED: 3,
    }
    return max(
        values,
        key=lambda value: rank[value],
        default=db_models.TemporalArtifactRetentionClass.STANDARD,
    )

def _normalized_content_type(value: object | None) -> str:
    return str(value or "").split(";", 1)[0].strip().lower()

def _allowed_input_attachment_content_types() -> set[str]:
    configured = {
        _normalized_content_type(item)
        for item in settings.workflow.agent_job_attachment_allowed_content_types
    }
    configured.discard("")
    configured.discard("image/svg+xml")
    return configured or set(DEFAULT_ATTACHMENT_CONTENT_TYPES)

def _is_task_input_attachment_metadata(metadata: Mapping[str, Any]) -> bool:
    source = str(metadata.get("source") or "").strip().lower()
    attachment_kind = str(metadata.get("attachmentKind") or "").strip().lower()
    return source in _TASK_INPUT_ATTACHMENT_SOURCES or attachment_kind == "input"

def _normalize_reserved_input_attachment_path(raw_path: str) -> str:
    path = raw_path.strip().replace("\\", "/").lower()
    is_absolute = path.startswith("/")
    parts: list[str] = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    normalized = "/".join(parts)
    if is_absolute:
        normalized = f"/{normalized}" if normalized else "/"
    if normalized and not normalized.endswith("/"):
        normalized = f"{normalized}/"
    return normalized

_NORMALIZED_RESERVED_INPUT_ATTACHMENT_PREFIXES = frozenset(
    _normalize_reserved_input_attachment_path(prefix)
    for prefix in _RESERVED_INPUT_ATTACHMENT_PREFIXES
)

def _assert_not_reserved_input_attachment_metadata(
    metadata: Mapping[str, Any] | None,
) -> None:
    source = dict(metadata or {})
    for key in (
        "artifact_path",
        "artifactPath",
        "path",
        "relative_path",
        "relativePath",
        "workspacePath",
        "workspace_path",
        "name",
    ):
        raw_value = source.get(key)
        if not isinstance(raw_value, str):
            continue
        candidate = _normalize_reserved_input_attachment_path(raw_value)
        if not candidate:
            continue
        if any(
            candidate.startswith(prefix)
            for prefix in _NORMALIZED_RESERVED_INPUT_ATTACHMENT_PREFIXES
        ):
            raise TemporalArtifactValidationError(
                "worker artifact uploads may not target the reserved input attachment namespace"
            )

def _validate_attachment_payload(
    *,
    content_type: str | None,
    payload: bytes,
) -> None:
    normalized = _normalized_content_type(content_type)
    if normalized == "image/svg+xml":
        raise TemporalArtifactValidationError("image/svg+xml is not supported")
    allowed = _allowed_input_attachment_content_types()
    if normalized not in allowed:
        supported = ", ".join(sorted(allowed))
        raise TemporalArtifactValidationError(
            f"unsupported attachment content type {normalized or '<missing>'}; "
            f"supported types: {supported}"
        )
    if normalized == "image/png" and not payload.startswith(b"\x89PNG\r\n\x1a\n"):
        raise TemporalArtifactValidationError("image/png signature validation failed")
    if normalized == "image/jpeg" and not payload.startswith(b"\xff\xd8\xff"):
        raise TemporalArtifactValidationError("image/jpeg signature validation failed")
    if normalized == "image/webp" and (
        len(payload) < 12 or not payload.startswith(b"RIFF") or payload[8:12] != b"WEBP"
    ):
        raise TemporalArtifactValidationError("image/webp signature validation failed")
    if normalized.startswith("text/"):
        # The text counterpart of image signature sniffing.
        try:
            payload.decode("utf-8")
        except UnicodeDecodeError:
            valid = False
        else:
            valid = b"\x00" not in payload
        if not valid:
            raise TemporalArtifactValidationError(
                f"{normalized} attachment must be UTF-8 text"
            )

def _requires_image_payload_validation(
    *, content_type: str | None, metadata: Mapping[str, Any] | None
) -> bool:
    normalized = _normalized_content_type(content_type)
    return _is_task_input_attachment_metadata(metadata or {}) or normalized.startswith(
        "image/"
    )

def _expires_at_for_retention(
    retention_class: db_models.TemporalArtifactRetentionClass,
    now: datetime,
    *,
    retention_days: int | None = None,
) -> datetime | None:
    """Return when an artifact expires.

    A chosen period replaces the standard one and can shorten, never extend,
    the ephemeral one. Reports and pins keep their own lifetime.
    """
    if retention_class is db_models.TemporalArtifactRetentionClass.PINNED:
        return None
    if retention_class is db_models.TemporalArtifactRetentionClass.EPHEMERAL:
        return now + timedelta(days=min(7, retention_days or 7))
    if retention_class is db_models.TemporalArtifactRetentionClass.LONG:
        return now + timedelta(days=180)
    return now + timedelta(days=retention_days or 30)

def _chosen_retention_days(artifact: db_models.TemporalArtifact) -> int | None:
    """Return the period recorded when the artifact was created, if any."""
    return (artifact.metadata_json or {}).get(_RETENTION_DAYS_METADATA_KEY)

def build_artifact_ref(artifact: db_models.TemporalArtifact) -> ArtifactRef:
    """Map DB metadata to ArtifactRef contract."""

    return ArtifactRef(
        artifact_ref_v=1,
        artifact_id=artifact.artifact_id,
        sha256=artifact.sha256,
        size_bytes=artifact.size_bytes,
        content_type=artifact.content_type,
        encryption=artifact.encryption.value,
    )

_PENDING_WRITE_PREFIX = "_moonmind/pending-writes/"
_PENDING_WRITE_SETTLE = timedelta(hours=24)
_TRUSTED_PUT_MAX_BYTES = 5 * 1024**3


def _run_in_storage_executor(executor, function, *args):
    """Run blocking storage work under the awaiting task's I/O attribution."""

    context = contextvars.copy_context()
    return asyncio.get_running_loop().run_in_executor(
        executor, functools.partial(context.run, function, *args)
    )


async def _settled_storage_call(operation):
    """Do not let cancellation release DB fencing before a thread finishes."""
    future = _run_in_storage_executor(None, operation)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError as primary:
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                continue
            except Exception:  # noqa: BLE001 - drain the original cancelled operation
                break
        try:
            future.result()
        except BaseException as cleanup:  # noqa: BLE001
            primary.add_note(f"Storage operation ended with {type(cleanup).__name__}")
        raise


class TemporalArtifactStore:
    """Storage adapter contract for artifact bytes."""

    @property
    def backend(self) -> db_models.TemporalArtifactStorageBackend:
        raise NotImplementedError

    @property
    def supports_multipart(self) -> bool:
        return False

    def build_storage_key(
        self, *, namespace: str, artifact_id: str, now: datetime
    ) -> str:
        raise NotImplementedError

    def build_content_addressed_storage_key(
        self,
        *,
        namespace: str,
        scope: str,
        sha256: str,
    ) -> str:
        """Return one immutable blob key shared by equivalent logical artifacts."""

        safe_namespace = namespace.strip().replace("\\", "/").strip("/") or "default"
        if ".." in safe_namespace.split("/"):
            raise TemporalArtifactValidationError(
                "namespace must not contain traversal"
            )
        safe_scope = scope.strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", safe_scope):
            raise TemporalArtifactValidationError(
                "content-addressed scope must be a lowercase storage segment"
            )
        digest = _validate_sha256(sha256)
        if digest is None:
            raise TemporalArtifactValidationError(
                "content-addressed storage requires sha256"
            )
        return (
            f"{safe_namespace}/blobs/{safe_scope}/sha256/"
            f"{digest[:2]}/{digest}"
        )

    def pending_write_keys(self, *, limit: int, after: str | None = None) -> list[str]:
        """List one bounded oldest-first page for the existing lifecycle owner."""
        return []

    def pending_writes_exist(self) -> bool:
        return bool(self.pending_write_keys(limit=1))

    supports_pending_writes = False

    def record_pending_write(self, *, artifact_id: str, storage_key: str) -> str:
        if not self.supports_pending_writes:
            raise TemporalArtifactValidationError(
                "Storage cannot recover caller-owned uploads"
            )
        marker = {
            "version": 1,
            "artifactId": artifact_id,
            "storageKey": storage_key,
            "createdAt": datetime.now(UTC).isoformat(),
        }
        payload = json.dumps(marker, sort_keys=True, separators=(",", ":")).encode()
        key = (
            _PENDING_WRITE_PREFIX
            + datetime.now(UTC).strftime("%Y%m%d%H%M%S%f")
            + "-"
            + hashlib.sha256(payload).hexdigest()
            + ".json"
        )
        self.write_bytes(key, payload, content_type="application/json")
        return key

    def read_pending_write(self, key: str) -> dict[str, Any]:
        if not key.startswith(_PENDING_WRITE_PREFIX) or not key.endswith(".json"):
            raise TemporalArtifactValidationError("Invalid pending-write marker key")
        chunks = []
        size = 0
        for chunk in self.read_chunks(key, chunk_size=4096):
            size += len(chunk)
            if size > 4096:
                raise TemporalArtifactValidationError(
                    "Pending-write marker exceeds bound"
                )
            chunks.append(chunk)
        payload = b"".join(chunks)
        if hashlib.sha256(payload).hexdigest() != key[-69:-5]:
            raise TemporalArtifactValidationError(
                "Invalid pending-write marker identity"
            )
        marker = json.loads(payload)
        artifact_id = marker.get("artifactId", "")
        target = marker.get("storageKey", "")
        path = Path(target)
        if (
            marker.get("version") != 1
            or not re.fullmatch(r"art_[a-zA-Z0-9_-]+", artifact_id)
            or path.is_absolute()
            or ".." in path.parts
            or target.startswith(_PENDING_WRITE_PREFIX)
            or not (
                re.fullmatch(
                    r".+/artifacts/\d{4}/\d{2}/\d{2}/" + re.escape(artifact_id), target
                )
                or re.fullmatch(
                    r".+/blobs/[a-z0-9][a-z0-9._-]{0,63}/sha256/[a-f0-9]{2}/[a-f0-9]{64}",
                    target,
                )
            )
        ):
            raise TemporalArtifactValidationError("Invalid pending-write target")
        created = datetime.fromisoformat(marker["createdAt"])
        if created.tzinfo is None:
            raise TemporalArtifactValidationError("Invalid pending-write timestamp")
        return marker

    def object_matches(
        self,
        storage_key: str,
        *,
        sha256: str,
        size_bytes: int,
    ) -> bool:
        """Return whether stored bytes exactly match the immutable identity."""

        expected_sha256 = _validate_sha256(sha256)
        if expected_sha256 is None or size_bytes < 0:
            raise TemporalArtifactValidationError(
                "stored-object validation requires sha256 and non-negative size_bytes"
            )
        # Artifact digests are content identities, not password hashes.
        digest = hashlib.sha256(usedforsecurity=False)
        observed_size = 0
        try:
            for chunk in self.read_chunks(storage_key):
                observed_size += len(chunk)
                if observed_size > size_bytes:
                    return False
                digest.update(chunk)
        except Exception as exc:
            if not _is_retryable_single_put_read_error(exc):
                raise
            return False
        return observed_size == size_bytes and digest.hexdigest() == expected_sha256

    def write_bytes(
        self, storage_key: str, payload: bytes, *, content_type: str | None
    ) -> None:
        raise NotImplementedError

    def read_bytes(self, storage_key: str) -> bytes:
        raise NotImplementedError

    def read_chunks(
        self, storage_key: str, *, chunk_size: int = _STREAM_CHUNK_BYTES
    ) -> Iterable[bytes]:
        raise NotImplementedError

    def read_path(self, storage_key: str) -> Path:
        raise NotImplementedError

    def delete(self, storage_key: str) -> None:
        raise NotImplementedError

    def object_exists(self, storage_key: str) -> bool:
        """Whether bytes remain at ``storage_key``; raises when unknown."""
        raise NotImplementedError

    def create_multipart_upload(
        self,
        *,
        storage_key: str,
        content_type: str | None,
    ) -> str:
        raise TemporalArtifactValidationError(
            "multipart upload is not supported by storage backend"
        )

    def upload_multipart_part(
        self,
        *,
        storage_key: str,
        upload_id: str,
        part_number: int,
        payload: bytes,
    ) -> str:
        raise TemporalArtifactValidationError(
            "multipart upload is not supported by storage backend"
        )

    def complete_multipart_upload(
        self,
        *,
        storage_key: str,
        upload_id: str,
        parts: list[dict[str, Any]],
    ) -> None:
        raise TemporalArtifactValidationError(
            "multipart upload is not supported by storage backend"
        )

    def abort_multipart_upload(
        self,
        *,
        storage_key: str,
        upload_id: str,
    ) -> None:
        raise TemporalArtifactValidationError(
            "multipart upload is not supported by storage backend"
        )

    def presign_download(
        self,
        *,
        storage_key: str,
        expires_in_seconds: int,
        download_filename: str | None = None,
    ) -> str:
        raise NotImplementedError

# Digests of files a local store wrote or fully read, keyed by absolute path
# and bound to the file's identity. Any write changes ctime, which userspace
# cannot set, so a remembered digest never outlives the bytes it describes.
# Process-wide (stores are created per call) and bounded.
_LOCAL_VERIFIED_LIMIT = 4096
_LOCAL_VERIFIED: OrderedDict[str, tuple[tuple[int, ...], str, int]] = OrderedDict()
_LOCAL_VERIFIED_LOCK = threading.Lock()


class LocalTemporalArtifactStore(TemporalArtifactStore):
    """Filesystem-backed blob store for local development fallback mode."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    @staticmethod
    def _file_identity(path: Path) -> tuple[int, ...] | None:
        try:
            info = path.stat()
        except OSError:
            return None
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def _remember_digest(self, path: Path, sha256: str, size: int) -> None:
        identity = self._file_identity(path)
        if identity is None:
            return
        with _LOCAL_VERIFIED_LOCK:
            _LOCAL_VERIFIED[str(path)] = (identity, sha256, size)
            _LOCAL_VERIFIED.move_to_end(str(path))
            while len(_LOCAL_VERIFIED) > _LOCAL_VERIFIED_LIMIT:
                _LOCAL_VERIFIED.popitem(last=False)

    def object_matches(
        self,
        storage_key: str,
        *,
        sha256: str,
        size_bytes: int,
    ) -> bool:
        expected = _validate_sha256(sha256)
        path = self.resolve_storage_key(storage_key)
        with _LOCAL_VERIFIED_LOCK:
            remembered = _LOCAL_VERIFIED.get(str(path))
        if (
            expected is not None
            and remembered is not None
            and remembered[0] == self._file_identity(path)
        ):
            return remembered[1:] == (expected, size_bytes)
        matches = super().object_matches(
            storage_key, sha256=sha256, size_bytes=size_bytes
        )
        if matches and expected is not None:
            self._remember_digest(path, expected, size_bytes)
        return matches

    @property
    def backend(self) -> db_models.TemporalArtifactStorageBackend:
        return db_models.TemporalArtifactStorageBackend.LOCAL_FS

    def build_storage_key(
        self, *, namespace: str, artifact_id: str, now: datetime
    ) -> str:
        safe_namespace = namespace.strip().replace("\\", "/").strip("/") or "default"
        if ".." in safe_namespace.split("/"):
            raise TemporalArtifactValidationError(
                "namespace must not contain traversal"
            )
        return f"{safe_namespace}/artifacts/{now:%Y/%m/%d}/{artifact_id}"

    def resolve_storage_key(self, storage_key: str) -> Path:
        relative = Path(storage_key)
        if not relative.parts:
            raise TemporalArtifactValidationError("storage key must not be empty")
        if relative.is_absolute() or any(part == ".." for part in relative.parts):
            raise TemporalArtifactValidationError(
                "storage key must be relative and traversal-safe"
            )
        destination = (self.root / relative).resolve()
        resolved_root = self.root.resolve()
        if not destination.is_relative_to(resolved_root):
            raise TemporalArtifactValidationError(
                "storage key resolves outside artifact root"
            )
        return destination

    def write_bytes(
        self, storage_key: str, payload: bytes, *, content_type: str | None
    ) -> None:
        _ = content_type
        destination = self.resolve_storage_key(storage_key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f".{destination.name}.{uuid4().hex}.tmp")
        record_storage_operation("PUT", len(payload))
        try:
            with temporary.open("xb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
            self._remember_digest(
                destination,
                hashlib.sha256(payload, usedforsecurity=False).hexdigest(),
                len(payload),
            )
            directory = destination.parent
            while directory.is_relative_to(self.root.resolve()):
                directory_fd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
                if directory == self.root.resolve():
                    break
                directory = directory.parent
        finally:
            temporary.unlink(missing_ok=True)

    supports_pending_writes = True

    def pending_write_keys(self, *, limit: int, after: str | None = None) -> list[str]:
        record_storage_operation("LIST")
        directory = self.resolve_storage_key(_PENDING_WRITE_PREFIX)
        if not directory.exists():
            return []
        if after is not None and getattr(self, "_pending_write_scan_exhausted", False):
            return []
        iterator = getattr(self, "_pending_write_scan", None)
        if iterator is None:
            self._pending_write_scan_exhausted = False
            iterator = os.scandir(directory)
            self._pending_write_scan = iterator
        keys = []
        for _ in range(max(1, limit)):
            entry = next(iterator, None)
            if entry is None:
                iterator.close()
                self._pending_write_scan = None
                self._pending_write_scan_exhausted = True
                break
            # Include malformed entries in the bounded page, without trusting
            # them as target paths. Validation reports them, then scanning moves on.
            keys.append(_PENDING_WRITE_PREFIX + entry.name)
        return keys

    def pending_writes_exist(self) -> bool:
        directory = self.resolve_storage_key(_PENDING_WRITE_PREFIX)
        if not directory.exists():
            return False
        with os.scandir(directory) as entries:
            return next(entries, None) is not None

    def read_bytes(self, storage_key: str) -> bytes:
        payload = self.resolve_storage_key(storage_key).read_bytes()
        record_storage_operation("GET", len(payload))
        return payload

    def read_chunks(
        self, storage_key: str, *, chunk_size: int = _STREAM_CHUNK_BYTES
    ) -> Iterable[bytes]:
        path = self.resolve_storage_key(storage_key)
        read = 0
        try:
            with path.open("rb") as handle:
                while True:
                    chunk = handle.read(chunk_size)
                    if not chunk:
                        break
                    read += len(chunk)
                    yield chunk
        finally:
            record_storage_operation("GET", read)

    def read_path(self, storage_key: str) -> Path:
        path = self.resolve_storage_key(storage_key)
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        record_storage_operation("GET", size)
        return path

    def delete(self, storage_key: str) -> None:
        record_storage_operation("DELETE")
        self.resolve_storage_key(storage_key).unlink(missing_ok=True)

    def object_exists(self, storage_key: str) -> bool:
        record_storage_operation("HEAD")
        return self.resolve_storage_key(storage_key).exists()

    def presign_download(
        self,
        *,
        storage_key: str,
        expires_in_seconds: int,
        download_filename: str | None = None,
    ) -> str:
        _ = storage_key, expires_in_seconds, download_filename
        return ""

class S3TemporalArtifactStore(TemporalArtifactStore):
    """S3-compatible artifact adapter for local and external object stores."""

    def __init__(
        self,
        *,
        endpoint_url: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        region_name: str,
        use_ssl: bool,
        public_endpoint_url: str | None = None,
    ) -> None:
        if not endpoint_url.strip() or not bucket.strip():
            raise TemporalArtifactValidationError(
                "S3 backend requires endpoint URL and bucket"
            )
        if not access_key_id.strip() or not secret_access_key.strip():
            raise TemporalArtifactValidationError(
                "S3 backend requires access key and secret"
            )

        self._bucket = bucket.strip()
        self._client_kwargs = {
            "service_name": "s3",
            "endpoint_url": endpoint_url.strip(),
            "aws_access_key_id": access_key_id.strip(),
            "aws_secret_access_key": secret_access_key.strip(),
            "region_name": region_name.strip() or "us-east-1",
            "use_ssl": bool(use_ssl),
        }
        self._public_endpoint = (
            self._normalize_public_endpoint(public_endpoint_url)
        )
        self._client_local = threading.local()
        self._ensure_bucket_exists()

    @property
    def _client(self):
        client = getattr(self._client_local, "client", None)
        if client is None:
            client = boto3.client(**self._client_kwargs)
            self._client_local.client = client
        return client

    @property
    def _write_client(self):
        client = getattr(self._client_local, "write_client", None)
        if client is None:
            client = boto3.client(
                **self._client_kwargs,
                config=S3ClientConfig(
                    connect_timeout=10,
                    read_timeout=60,
                    retries={"total_max_attempts": 3, "mode": "standard"},
                ),
            )
            self._client_local.write_client = client
        return client

    supports_pending_writes = True

    def pending_write_keys(self, *, limit: int, after: str | None = None) -> list[str]:
        record_storage_operation("LIST")
        response = self._client.list_objects_v2(
            Bucket=self._bucket,
            Prefix=_PENDING_WRITE_PREFIX,
            MaxKeys=min(1000, max(1, limit)),
            **({"StartAfter": after} if after else {}),
        )
        return [entry["Key"] for entry in response.get("Contents", [])]

    @property
    def backend(self) -> db_models.TemporalArtifactStorageBackend:
        return db_models.TemporalArtifactStorageBackend.S3

    @property
    def supports_multipart(self) -> bool:
        return True

    def _ensure_bucket_exists(self) -> None:
        try:
            record_storage_operation("HEAD")
            self._client.head_bucket(Bucket=self._bucket)
            return
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code not in {"404", "NoSuchBucket", "NotFound"}:
                raise
        try:
            self._client.create_bucket(Bucket=self._bucket)
        except ClientError:
            # Services of a fresh install race to create the bucket. Losing
            # that race is fine once the bucket is reachable; otherwise the
            # original creation error stands.
            try:
                self._client.head_bucket(Bucket=self._bucket)
            except ClientError:
                pass
            else:
                return
            raise

    @staticmethod
    def _normalize_public_endpoint(
        public_endpoint_url: str | None,
    ) -> Any | None:
        if not public_endpoint_url:
            return None
        candidate = public_endpoint_url.strip()
        if not candidate:
            return None
        parsed = urlsplit(candidate)
        if not parsed.scheme or not parsed.netloc:
            raise TemporalArtifactValidationError(
                "TEMPORAL_ARTIFACT_S3_PUBLIC_ENDPOINT must be a full URL with scheme and host."
            )
        return parsed

    def _rewrite_presigned_url(self, url: str) -> str:
        if self._public_endpoint is None:
            return url
        try:
            parsed = urlsplit(url)
            public_path = self._public_endpoint.path.rstrip("/")
            artifact_path = parsed.path
            if public_path:
                if not public_path.startswith("/"):
                    public_path = f"/{public_path}"
                if not artifact_path.startswith("/"):
                    artifact_path = f"/{artifact_path}"
                artifact_path = f"{public_path}{artifact_path}"
            return urlunsplit(
                (
                    self._public_endpoint.scheme,
                    self._public_endpoint.netloc,
                    artifact_path,
                    parsed.query,
                    parsed.fragment,
                )
            )
        except Exception:
            return url

    def build_storage_key(
        self, *, namespace: str, artifact_id: str, now: datetime
    ) -> str:
        safe_namespace = namespace.strip().replace("\\", "/").strip("/") or "default"
        if ".." in safe_namespace.split("/"):
            raise TemporalArtifactValidationError(
                "namespace must not contain traversal"
            )
        return f"{safe_namespace}/artifacts/{now:%Y/%m/%d}/{artifact_id}"

    def write_bytes(
        self, storage_key: str, payload: bytes, *, content_type: str | None
    ) -> None:
        kwargs: dict[str, Any] = {
            "Bucket": self._bucket,
            "Key": storage_key,
            "Body": payload,
            # The server verifies and keeps this SHA-256, so a later HEAD can
            # prove the stored bytes without reading them back.
            "ChecksumAlgorithm": "SHA256",
        }
        if content_type:
            kwargs["ContentType"] = content_type
        record_storage_operation("PUT", len(payload))
        self._write_client.put_object(**kwargs)

    def read_bytes(self, storage_key: str) -> bytes:
        response = self._client.get_object(Bucket=self._bucket, Key=storage_key)
        with _closing_artifact_stream(response["Body"]) as stream:
            payload = stream.read()
        record_storage_operation("GET", len(payload))
        return payload

    def object_matches(
        self,
        storage_key: str,
        *,
        sha256: str,
        size_bytes: int,
    ) -> bool:
        expected_sha256 = _validate_sha256(sha256)
        if expected_sha256 is None or size_bytes < 0:
            raise TemporalArtifactValidationError(
                "stored-object validation requires sha256 and non-negative size_bytes"
            )
        record_storage_operation("HEAD")
        try:
            response = self._client.head_object(
                Bucket=self._bucket, Key=storage_key, ChecksumMode="ENABLED"
            )
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in _SINGLE_PUT_READ_RETRYABLE_S3_ERROR_CODES:
                return False
            raise
        if int(response.get("ContentLength", -1)) != size_bytes:
            return False
        # A whole-object SHA-256 the server verified at write time identifies
        # the stored bytes. Multipart (composite "-N") or absent checksums
        # leave only a full read as proof.
        stored = str(response.get("ChecksumSHA256") or "")
        if stored and "-" not in stored:
            return stored == base64.b64encode(bytes.fromhex(expected_sha256)).decode()
        return super().object_matches(
            storage_key,
            sha256=sha256,
            size_bytes=size_bytes,
        )

    def read_chunks(
        self, storage_key: str, *, chunk_size: int = _STREAM_CHUNK_BYTES
    ) -> Iterable[bytes]:
        response = self._client.get_object(Bucket=self._bucket, Key=storage_key)
        read = 0
        try:
            with _closing_artifact_stream(response["Body"]) as stream:
                for chunk in stream.iter_chunks(chunk_size):
                    if chunk:
                        read += len(chunk)
                        yield chunk
        finally:
            record_storage_operation("GET", read)

    def read_path(self, storage_key: str) -> Path:
        raise TemporalArtifactValidationError(
            "read_path is unavailable for S3-backed artifacts"
        )

    def delete(self, storage_key: str) -> None:
        record_storage_operation("DELETE")
        self._client.delete_object(Bucket=self._bucket, Key=storage_key)

    def object_exists(self, storage_key: str) -> bool:
        record_storage_operation("HEAD")
        try:
            self._client.head_object(Bucket=self._bucket, Key=storage_key)
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in _SINGLE_PUT_READ_RETRYABLE_S3_ERROR_CODES:
                return False
            raise
        return True

    def create_multipart_upload(
        self,
        *,
        storage_key: str,
        content_type: str | None,
    ) -> str:
        params: dict[str, Any] = {
            "Bucket": self._bucket,
            "Key": storage_key,
        }
        if content_type:
            params["ContentType"] = content_type
        record_storage_operation("PUT")
        response = self._client.create_multipart_upload(**params)
        upload_id = response.get("UploadId")
        if not upload_id:
            raise TemporalArtifactStateError("multipart upload initialization failed")
        return str(upload_id)

    def upload_multipart_part(
        self,
        *,
        storage_key: str,
        upload_id: str,
        part_number: int,
        payload: bytes,
    ) -> str:
        record_storage_operation("PUT", len(payload))
        response = self._client.upload_part(
            Bucket=self._bucket,
            Key=storage_key,
            UploadId=upload_id,
            PartNumber=part_number,
            Body=payload,
        )
        etag = str(response.get("ETag") or "").strip()
        if not etag:
            raise TemporalArtifactStateError(
                "multipart part upload did not return an etag"
            )
        return etag

    def complete_multipart_upload(
        self,
        *,
        storage_key: str,
        upload_id: str,
        parts: list[dict[str, Any]],
    ) -> None:
        if not parts:
            raise TemporalArtifactValidationError(
                "parts are required to complete multipart upload"
            )
        normalized_parts: list[dict[str, Any]] = []
        for item in parts:
            etag = str(item.get("etag") or "").strip()
            part_number = int(item.get("part_number"))
            if not etag:
                raise TemporalArtifactValidationError("multipart part etag is required")
            normalized_parts.append({"ETag": etag, "PartNumber": part_number})
        normalized_parts.sort(key=lambda row: row["PartNumber"])

        record_storage_operation("PUT")
        self._client.complete_multipart_upload(
            Bucket=self._bucket,
            Key=storage_key,
            UploadId=upload_id,
            MultipartUpload={"Parts": normalized_parts},
        )

    def abort_multipart_upload(
        self,
        *,
        storage_key: str,
        upload_id: str,
    ) -> None:
        record_storage_operation("DELETE")
        self._client.abort_multipart_upload(
            Bucket=self._bucket,
            Key=storage_key,
            UploadId=upload_id,
        )

    def presign_download(
        self,
        *,
        storage_key: str,
        expires_in_seconds: int,
        download_filename: str | None = None,
    ) -> str:
        params = {"Bucket": self._bucket, "Key": storage_key}
        if download_filename:
            params["ResponseContentDisposition"] = (
                f'attachment; filename="{download_filename}"'
            )

        return self._rewrite_presigned_url(
            self._client.generate_presigned_url(
                "get_object",
                Params=params,
                ExpiresIn=expires_in_seconds,
                HttpMethod="GET",
            )
        )


def schedule_input_artifact_ids(target: Mapping[str, Any]) -> set[str]:
    """Exact persisted schedule pointers, independent of its enabled state."""
    authority_refs = target.get("omnigentAuthorityArtifactRefs")
    refs = list(authority_refs) if isinstance(authority_refs, (list, tuple)) else []
    for path in _SCHEDULE_ARTIFACT_REF_PATHS:
        value: Any = target
        for key in path:
            value = value.get(key) if isinstance(value, Mapping) else None
        refs.append(value)
    from moonmind.workflows.executions.prepared_context import (
        build_prepared_input_manifest,
    )

    parameters = (
        target.get("initialParameters") or target.get("initial_parameters") or {}
    )
    for key in ("workflow", "task"):
        task = parameters.get(key) if isinstance(parameters, Mapping) else None
        if isinstance(task, Mapping):
            # Use the planning owner's exact objective/step selection, rather
            # than a second attachment parser with a narrower input set.
            refs.extend(
                entry.artifact_id
                for entry in build_prepared_input_manifest(task).entries
            )
    from moonmind.security.organisational_evidence import organisational_evidence_refs

    for key in ("workflow", "task"):
        task = parameters.get(key) if isinstance(parameters, Mapping) else None
        if isinstance(task, Mapping):
            refs.extend(organisational_evidence_refs(task))
    ids = set()
    for ref in refs:
        if not isinstance(ref, str):
            continue
        artifact_id = ref.removeprefix("artifact://").removeprefix("artifact:")
        if artifact_id.startswith("art_"):
            ids.add(artifact_id)
    return ids


# Original producer output labels for retained pre-closure saved-work roots.
# Consumer/input links do not establish historical capture authority.
_LEGACY_SAVED_WORK_OUTPUT_LINKS = (
    "output.checkpoint",
    "checkpoint.saved_work",
    "evidence.recovery",
)
# security.assess publishes these reusable roots; report text has no schema.
_ASSESSMENT_PRODUCER = db_models.ASSESSMENT_PRODUCER
_ASSESSMENT_ROOT_LINKS = ("security.scan", "security.comparison")
# The artifact identity form a dependency seal accepts.
ARTIFACT_ID_PATTERN = re.compile(r"art_[A-Za-z0-9_-]+")


@dataclass(frozen=True, repr=False)
class ArtifactPublication:
    """Candidate bytes to read back under the root lock before linking."""

    payload: bytes
    read_access: ArtifactAccessContext
    link: ExecutionRef | None  # Already linked on a lost-ack retry.


# Only valid inside one locked closure. Logical rows sharing storage still
# need independent authorization, retention and declared digest checks.
_StorageIdentity = tuple[str, str, str, int]


def _storage_identity(artifact: db_models.TemporalArtifact) -> _StorageIdentity:
    return (
        artifact.storage_backend,
        artifact.storage_key,
        artifact.sha256,
        artifact.size_bytes,
    )


# A schedule's saved revision measured about 110 KB over a dozen artifacts, the
# largest 35 KB. The bound keeps an unusually large attachment out of the
# database; such an input still depends on storage alone.
SCHEDULE_INPUT_COPY_MAX_BYTES = 1024 * 1024


def _schedule_input_can_be_copied(artifact: db_models.TemporalArtifact) -> bool:
    return bool(
        artifact.status is db_models.TemporalArtifactStatus.COMPLETE
        and artifact.deleted_at is None
        and artifact.hard_deleted_at is None
        and artifact.sha256
        and artifact.size_bytes is not None
        and artifact.size_bytes <= SCHEDULE_INPUT_COPY_MAX_BYTES
    )


@dataclass(frozen=True)
class ArtifactDependency:
    artifact_id: str
    sha256: str | None
    required: bool = True
    role: str = "input"


@dataclass(frozen=True)
class ArtifactDependencyClosure:
    dependencies: tuple[ArtifactDependency, ...]
    unavailable_optional: tuple[str, ...]
    sha256: str


def _dependency_digest(
    root_sha256: str,
    dependencies: Iterable[ArtifactDependency],
    request_sha256: str | None = None,
) -> str:
    return hashlib.sha256(
        json.dumps(
            {
                "rootSha256": root_sha256,
                "requestSha256": request_sha256,
                "dependencies": [asdict(item) for item in dependencies],
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def _normalized_dependencies(
    dependencies: Iterable[ArtifactDependency],
) -> tuple[ArtifactDependency, ...]:
    indexed = {}
    identities = {}
    for item in dependencies:
        if (
            not isinstance(item, ArtifactDependency)
            or not isinstance(item.artifact_id, str)
            or not ARTIFACT_ID_PATTERN.fullmatch(item.artifact_id)
            or not isinstance(item.role, str)
            or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,64}", item.role)
            or type(item.required) is not bool
            or (item.sha256 is None and item.required)
            or (
                item.sha256 is not None
                and (
                    not isinstance(item.sha256, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", item.sha256)
                )
            )
        ):
            raise TemporalArtifactValidationError(
                "Invalid verified artifact dependency"
            )
        if item.sha256 is not None:
            if (
                item.artifact_id in identities
                and identities[item.artifact_id] != item.sha256
            ):
                raise TemporalArtifactStateError(
                    "Conflicting dependency content identities"
                )
            identities[item.artifact_id] = item.sha256
        key = (item.artifact_id, item.role)
        previous = indexed.get(key)
        if previous and previous.sha256 != item.sha256:
            raise TemporalArtifactStateError(
                "Conflicting dependency content identities"
            )
        indexed[key] = ArtifactDependency(
            item.artifact_id,
            item.sha256,
            item.required or bool(previous and previous.required),
            item.role,
        )
    return tuple(indexed[key] for key in sorted(indexed))


class TemporalArtifactRepository:
    """Persistence helper for Temporal artifacts and execution links."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def container_job_evidence_record(self, job_id: str):
        """Read the worker-persisted publication, never artifact-authored labels."""
        return await self._session.get(db_models.ContainerJobRecord, job_id)

    @_artifact_authority_boundary
    async def continuation_attachment_admission(self, workflow_id: str):
        """Load the existing destination and continuation receipt as one owner."""
        canonical = await self._session.get(
            db_models.TemporalExecutionCanonicalRecord, workflow_id
        )
        result = await self._session.execute(
            select(db_models.WorkflowLinkedContinuationRecord).where(
                db_models.WorkflowLinkedContinuationRecord.destination_workflow_id
                == workflow_id
            )
        )
        return canonical, result.scalar_one_or_none()

    @_artifact_authority_boundary
    async def commit(self) -> None:
        await self._session.commit()

    @_artifact_authority_boundary
    async def flush(self) -> None:
        await self._session.flush()

    @_artifact_authority_boundary
    async def begin_use_claim_savepoint(
        self,
    ) -> tuple[AsyncSessionTransaction, AsyncSessionTransaction]:
        """Isolate an optional claim write from the caller's transaction.

        Preflush and physical SAVEPOINT creation must finish before the
        optional-write error boundary; neither is an observation failure.
        """
        savepoint = await self._session.begin_nested()
        try:
            # SQLAlchemy otherwise emits SAVEPOINT lazily on the first query.
            await self._session.connection()
        except BaseException as primary:
            try:
                await savepoint.rollback()
            except BaseException as cleanup:
                primary.add_note(
                    f"Artifact observation rollback also failed: {type(cleanup).__name__}"
                )
            raise
        outer = self._session.get_transaction()
        assert outer is not None
        return outer, savepoint

    @_artifact_authority_boundary
    async def create_artifact(
        self,
        *,
        artifact_id: str,
        created_by_principal: str,
        content_type: str | None,
        size_bytes: int | None,
        sha256: str | None,
        storage_backend: db_models.TemporalArtifactStorageBackend,
        storage_key: str,
        encryption: db_models.TemporalArtifactEncryption,
        retention_class: db_models.TemporalArtifactRetentionClass,
        redaction_level: db_models.TemporalArtifactRedactionLevel,
        metadata_json: dict[str, Any] | None,
        expires_at: datetime | None,
        upload_mode: db_models.TemporalArtifactUploadMode,
        upload_id: str | None,
        upload_expires_at: datetime | None,
    ) -> db_models.TemporalArtifact:
        # Creation-side of the insert-vs-delete protocol (#4017 impl-02):
        # serialize with concurrent hard deletes holding row locks on the
        # same storage key (Postgres SELECT ... FOR UPDATE), then refuse to
        # attach a new logical reference while a committed deletion intent
        # for that shared blob is still pending. Callers retry after the
        # sweeper reconciles; bytes are re-uploaded rather than pointing at
        # an object that is being removed.
        await self.lock_storage_references(
            storage_backend=storage_backend,
            storage_key=storage_key,
        )
        if await self.has_pending_deletion_for_storage_key(
            storage_backend=storage_backend,
            storage_key=storage_key,
        ):
            raise TemporalArtifactStateError(
                "SAVED_WORK_STORAGE_RACE: storage key "
                f"{storage_key!r} has a pending deletion intent; "
                "retry creation after sweeper reconciliation"
            )
        # Container-job evidence names its owner's type as well as their id.
        owner = await recorded_execution_owner(
            self._session, "user", str(created_by_principal or "").removeprefix("user:")
        )
        artifact = db_models.TemporalArtifact(
            artifact_id=artifact_id,
            created_by_principal=created_by_principal,
            created_by_owner=owner != OPERATOR_OWNER_ID,
            content_type=content_type,
            size_bytes=size_bytes,
            sha256=sha256,
            storage_backend=storage_backend,
            storage_key=storage_key,
            encryption=encryption,
            status=db_models.TemporalArtifactStatus.PENDING_UPLOAD,
            retention_class=retention_class,
            expires_at=expires_at,
            redaction_level=redaction_level,
            metadata_json=dict(metadata_json or {}),
            upload_mode=upload_mode,
            upload_id=upload_id,
            upload_expires_at=upload_expires_at,
        )
        self._session.add(artifact)
        await self._session.flush()
        return artifact

    @_artifact_authority_boundary
    async def get_artifact(self, artifact_id: str) -> db_models.TemporalArtifact:
        artifact = await self._session.get(db_models.TemporalArtifact, artifact_id)
        if artifact is None:
            raise _missing_artifact_error(artifact_id)
        return artifact

    @_artifact_authority_boundary
    async def get_artifacts(
        self, artifact_ids: list[str]
    ) -> list[db_models.TemporalArtifact]:
        """Those of ``artifact_ids`` that exist, in one query."""
        if not artifact_ids:
            return []
        artifact = db_models.TemporalArtifact
        stmt = select(artifact).where(artifact.artifact_id.in_(artifact_ids))
        return list((await self._session.execute(stmt)).scalars().all())

    async def fence_storage_key(
        self, *, storage_backend, storage_key: str, wait: bool = True
    ) -> bool:
        """Fence even a new key whose artifact insert is still uncommitted."""
        dialect = self._session.get_bind().dialect.name
        if dialect == "postgresql":
            token = int.from_bytes(
                hashlib.sha256(
                    (str(storage_backend) + "\0" + storage_key).encode()
                ).digest()[:8],
                "big",
                signed=True,
            )
            function = (
                func.pg_advisory_xact_lock if wait else func.pg_try_advisory_xact_lock
            )
            result = await self._session.scalar(select(function(token)))
            return True if wait else bool(result)
        if dialect == "sqlite":
            # SQLite's SELECT FOR UPDATE is a no-op. A zero-row UPDATE still
            # takes its database writer lock, without changing application data.
            await self._session.execute(
                update(db_models.TemporalArtifact)
                .where(db_models.TemporalArtifact.artifact_id == "")
                .values(artifact_id="")
            )
            return True
        raise TemporalArtifactValidationError(
            "Artifact storage fencing requires PostgreSQL or SQLite"
        )

    @_artifact_authority_boundary
    async def lock_storage_references(
        self,
        *,
        storage_backend: db_models.TemporalArtifactStorageBackend,
        storage_key: str,
    ) -> None:
        """Serialize final-blob deletion across logical references."""

        await self.fence_storage_key(
            storage_backend=storage_backend, storage_key=storage_key
        )

        stmt = (
            select(db_models.TemporalArtifact.artifact_id)
            .where(
                db_models.TemporalArtifact.storage_backend == storage_backend,
                db_models.TemporalArtifact.storage_key == storage_key,
            )
            .order_by(db_models.TemporalArtifact.artifact_id)
            .with_for_update()
        )
        await self._session.execute(stmt)

    @_artifact_authority_boundary
    async def has_live_storage_reference(
        self,
        *,
        storage_backend: db_models.TemporalArtifactStorageBackend,
        storage_key: str,
    ) -> bool:
        stmt = (
            select(db_models.TemporalArtifact.artifact_id)
            .where(
                db_models.TemporalArtifact.storage_backend == storage_backend,
                db_models.TemporalArtifact.storage_key == storage_key,
                or_(
                    db_models.TemporalArtifact.hard_deleted_at.is_(None),
                    self._saved_definition_reference_exists(
                        db_models.TemporalArtifact.artifact_id
                    ),
                ),
            )
            .limit(1)
        )
        result = await self._session.execute(stmt)
        return result.scalar() is not None

    @_artifact_authority_boundary
    async def has_pending_deletion_for_storage_key(
        self,
        *,
        storage_backend: db_models.TemporalArtifactStorageBackend,
        storage_key: str,
    ) -> bool:
        """Whether a committed deletion intent covers this shared blob.

        Creation-side of the insert-vs-delete protocol: a new logical
        reference must not attach to bytes while a hard delete is still
        converging. Intents are per-artifact rows; this joins through the
        artifact table so any pending intent on any logical owner sharing
        the physical key blocks attachment until reconciliation clears it.
        """
        stmt = (
            select(db_models.TemporalArtifactDeletionIntent.artifact_id)
            .join(
                db_models.TemporalArtifact,
                db_models.TemporalArtifact.artifact_id
                == db_models.TemporalArtifactDeletionIntent.artifact_id,
            )
            .where(
                db_models.TemporalArtifact.storage_backend == storage_backend,
                db_models.TemporalArtifact.storage_key == storage_key,
            )
            .limit(1)
        )
        result = await self._session.execute(stmt)
        return result.scalar() is not None

    @_artifact_authority_boundary
    async def add_link(
        self,
        *,
        artifact_id: str,
        execution: ExecutionRef,
    ) -> db_models.TemporalArtifactLink:
        link = db_models.TemporalArtifactLink(
            id=uuid4(),
            artifact_id=artifact_id,
            namespace=execution.namespace,
            workflow_id=execution.workflow_id,
            run_id=execution.run_id,
            link_type=execution.link_type,
            label=execution.label,
            created_by_activity_type=execution.created_by_activity_type,
            created_by_worker=execution.created_by_worker,
        )
        self._session.add(link)
        await self._session.flush()
        return link

    @_artifact_authority_boundary
    async def list_links(
        self, artifact_id: str
    ) -> list[db_models.TemporalArtifactLink]:
        stmt: Select[tuple[db_models.TemporalArtifactLink]] = (
            select(db_models.TemporalArtifactLink)
            .where(db_models.TemporalArtifactLink.artifact_id == artifact_id)
            .order_by(
                db_models.TemporalArtifactLink.created_at.desc(),
                db_models.TemporalArtifactLink.id.desc(),
            )
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    @_artifact_authority_boundary
    async def list_links_for_artifacts(
        self, artifact_ids: list[str]
    ) -> list[db_models.TemporalArtifactLink]:
        """Return links for a collection page in one query."""
        if not artifact_ids:
            return []
        stmt: Select[tuple[db_models.TemporalArtifactLink]] = (
            select(db_models.TemporalArtifactLink)
            .where(db_models.TemporalArtifactLink.artifact_id.in_(artifact_ids))
            .order_by(
                db_models.TemporalArtifactLink.created_at.desc(),
                db_models.TemporalArtifactLink.id.desc(),
            )
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    def _owned_linked_execution(self, artifact_ids: list[str], principal: str) -> Any:
        link = db_models.TemporalArtifactLink

        def owned_by(record: Any) -> Any:
            return exists().where(
                record.namespace == link.namespace,
                record.workflow_id == link.workflow_id,
                record.run_id == link.run_id,
                record.owner_id == principal,
                record.owner_type == db_models.TemporalExecutionOwnerType.USER,
            )

        return select(link.artifact_id).where(
            link.artifact_id.in_(artifact_ids),
            or_(
                owned_by(db_models.TemporalExecutionCanonicalRecord),
                owned_by(db_models.TemporalExecutionRecord),
            ),
        )

    @_artifact_authority_boundary
    async def principal_owns_linked_execution(
        self, *, artifact_id: str, principal: str
    ) -> bool:
        stmt = self._owned_linked_execution([artifact_id], principal).limit(1)
        result = await self._session.execute(stmt)
        return result.scalar() is not None

    @_artifact_authority_boundary
    async def with_owned_linked_execution(
        self, artifact_ids: list[str], *, principal: str
    ) -> set[str]:
        """Those of ``artifact_ids`` linked to an execution ``principal`` owns."""
        if not artifact_ids:
            return set()
        stmt = self._owned_linked_execution(artifact_ids, principal).distinct()
        result = await self._session.execute(stmt)
        return set(result.scalars().all())

    @_artifact_authority_boundary
    async def list_for_execution(
        self,
        *,
        namespace: str,
        workflow_id: str,
        run_id: str,
        link_type: str | None = None,
        after: str | None = None,
        limit: int | None = None,
    ) -> list[db_models.TemporalArtifact]:
        """Artifacts linked to one execution, each once, newest link first.

        An artifact linked twice sorts by its newest link. ``after`` names the
        last artifact of a previous page; the comparison reads its position in
        SQL, so stored timestamps never round-trip through a client.
        """
        artifact = db_models.TemporalArtifact
        link = db_models.TemporalArtifactLink
        conditions = [
            link.namespace == namespace,
            link.workflow_id == workflow_id,
            link.run_id == run_id,
        ]
        if link_type:
            conditions.append(link.link_type == link_type)
        linked = (
            select(link.artifact_id, func.max(link.created_at).label("linked_at"))
            .where(*conditions)
            .group_by(link.artifact_id)
            .subquery()
        )
        stmt: Select[tuple[db_models.TemporalArtifact]] = (
            select(artifact)
            .join(linked, linked.c.artifact_id == artifact.artifact_id)
            .order_by(
                linked.c.linked_at.desc(),
                artifact.created_at.desc(),
                artifact.artifact_id.desc(),
            )
        )
        if after is not None:
            anchor = db_models.TemporalArtifact.__table__.alias("page_anchor")
            anchor_linked = (
                select(func.max(link.created_at))
                .where(link.artifact_id == after, *conditions)
                .scalar_subquery()
            )
            anchor_created = (
                select(anchor.c.created_at)
                .where(anchor.c.artifact_id == after)
                .scalar_subquery()
            )
            stmt = stmt.where(
                or_(
                    linked.c.linked_at < anchor_linked,
                    and_(
                        linked.c.linked_at == anchor_linked,
                        or_(
                            artifact.created_at < anchor_created,
                            and_(
                                artifact.created_at == anchor_created,
                                artifact.artifact_id < after,
                            ),
                        ),
                    ),
                )
            )
        if limit is not None:
            stmt = stmt.limit(limit)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    @_artifact_authority_boundary
    async def get_linked_artifact(
        self,
        *,
        artifact_id: str,
        namespace: str,
        workflow_id: str,
        run_id: str,
        link_type: str | None = None,
    ) -> db_models.TemporalArtifact | None:
        """The artifact, if it is linked to the execution, in one query."""
        artifact = db_models.TemporalArtifact
        link = db_models.TemporalArtifactLink
        stmt = (
            select(artifact)
            .join(link, link.artifact_id == artifact.artifact_id)
            .where(
                artifact.artifact_id == artifact_id,
                link.namespace == namespace,
                link.workflow_id == workflow_id,
                link.run_id == run_id,
            )
        )
        if link_type:
            stmt = stmt.where(link.link_type == link_type)
        return (await self._session.execute(stmt.limit(1))).scalars().first()

    @_artifact_authority_boundary
    async def list_for_workflow(
        self,
        *,
        namespace: str,
        workflow_id: str,
        link_type: str,
    ) -> list[db_models.TemporalArtifact]:
        """Artifacts linked to any run of one workflow id, newest first."""
        stmt: Select[tuple[db_models.TemporalArtifact]] = (
            select(db_models.TemporalArtifact)
            .join(
                db_models.TemporalArtifactLink,
                db_models.TemporalArtifactLink.artifact_id
                == db_models.TemporalArtifact.artifact_id,
            )
            .where(
                db_models.TemporalArtifactLink.namespace == namespace,
                db_models.TemporalArtifactLink.workflow_id == workflow_id,
                db_models.TemporalArtifactLink.link_type == link_type,
            )
            .order_by(
                db_models.TemporalArtifactLink.created_at.desc(),
                db_models.TemporalArtifact.created_at.desc(),
                db_models.TemporalArtifact.artifact_id.desc(),
            )
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().unique().all())

    @_artifact_authority_boundary
    async def list_collection_page(
        self,
        *,
        category: str,
        query: str | None,
        offset: int,
        limit: int,
        owner_id: str | None = None,
    ) -> list[db_models.TemporalArtifact]:
        """Return one newest-first page of undeleted artifacts in a category.

        Category and search are ``EXISTS`` tests over links, so an artifact
        with several matching links appears once. ``owner_id`` keeps the
        artifacts one person made or their runs produced; any other
        authorization is applied by the service.
        """
        artifact = db_models.TemporalArtifact
        link = db_models.TemporalArtifactLink

        def has_link(*conditions: Any) -> Any:
            return exists().where(link.artifact_id == artifact.artifact_id, *conditions)

        def link_type_in(prefixes: tuple[str, ...]) -> Any:
            return or_(
                *(link.link_type.startswith(prefix, autoescape=True) for prefix in prefixes)
            )

        if category == "artifacts":
            category_filter = ~has_link(
                link_type_in(
                    COLLECTION_CATEGORY_LINK_PREFIXES["reports"]
                    + COLLECTION_CATEGORY_LINK_PREFIXES["observability"]
                )
            )
        else:
            category_filter = has_link(
                link_type_in(COLLECTION_CATEGORY_LINK_PREFIXES[category])
            )
        stmt: Select[tuple[db_models.TemporalArtifact]] = select(artifact).where(
            artifact.deleted_at.is_(None), category_filter
        )
        if owner_id is not None:

            def produced_by(run: Any) -> Any:
                # A step's own workflow id starts with the id of its run.
                return has_link(
                    exists().where(
                        run.owner_id == owner_id,
                        run.owner_type == db_models.TemporalExecutionOwnerType.USER,
                        or_(
                            run.workflow_id == link.workflow_id,
                            func.substr(
                                link.workflow_id, 1, func.length(run.workflow_id) + 1
                            )
                            == run.workflow_id + ":",
                        ),
                    )
                )

            stmt = stmt.where(
                or_(
                    artifact.created_by_principal == owner_id,
                    produced_by(db_models.TemporalExecutionCanonicalRecord),
                    produced_by(db_models.TemporalExecutionRecord),
                )
            )
        text = (query or "").strip()
        if text:
            stmt = stmt.where(
                or_(
                    artifact.artifact_id.icontains(text, autoescape=True),
                    artifact.content_type.icontains(text, autoescape=True),
                    has_link(
                        or_(
                            link.label.icontains(text, autoescape=True),
                            link.link_type.icontains(text, autoescape=True),
                        )
                    ),
                )
            )
        stmt = (
            stmt.order_by(artifact.created_at.desc(), artifact.artifact_id.desc())
            .offset(offset)
            .limit(limit)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    @_artifact_authority_boundary
    async def latest_for_execution_link(
        self,
        *,
        namespace: str,
        workflow_id: str,
        run_id: str,
        link_type: str,
    ) -> db_models.TemporalArtifact | None:
        stmt: Select[tuple[db_models.TemporalArtifact]] = (
            select(db_models.TemporalArtifact)
            .join(
                db_models.TemporalArtifactLink,
                db_models.TemporalArtifactLink.artifact_id
                == db_models.TemporalArtifact.artifact_id,
            )
            .where(
                db_models.TemporalArtifactLink.namespace == namespace,
                db_models.TemporalArtifactLink.workflow_id == workflow_id,
                db_models.TemporalArtifactLink.run_id == run_id,
                db_models.TemporalArtifactLink.link_type == link_type,
            )
            .order_by(
                db_models.TemporalArtifactLink.created_at.desc(),
                db_models.TemporalArtifact.created_at.desc(),
                db_models.TemporalArtifact.artifact_id.desc(),
            )
            .limit(1)
        )
        result = await self._session.execute(stmt)
        return result.scalars().first()

    @_artifact_authority_boundary
    async def pin_artifact(
        self,
        *,
        artifact_id: str,
        principal: str,
        reason: str | None,
    ) -> db_models.TemporalArtifactPin:
        await self.unpin_artifact(artifact_id)
        pin = db_models.TemporalArtifactPin(
            id=uuid4(),
            artifact_id=artifact_id,
            pinned_by_principal=principal,
            reason=reason,
        )
        self._session.add(pin)
        await self._session.flush()
        return pin

    @_artifact_authority_boundary
    async def unpin_artifact(self, artifact_id: str) -> None:
        stmt = delete(db_models.TemporalArtifactPin).where(
            db_models.TemporalArtifactPin.artifact_id == artifact_id
        )
        await self._session.execute(stmt)

    @_artifact_authority_boundary
    async def get_pin(self, artifact_id: str) -> db_models.TemporalArtifactPin | None:
        stmt: Select[tuple[db_models.TemporalArtifactPin]] = (
            select(db_models.TemporalArtifactPin)
            .where(db_models.TemporalArtifactPin.artifact_id == artifact_id)
            .limit(1)
        )
        result = await self._session.execute(stmt)
        return result.scalars().first()

    @_artifact_authority_boundary
    async def pinned_artifact_ids(self, artifact_ids: list[str]) -> set[str]:
        """Those of ``artifact_ids`` with a pin row, in one query."""
        if not artifact_ids:
            return set()
        pin = db_models.TemporalArtifactPin
        stmt = select(pin.artifact_id).where(pin.artifact_id.in_(artifact_ids))
        result = await self._session.execute(stmt.distinct())
        return set(result.scalars().all())

    @_artifact_authority_boundary
    async def held_past_expiry(
        self, artifact_ids: list[str], *, now: datetime
    ) -> set[str]:
        """Those of ``artifact_ids`` that something still needs after expiry.

        That is a pin, a saved definition or dependency, a live or uncompacted
        journal, or a live use claim.
        """
        if not artifact_ids:
            return set()
        artifact = db_models.TemporalArtifact
        claim = db_models.TemporalArtifactUseClaim

        def referenced(column: Any, *conditions: Any) -> Any:
            return (
                exists()
                .where(column == artifact.artifact_id, *conditions)
                .correlate(artifact)
            )

        stmt = select(artifact.artifact_id).where(
            artifact.artifact_id.in_(artifact_ids),
            or_(
                referenced(db_models.TemporalArtifactPin.artifact_id),
                referenced(claim.artifact_id, claim.expires_at > now),
                self._active_journal_reference_exists(artifact.artifact_id).correlate(
                    artifact
                ),
                self._saved_definition_reference_exists(artifact.artifact_id),
            ),
        )
        result = await self._session.execute(stmt)
        return set(result.scalars().all())

    def _active_journal_reference_exists(self, artifact_id: Any) -> Any:
        from moonmind.omnigent.bridge_store import (
            JOURNAL_TAIL_KEY,
            SEALED_JOURNAL_CHUNKS_KEY,
            _TERMINAL_STATUSES,
        )

        bridge = db_models.OmnigentBridgeSession
        array = bridge.metadata_[SEALED_JOURNAL_CHUNKS_KEY]
        if self._session.get_bind().dialect.name == "postgresql":
            array = cast(array, JSONB)
            safe_array = case(
                (func.jsonb_typeof(array) == "array", array), else_=cast([], JSONB)
            )
            chunks = (
                func.jsonb_array_elements(safe_array)
                .table_valued("value")
                .render_derived()
            )
            chunk = cast(chunks.c.value, JSONB)
            raw, normalized = chunk["raw"].astext, chunk["normalized"].astext
        else:
            safe_array = case(
                (func.json_type(array) == "array", array), else_=func.json("[]")
            )
            chunks = func.json_each(safe_array).table_valued("value", "type")
            # json_each returns scalar strings without JSON quoting. Only
            # object entries may be passed to json_extract as chunk pairs.
            chunk = case(
                (chunks.c.type == "object", chunks.c.value), else_=func.json("{}")
            )
            raw = func.json_extract(chunk, "$.raw")
            normalized = func.json_extract(chunk, "$.normalized")

        def reference(value):
            return or_(
                value.startswith("art_", autoescape=True),
                value.startswith("artifact:art_", autoescape=True),
            )

        def matches(value):
            return value.in_((artifact_id, "artifact:" + artifact_id))

        paired = and_(reference(raw), reference(normalized))
        pending = exists(select(1).select_from(chunks).where(paired)).correlate_except(
            chunks
        )
        sealed_reference = exists(
            select(1)
            .select_from(chunks)
            .where(paired, or_(matches(raw), matches(normalized)))
        ).correlate_except(chunks)
        # A failed terminal capture can leave only chunked recovery history.
        # The existing compactor owns it until a complete ref swap removes the
        # pending pairs. Exact fields, never arbitrary metadata strings, retain
        # bytes; this predicate grants no metadata or raw read authority.
        return exists().where(
            or_(
                and_(
                    or_(
                        bridge.status.not_in(_TERMINAL_STATUSES),
                        pending,
                        bridge.metadata_[JOURNAL_TAIL_KEY].as_string().is_not(None),
                    ),
                    or_(
                        matches(bridge.raw_events_ref),
                        matches(bridge.normalized_events_ref),
                    ),
                ),
                sealed_reference,
            )
        )

    @_artifact_authority_boundary
    async def get_verified_dependencies(
        self, root_artifact_id: str
    ) -> tuple[ArtifactDependency, ...] | None:
        """Read sealed producer proof, not a grant to read its children."""
        root = await self.get_artifact(root_artifact_id)
        if root.dependency_closure_version is None:
            if (
                root.dependency_closure_sha256 is not None
                or root.dependency_request_sha256 is not None
            ):
                raise TemporalArtifactStateError("Incomplete artifact dependency seal")
            return None
        if (
            root.dependency_closure_version != 1
            or not root.dependency_closure_sha256
            or not root.dependency_request_sha256
        ):
            raise TemporalArtifactStateError("Unsupported artifact dependency seal")
        rows = (
            (
                await self._session.execute(
                    select(db_models.TemporalArtifactDependency).where(
                        db_models.TemporalArtifactDependency.root_artifact_id
                        == root_artifact_id
                    )
                )
            )
            .scalars()
            .all()
        )
        entries = _normalized_dependencies(
            ArtifactDependency(
                row.dependency_artifact_id, row.sha256, row.required, row.role
            )
            for row in rows
        )
        if (
            _dependency_digest(root.sha256, entries, root.dependency_request_sha256)
            != root.dependency_closure_sha256
        ):
            raise TemporalArtifactStateError(
                "Artifact dependency closure integrity mismatch"
            )
        return entries

    async def schedule_input_copy_ids(self, definition_id: UUID) -> set[str]:
        """Saved inputs this schedule holds a database copy of."""
        copy = db_models.RecurringWorkflowInputCopy
        return set(
            (
                await self._session.execute(
                    select(copy.artifact_id).where(
                        copy.definition_id == definition_id
                    )
                )
            ).scalars()
        )

    async def schedule_input_copy(
        self, definition_id: UUID, artifact_id: str
    ) -> bytes | None:
        copy = db_models.RecurringWorkflowInputCopy
        return await self._session.scalar(
            select(copy.body).where(
                copy.definition_id == definition_id, copy.artifact_id == artifact_id
            )
        )

    async def add_schedule_input_copy(
        self, definition_id: UUID, artifact_id: str, body: bytes
    ) -> None:
        await self._session.execute(
            insert(db_models.RecurringWorkflowInputCopy).values(
                definition_id=definition_id, artifact_id=artifact_id, body=body
            )
        )

    async def drop_schedule_input_copies(
        self, definition_id: UUID, artifact_ids: Iterable[str]
    ) -> None:
        artifact_ids = sorted(artifact_ids)
        if not artifact_ids:
            return
        copy = db_models.RecurringWorkflowInputCopy
        await self._session.execute(
            delete(copy).where(
                copy.definition_id == definition_id,
                copy.artifact_id.in_(artifact_ids),
            )
        )

    @staticmethod
    def _active_execution_reference_exists(artifact_id: Any) -> Any:
        link = db_models.TemporalArtifactLink.__table__
        execution = db_models.TemporalExecutionCanonicalRecord.__table__
        return exists(
            select(1)
            .select_from(
                link.join(execution, link.c.workflow_id == execution.c.workflow_id)
            )
            .where(
                link.c.artifact_id == artifact_id,
                link.c.namespace == execution.c.namespace,
                or_(
                    link.c.run_id == execution.c.run_id,
                    and_(
                        link.c.run_id == "",
                        link.c.link_type.in_(
                            (_DELEGATED_INPUT_LINK_TYPE, _DELEGATED_RAW_LINK_TYPE)
                        ),
                    ),
                ),
                execution.c.close_status.is_(None),
                execution.c.state.not_in(
                    ("completed", "failed", "canceled", "no_commit")
                ),
            )
        )

    def _intrinsic_root_liveness(self, root, *, now):
        pin = db_models.TemporalArtifactPin.__table__
        claim = db_models.TemporalArtifactUseClaim.__table__
        schedule = db_models.RecurringWorkflowDefinition.__table__
        skill = db_models.AgentSkillDefinition.__table__
        current_definition = or_(
            exists(
                select(1).where(schedule.c.input_artifact_root_id == root.c.artifact_id)
            ),
            exists(
                select(1).where(
                    skill.c.artifact_ref.in_(
                        (
                            root.c.artifact_id,
                            "artifact:" + root.c.artifact_id,
                            "artifact://" + root.c.artifact_id,
                        )
                    )
                )
            ),
        )
        live = or_(
            root.c.expires_at.is_(None),
            root.c.expires_at > now,
            root.c.retention_class == db_models.TemporalArtifactRetentionClass.PINNED,
            exists(select(1).where(pin.c.artifact_id == root.c.artifact_id)),
            exists(
                select(1).where(
                    claim.c.artifact_id == root.c.artifact_id, claim.c.expires_at > now
                )
            ),
            current_definition,
            self._active_execution_reference_exists(root.c.artifact_id),
            self._active_journal_reference_exists(root.c.artifact_id),
        )
        return and_(
            root.c.hard_deleted_at.is_(None),
            root.c.deleted_at.is_(None),
            root.c.status == literal(
                db_models.TemporalArtifactStatus.COMPLETE.value, literal_execute=True
            ),
            live,
        )

    def _required_dependency_reference_exists(self, artifact_id, *, now=None):
        root = db_models.TemporalArtifact.__table__.alias("dependency_root")
        edge = db_models.TemporalArtifactDependency.__table__
        return exists(
            select(1)
            .select_from(edge.join(root, root.c.artifact_id == edge.c.root_artifact_id))
            .where(
                edge.c.dependency_artifact_id == artifact_id,
                edge.c.required.is_(True),
                root.c.dependency_closure_version == 1,
                self._intrinsic_root_liveness(root, now=now or datetime.now(UTC)),
            )
        ).correlate(db_models.TemporalArtifact)

    @staticmethod
    def _unsealed_root(root):
        return and_(
            root.c.dependency_closure_version.is_(None),
            root.c.dependency_closure_sha256.is_(None),
            root.c.dependency_request_sha256.is_(None),
        )

    def _retained_assessment_root(self, root):
        """Scan/comparison roots its finished producer published without a seal."""
        link = db_models.TemporalArtifactLink.__table__
        return and_(
            db_models.assessment_produced(root),
            exists(
                select(1).where(
                    link.c.artifact_id == root.c.artifact_id,
                    link.c.link_type.in_(_ASSESSMENT_ROOT_LINKS),
                )
            ),
            # An active producer seals its own roots before reusing them.
            ~self._active_execution_reference_exists(root.c.artifact_id),
        )

    def _legacy_saved_root_condition(self, root, *, now: datetime):
        return and_(
            self._unsealed_root(root),
            db_models.saved_work_root(root),
            self._intrinsic_root_liveness(root, now=now),
        )

    def _legacy_saved_root_reference_exists(self, artifact_id, *, now=None):
        """Temporary migration protection, limited to already-owned run inputs."""
        root = db_models.TemporalArtifact.__table__.alias("legacy_dependency_root")
        owner = db_models.TemporalArtifactLink.__table__.alias("legacy_root_link")
        child = db_models.TemporalArtifactLink.__table__.alias("legacy_child_link")
        execution = db_models.TemporalExecutionCanonicalRecord.__table__
        return exists(
            select(1)
            .select_from(
                root.join(owner, owner.c.artifact_id == root.c.artifact_id)
                .join(
                    execution,
                    and_(
                        execution.c.workflow_id == owner.c.workflow_id,
                        execution.c.namespace == owner.c.namespace,
                    ),
                )
                .join(
                    child,
                    and_(
                        child.c.workflow_id == owner.c.workflow_id,
                        child.c.namespace == owner.c.namespace,
                        child.c.run_id == owner.c.run_id,
                    ),
                )
            )
            .where(
                child.c.artifact_id == artifact_id,
                owner.c.link_type.in_(_LEGACY_SAVED_WORK_OUTPUT_LINKS),
                child.c.artifact_id != root.c.artifact_id,
                self._legacy_saved_root_condition(root, now=now or datetime.now(UTC)),
            )
        ).correlate(db_models.TemporalArtifact)

    def _unsealed_retained_root_ids(self, *, now, excluding=()):
        root = db_models.TemporalArtifact.__table__.alias("legacy_dependency_root")
        ids = select(root.c.artifact_id).where(
            self._unsealed_root(root),
            or_(db_models.saved_work_root(root), self._retained_assessment_root(root)),
            self._intrinsic_root_liveness(root, now=now),
        )
        if excluding:
            key = root.c.artifact_id
            if self._session.get_bind().dialect.name == "postgresql":
                # A pass with many failed seals must not exhaust bind parameters.
                ids = ids.where(key != all_(cast(list(excluding), ARRAY(key.type))))
            else:
                ids = ids.where(key.not_in(excluding))
        return ids

    @_artifact_authority_boundary
    async def has_unsealed_retained_roots(self, *, now, excluding=()) -> bool:
        """Check for publication without resolving or ranking any producer links."""
        ids = self._unsealed_retained_root_ids(now=now, excluding=excluding)
        return bool(await self._session.scalar(select(ids.exists())))

    @_artifact_authority_boundary
    async def list_unsealed_retained_roots(
        self, *, now, limit, after=None, excluding=()
    ):
        """Live unsealed saved-work and assessment roots, with their producer run.

        Only saved-work roots receive the temporary run-link guard; assessment
        roots are decoded from their own schema and otherwise stay unsealed.
        """
        # Liveness determines membership. Rank producer links only for that page.
        ids = self._unsealed_retained_root_ids(now=now, excluding=excluding)
        key = ids.selected_columns.artifact_id
        if after is not None:
            ids = ids.where(key > after)
        root = ids.order_by(key).limit(max(1, int(limit))).subquery()
        owner = db_models.TemporalArtifactLink.__table__.alias("legacy_root_link")
        execution = db_models.TemporalExecutionCanonicalRecord.__table__
        candidates = (
            select(
                root.c.artifact_id,
                owner.c.namespace,
                execution.c.workflow_id,
                owner.c.run_id,
                func.row_number()
                .over(
                    partition_by=root.c.artifact_id,
                    order_by=(
                        case((execution.c.workflow_id.is_not(None), 0), else_=1),
                        owner.c.created_at,
                        owner.c.workflow_id,
                        owner.c.run_id,
                    ),
                )
                .label("owner_order"),
            )
            .select_from(
                root.outerjoin(
                    owner,
                    and_(
                        owner.c.artifact_id == root.c.artifact_id,
                        owner.c.link_type.in_(
                            _LEGACY_SAVED_WORK_OUTPUT_LINKS + _ASSESSMENT_ROOT_LINKS
                        ),
                    ),
                ).outerjoin(
                    execution,
                    and_(
                        execution.c.workflow_id == owner.c.workflow_id,
                        execution.c.namespace == owner.c.namespace,
                    ),
                )
            )
            .subquery()
        )
        query = select(
            candidates.c.artifact_id,
            candidates.c.namespace,
            candidates.c.workflow_id,
            candidates.c.run_id,
        ).where(candidates.c.owner_order == 1)
        result = await self._session.execute(query.order_by(candidates.c.artifact_id))
        return list(result.all())

    def _saved_definition_reference_exists(
        self, artifact_id: Any, *, now: datetime | None = None
    ) -> Any:
        """Exact saved schedule and Skill fields retain their current bytes."""
        schedule = db_models.RecurringWorkflowDefinition

        def matches(value):
            return value.in_(
                (artifact_id, "artifact:" + artifact_id, "artifact://" + artifact_id)
            )

        array = schedule.target["omnigentAuthorityArtifactRefs"]
        if self._session.get_bind().dialect.name == "postgresql":
            array = cast(array, JSONB)
            safe_array = case(
                (func.jsonb_typeof(array) == "array", array), else_=cast([], JSONB)
            )
            values = (
                func.jsonb_array_elements_text(safe_array)
                .table_valued("value")
                .render_derived()
            )
        else:
            safe_array = case(
                (func.json_type(array) == "array", array), else_=func.json("[]")
            )
            values = func.json_each(safe_array).table_valued("value")
        array_ref = exists(
            select(1).select_from(values).where(matches(values.c.value))
        ).correlate(schedule, db_models.TemporalArtifact)
        schedule_ref = (
            exists()
            .where(
                schedule.input_artifact_root_id.is_(None),
                or_(
                    *(
                        matches(schedule.target[path].as_string())
                        for path in _SCHEDULE_ARTIFACT_REF_PATHS
                    ),
                    array_ref,
                ),
            )
            .correlate(db_models.TemporalArtifact)
        )
        skill_ref = (
            exists()
            .where(matches(db_models.AgentSkillDefinition.artifact_ref))
            .correlate(db_models.TemporalArtifact)
        )
        current_root = (
            exists()
            .where(schedule.input_artifact_root_id == artifact_id)
            .correlate(db_models.TemporalArtifact)
        )
        return or_(
            schedule_ref,
            skill_ref,
            current_root,
            self._active_execution_reference_exists(artifact_id),
            self._required_dependency_reference_exists(artifact_id, now=now),
            self._legacy_saved_root_reference_exists(artifact_id, now=now),
        )

    @_artifact_authority_boundary
    async def has_saved_definition_reference(self, artifact_id: str) -> bool:
        return bool(
            await self._session.scalar(
                select(self._saved_definition_reference_exists(artifact_id))
            )
        )

    @_artifact_authority_boundary
    async def retain_schedule_inputs(self, target: Mapping[str, Any]) -> None:
        """Fence saved-pointer admission against GC until the caller commits."""
        for artifact_id in sorted(schedule_input_artifact_ids(target)):
            artifact = await self.get_artifact_for_update(artifact_id)
            if (
                artifact.status is not db_models.TemporalArtifactStatus.COMPLETE
                or artifact.hard_deleted_at is not None
            ):
                raise TemporalArtifactStateError(
                    f"Cannot retain schedule input {artifact_id}: artifact is not readable"
                )

    @_artifact_authority_boundary
    async def has_active_journal_reference(self, artifact_id: str) -> bool:
        """Live or still-uncompacted journals remain existing recovery data."""
        return bool(
            await self._session.scalar(
                select(self._active_journal_reference_exists(artifact_id))
            )
        )

    @_artifact_authority_boundary
    async def list_expired_artifacts(
        self,
        *,
        now: datetime,
        limit: int = 500,
    ) -> list[db_models.TemporalArtifact]:
        pinned_exists = (
            exists()
            .where(
                db_models.TemporalArtifactPin.artifact_id
                == db_models.TemporalArtifact.artifact_id
            )
            .correlate(db_models.TemporalArtifact)
        )

        stmt: Select[tuple[db_models.TemporalArtifact]] = (
            select(db_models.TemporalArtifact)
            .where(
                db_models.TemporalArtifact.expires_at.is_not(None),
                db_models.TemporalArtifact.expires_at <= now,
                db_models.TemporalArtifact.retention_class
                != db_models.TemporalArtifactRetentionClass.PINNED,
                db_models.TemporalArtifact.status
                != db_models.TemporalArtifactStatus.DELETED,
                ~pinned_exists,
                ~self._active_journal_reference_exists(
                    db_models.TemporalArtifact.artifact_id
                ).correlate(db_models.TemporalArtifact),
                ~self._saved_definition_reference_exists(
                    db_models.TemporalArtifact.artifact_id, now=now
                ),
            )
            .order_by(
                db_models.TemporalArtifact.expires_at.asc(),
                db_models.TemporalArtifact.created_at.asc(),
            )
            .limit(max(1, int(limit)))
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    @_artifact_authority_boundary
    async def list_deleted_for_hard_delete(
        self,
        *,
        cutoff: datetime,
        limit: int = 500,
    ) -> list[db_models.TemporalArtifact]:
        stmt: Select[tuple[db_models.TemporalArtifact]] = (
            select(db_models.TemporalArtifact)
            .where(
                db_models.pending_delete_at.is_not(None),
                db_models.pending_delete_at <= cutoff,
                ~self._active_journal_reference_exists(
                    db_models.TemporalArtifact.artifact_id
                ).correlate(db_models.TemporalArtifact),
                ~self._saved_definition_reference_exists(
                    db_models.TemporalArtifact.artifact_id
                ),
            )
            .order_by(db_models.pending_delete_at.asc())
            .limit(max(1, int(limit)))
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    def _purge_scope(
        self,
        *,
        cutoff: datetime,
        storage_backend: db_models.TemporalArtifactStorageBackend,
    ) -> list[Any]:
        artifact = db_models.TemporalArtifact
        return [
            artifact.hard_deleted_at.is_not(None),
            artifact.hard_deleted_at <= cutoff,
            artifact.storage_backend == storage_backend,
        ]

    def _purge_protections(self, *, now: datetime) -> list[Any]:
        """Conditions under which a supported consumer still needs a tombstone."""

        artifact = db_models.TemporalArtifact
        artifact_id = artifact.artifact_id
        claim = db_models.TemporalArtifactUseClaim

        def referenced(column: Any, *conditions: Any) -> Any:
            return (
                exists().where(column == artifact_id, *conditions).correlate(artifact)
            )

        # The pin row is the protection: soft deletion removes it but leaves
        # the PINNED retention class behind.
        return [
            referenced(db_models.TemporalArtifactPin.artifact_id),
            referenced(claim.artifact_id, claim.expires_at > now),
            # The remediation link would lose its context ref (ON DELETE SET
            # NULL); keep the tombstone as that run's diagnostic context.
            referenced(db_models.TemporalExecutionRemediationLink.context_artifact_ref),
            self._active_journal_reference_exists(artifact_id).correlate(artifact),
            self._saved_definition_reference_exists(artifact_id, now=now),
        ]

    def _purge_eligibility(
        self,
        *,
        cutoff: datetime,
        now: datetime,
        storage_backend: db_models.TemporalArtifactStorageBackend,
    ) -> list[Any]:
        """Tombstones past the horizon that no supported consumer still needs."""

        artifact = db_models.TemporalArtifact
        return [
            *self._purge_scope(cutoff=cutoff, storage_backend=storage_backend),
            # A pending intent means content deletion is not yet confirmed.
            ~exists()
            .where(
                db_models.TemporalArtifactDeletionIntent.artifact_id
                == artifact.artifact_id
            )
            .correlate(artifact),
            *(~protection for protection in self._purge_protections(now=now)),
        ]

    @_artifact_authority_boundary
    async def list_purge_candidates(
        self,
        *,
        cutoff: datetime,
        now: datetime,
        storage_backend: db_models.TemporalArtifactStorageBackend,
        limit: int = 500,
    ) -> list[tuple[str, str, datetime]]:
        """Lock one page of purgeable tombstones in purge order.

        Returns (artifact_id, storage_key, hard_deleted_at). Rows locked by a
        concurrent writer, such as a pin, claim or link insert holding its
        foreign-key lock, are skipped for a later pass.
        """
        artifact = db_models.TemporalArtifact
        stmt = (
            select(artifact.artifact_id, artifact.storage_key, artifact.hard_deleted_at)
            .where(
                *self._purge_eligibility(
                    cutoff=cutoff, now=now, storage_backend=storage_backend
                )
            )
            .order_by(artifact.hard_deleted_at.asc(), artifact.artifact_id.asc())
            .limit(max(1, int(limit)))
            .with_for_update(skip_locked=True, of=artifact)
        )
        result = await self._session.execute(stmt)
        return [(str(row[0]), str(row[1]), row[2]) for row in result.all()]

    @_artifact_authority_boundary
    async def count_protected_tombstones(
        self,
        *,
        frontier: datetime,
        now: datetime,
        storage_backend: db_models.TemporalArtifactStorageBackend,
    ) -> int:
        """Count tombstones up to ``frontier`` that a protection withholds.

        Candidate selection already walks these rows in hard-delete order, so
        bounding the count by the page's frontier keeps it to the same scan.
        """
        stmt = (
            select(func.count())
            .select_from(db_models.TemporalArtifact)
            .where(
                *self._purge_scope(cutoff=frontier, storage_backend=storage_backend),
                or_(*self._purge_protections(now=now)),
            )
        )
        return int(await self._session.scalar(stmt) or 0)

    @_artifact_authority_boundary
    async def filter_purge_eligible(
        self,
        artifact_ids: list[str],
        *,
        cutoff: datetime,
        now: datetime,
        storage_backend: db_models.TemporalArtifactStorageBackend,
    ) -> set[str]:
        """Recheck locked candidates against protections committed meanwhile."""
        if not artifact_ids:
            return set()
        stmt = select(db_models.TemporalArtifact.artifact_id).where(
            db_models.TemporalArtifact.artifact_id.in_(artifact_ids),
            *self._purge_eligibility(
                cutoff=cutoff, now=now, storage_backend=storage_backend
            ),
        )
        result = await self._session.execute(stmt)
        return {str(value) for value in result.scalars().all()}

    @_artifact_authority_boundary
    async def storage_keys_with_live_reference(
        self,
        *,
        storage_backend: db_models.TemporalArtifactStorageBackend,
        storage_keys: set[str],
    ) -> set[str]:
        if not storage_keys:
            return set()
        stmt = (
            select(db_models.TemporalArtifact.storage_key)
            .where(
                db_models.TemporalArtifact.storage_backend == storage_backend,
                db_models.TemporalArtifact.storage_key.in_(storage_keys),
                or_(
                    db_models.TemporalArtifact.hard_deleted_at.is_(None),
                    self._saved_definition_reference_exists(
                        db_models.TemporalArtifact.artifact_id
                    ),
                ),
            )
            .distinct()
        )
        result = await self._session.execute(stmt)
        return {str(value) for value in result.scalars().all()}

    @_artifact_authority_boundary
    async def purge_artifacts(self, artifact_ids: list[str]) -> tuple[int, int]:
        """Delete tombstone rows and their links; return (rows, links)."""
        if not artifact_ids:
            return 0, 0
        links = await self._session.execute(
            delete(db_models.TemporalArtifactLink).where(
                db_models.TemporalArtifactLink.artifact_id.in_(artifact_ids)
            )
        )
        # Only expired claims can remain; eligibility excludes live ones.
        await self._session.execute(
            delete(db_models.TemporalArtifactUseClaim).where(
                db_models.TemporalArtifactUseClaim.artifact_id.in_(artifact_ids)
            )
        )
        rows = await self._session.execute(
            delete(db_models.TemporalArtifact).where(
                db_models.TemporalArtifact.artifact_id.in_(artifact_ids)
            )
        )
        return int(rows.rowcount or 0), int(links.rowcount or 0)

    @_artifact_authority_boundary
    async def get_artifact_for_update(
        self, artifact_id: str, *, wait: bool = True
    ) -> db_models.TemporalArtifact:
        """Return the artifact row locked for a destructive-action recheck."""
        stmt: Select[tuple[db_models.TemporalArtifact]] = (
            select(db_models.TemporalArtifact)
            .where(db_models.TemporalArtifact.artifact_id == artifact_id)
            .with_for_update(skip_locked=not wait)
            # A waiter may have loaded this row before another transaction
            # deleted it. The lock must return the committed state, not that
            # earlier identity-map copy.
            .execution_options(populate_existing=True)
        )
        result = await self._session.execute(stmt)
        artifact = result.scalars().first()
        if artifact is None:
            if not wait and await self._session.scalar(
                select(
                    exists().where(
                        db_models.TemporalArtifact.artifact_id == artifact_id
                    )
                )
            ):
                raise TemporalArtifactUnavailableError(
                    artifact_id, dependency="authority", operation="lock_dependencies"
                )
            raise _missing_artifact_error(artifact_id)
        return artifact

    @_artifact_authority_boundary
    async def acquire_use_claim(
        self,
        *,
        artifact_id: str,
        owner_principal: str,
        request_id: str,
        operation_kind: str,
        expires_at: datetime,
    ) -> db_models.TemporalArtifactUseClaim:
        """Insert one operation-scoped use claim (idempotent per request)."""
        owner = (owner_principal or "").strip()
        request = (request_id or "").strip()
        kind = (operation_kind or "").strip().lower()
        if not owner:
            raise TemporalArtifactValidationError("use claim owner must not be blank")
        if not request:
            raise TemporalArtifactValidationError(
                "use claim request_id must not be blank"
            )
        if kind not in _saved_work_retention.SAVED_WORK_OPERATION_KINDS:
            raise TemporalArtifactValidationError(
                f"unsupported use-claim operation kind {operation_kind!r}"
            )
        existing_stmt: Select[tuple[db_models.TemporalArtifactUseClaim]] = (
            select(db_models.TemporalArtifactUseClaim)
            .where(
                db_models.TemporalArtifactUseClaim.artifact_id == artifact_id,
                db_models.TemporalArtifactUseClaim.owner_principal == owner,
                db_models.TemporalArtifactUseClaim.request_id == request,
            )
            .limit(1)
        )
        existing = (await self._session.execute(existing_stmt)).scalars().first()
        if existing is not None:
            # Re-admitting the same operation extends, never shortens, its
            # protection so a long or resumed operation outlives the first TTL.
            current = existing.expires_at
            if current.tzinfo is None:
                current = current.replace(tzinfo=UTC)
            if current < expires_at:
                existing = (
                    await self._session.execute(
                        update(db_models.TemporalArtifactUseClaim)
                        .where(db_models.TemporalArtifactUseClaim.id == existing.id)
                        .values(expires_at=expires_at)
                        .returning(db_models.TemporalArtifactUseClaim),
                        execution_options={
                            "autoflush": False,
                            "synchronize_session": "fetch",
                            "populate_existing": True,
                        },
                    )
                ).scalar_one()
            return existing
        # Execute directly so an optional observation's savepoint owner is
        # responsible for recovery. ORM flush can attempt its own rollback and
        # replace the write error with a failed-rollback error.
        return (
            await self._session.execute(
                insert(db_models.TemporalArtifactUseClaim)
                .values(
                    id=uuid4(),
                    artifact_id=artifact_id,
                    owner_principal=owner,
                    request_id=request,
                    operation_kind=kind,
                    expires_at=expires_at,
                )
                .returning(db_models.TemporalArtifactUseClaim),
                execution_options={"autoflush": False},
            )
        ).scalar_one()

    @_artifact_authority_boundary
    async def release_use_claim(
        self,
        *,
        artifact_id: str,
        owner_principal: str,
        request_id: str,
    ) -> bool:
        """Release exactly one operation's claim; never touches other claims."""
        stmt = delete(db_models.TemporalArtifactUseClaim).where(
            db_models.TemporalArtifactUseClaim.artifact_id == artifact_id,
            db_models.TemporalArtifactUseClaim.owner_principal == owner_principal,
            db_models.TemporalArtifactUseClaim.request_id == request_id,
        )
        result = await self._session.execute(stmt)
        return (result.rowcount or 0) > 0

    @_artifact_authority_boundary
    async def release_use_claims_for_request(
        self,
        *,
        owner_principal: str,
        request_id: str,
    ) -> int:
        """Release one operation's claims on every artifact it protected."""
        stmt = delete(db_models.TemporalArtifactUseClaim).where(
            db_models.TemporalArtifactUseClaim.owner_principal == owner_principal,
            db_models.TemporalArtifactUseClaim.request_id == request_id,
        )
        result = await self._session.execute(stmt)
        return int(result.rowcount or 0)

    @_artifact_authority_boundary
    async def list_use_claims(
        self, artifact_id: str
    ) -> list[db_models.TemporalArtifactUseClaim]:
        stmt: Select[tuple[db_models.TemporalArtifactUseClaim]] = (
            select(db_models.TemporalArtifactUseClaim)
            .where(db_models.TemporalArtifactUseClaim.artifact_id == artifact_id)
            .order_by(
                db_models.TemporalArtifactUseClaim.created_at.asc(),
                db_models.TemporalArtifactUseClaim.id.asc(),
            )
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    @_artifact_authority_boundary
    async def list_live_use_claims(
        self, artifact_id: str, *, now: datetime
    ) -> list[db_models.TemporalArtifactUseClaim]:
        stmt: Select[tuple[db_models.TemporalArtifactUseClaim]] = (
            select(db_models.TemporalArtifactUseClaim)
            .where(
                db_models.TemporalArtifactUseClaim.artifact_id == artifact_id,
                db_models.TemporalArtifactUseClaim.expires_at > now,
            )
            .order_by(
                db_models.TemporalArtifactUseClaim.created_at.asc(),
                db_models.TemporalArtifactUseClaim.id.asc(),
            )
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    @_artifact_authority_boundary
    async def has_live_use_claim(self, artifact_id: str, *, now: datetime) -> bool:
        stmt = (
            select(db_models.TemporalArtifactUseClaim.id)
            .where(
                db_models.TemporalArtifactUseClaim.artifact_id == artifact_id,
                db_models.TemporalArtifactUseClaim.expires_at > now,
            )
            .limit(1)
        )
        result = await self._session.execute(stmt)
        return result.scalar() is not None

    @_artifact_authority_boundary
    async def prune_expired_use_claims(self, *, now: datetime) -> int:
        """Delete expired claims so stale cleanup never pins data forever."""
        stmt = delete(db_models.TemporalArtifactUseClaim).where(
            db_models.TemporalArtifactUseClaim.expires_at <= now
        )
        result = await self._session.execute(stmt)
        return int(result.rowcount or 0)

    @_artifact_authority_boundary
    async def count_live_claims_for_owner(
        self, owner_principal: str, *, now: datetime
    ) -> int:
        from sqlalchemy import func as _func

        stmt = select(_func.count()).where(
            db_models.TemporalArtifactUseClaim.owner_principal == owner_principal,
            db_models.TemporalArtifactUseClaim.expires_at > now,
        )
        result = await self._session.execute(stmt)
        return int(result.scalar() or 0)

    @_artifact_authority_boundary
    async def quota_usage_for_scope(self, scope: str) -> dict[str, int]:
        """Compute per-scope logical vs physical byte usage from live rows."""
        from sqlalchemy import func as _func

        logical_stmt = select(
            _func.coalesce(_func.sum(db_models.TemporalArtifact.size_bytes), 0)
        ).where(
            db_models.TemporalArtifact.created_by_principal == scope,
            db_models.TemporalArtifact.hard_deleted_at.is_(None),
        )
        logical = int((await self._session.execute(logical_stmt)).scalar() or 0)
        physical_stmt = (
            select(
                db_models.TemporalArtifact.storage_key,
                _func.max(db_models.TemporalArtifact.size_bytes),
            )
            .where(
                db_models.TemporalArtifact.created_by_principal == scope,
                db_models.TemporalArtifact.hard_deleted_at.is_(None),
                db_models.TemporalArtifact.size_bytes.is_not(None),
            )
            .group_by(db_models.TemporalArtifact.storage_key)
        )
        rows = (await self._session.execute(physical_stmt)).all()
        # Physical bytes deduplicate per storage key within the scope: shared
        # blobs count once physically while each logical reference keeps its
        # own logical charge.
        physical = int(sum(int(row[1] or 0) for row in rows))
        return {"logicalBytes": logical, "physicalBytes": physical}

    @_artifact_authority_boundary
    async def record_deletion_intent(
        self, *, artifact_id: str, principal: str
    ) -> db_models.TemporalArtifactDeletionIntent:
        existing = await self.get_deletion_intent(artifact_id)
        if existing is not None:
            return existing
        intent = db_models.TemporalArtifactDeletionIntent(
            artifact_id=artifact_id,
            initiated_by_principal=principal,
            attempts=0,
            last_error=None,
        )
        self._session.add(intent)
        await self._session.flush()
        return intent

    @_artifact_authority_boundary
    async def get_deletion_intent(
        self, artifact_id: str
    ) -> db_models.TemporalArtifactDeletionIntent | None:
        model = db_models.TemporalArtifactDeletionIntent
        # Cleanup pages hold ORM objects across commits. Another owner may
        # clear an intent in between, so its cached presence is not authority
        # to skip recording a new recoverable object-store attempt.
        intent = await self._session.get(model, artifact_id, populate_existing=True)
        if intent is None:
            key = self._session.identity_key(model, artifact_id)
            stale = self._session.identity_map.get(key)
            if stale is not None:
                self._session.expunge(stale)
        return intent

    @_artifact_authority_boundary
    async def note_deletion_attempt(
        self, *, artifact_id: str, error: str | None
    ) -> None:
        # A sweep page can retain an intent after another cleanup owner has
        # cleared it. Update the current row atomically: an absent intent is
        # already reconciled, and concurrent attempts must not lose increments.
        intent = db_models.TemporalArtifactDeletionIntent
        await self._session.execute(
            update(intent)
            .where(intent.artifact_id == artifact_id)
            .values(
                attempts=intent.attempts + 1,
                last_error=error,
                updated_at=datetime.now(UTC),
            )
            .execution_options(synchronize_session="fetch")
        )

    @_artifact_authority_boundary
    async def clear_deletion_intent(self, artifact_id: str) -> None:
        await self._session.execute(
            delete(db_models.TemporalArtifactDeletionIntent)
            .where(db_models.TemporalArtifactDeletionIntent.artifact_id == artifact_id)
            .execution_options(synchronize_session="fetch")
        )

    @_artifact_authority_boundary
    async def list_pending_deletion_intents(
        self, *, limit: int = 500
    ) -> list[db_models.TemporalArtifactDeletionIntent]:
        stmt: Select[tuple[db_models.TemporalArtifactDeletionIntent]] = (
            select(db_models.TemporalArtifactDeletionIntent)
            .order_by(
                db_models.TemporalArtifactDeletionIntent.created_at.asc(),
                db_models.TemporalArtifactDeletionIntent.artifact_id.asc(),
            )
            .limit(max(1, int(limit)))
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())


def _expired_without_pin_class(
    artifact: db_models.TemporalArtifact, now: datetime
) -> bool:
    """Past expiry and not pinned by class: only a reference can still hold it."""
    expiry = artifact.expires_at
    if expiry is not None and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)
    return (
        expiry is not None
        and expiry <= now
        and artifact.retention_class
        is not db_models.TemporalArtifactRetentionClass.PINNED
    )


class _PageReads:
    """What deciding reads of a page of artifacts needs, read for the whole page.

    Each fact is read for every artifact of the page the first time any one of
    them needs it, so a page costs a fixed number of statements however many
    artifacts it holds. Anything outside the page is read per artifact as
    before. One object serves one request of one caller and ends with it, so a
    run's ownership is looked up once per request and never reused by another.
    """

    def __init__(self, repository: TemporalArtifactRepository) -> None:
        self._repository = repository
        self._artifacts: dict[str, db_models.TemporalArtifact] = {}
        self._previews: dict[str, db_models.TemporalArtifact] = {}
        self._links: dict[str, list[db_models.TemporalArtifactLink]] = {}
        self._pinned: dict[str, bool] = {}
        self._held: dict[str, bool] = {}
        self._linked_owner: dict[str, dict[str, bool]] = {}
        self._owned_runs: dict[str, bool] = {}
        self._run_owners: dict[str, str | None] = {}
        self._previews_current = False

    def add(self, artifacts: Iterable[db_models.TemporalArtifact]) -> None:
        for artifact in artifacts:
            self._artifacts[artifact.artifact_id] = artifact
            self._previews_current = False

    def narrow(self, artifacts: Iterable[db_models.TemporalArtifact]) -> None:
        """Keep only the artifacts the page returns."""
        self._artifacts = {artifact.artifact_id: artifact for artifact in artifacts}

    @staticmethod
    async def _cover(cache, artifact_id, ids, load):
        """A fact from ``cache``, reading it for every uncovered id on a miss."""
        if artifact_id not in cache:
            covered = ids()
            if artifact_id not in covered:
                return None
            cache.update(await load([i for i in covered if i not in cache]))
        return cache[artifact_id]

    async def links(self, artifact_id: str) -> list[db_models.TemporalArtifactLink]:
        async def load(ids):
            found = {artifact_id: [] for artifact_id in ids}
            for link in await self._repository.list_links_for_artifacts(ids):
                found[link.artifact_id].append(link)
            return found

        links = await self._cover(
            self._links, artifact_id, lambda: self._artifacts, load
        )
        if links is None:
            return await self._repository.list_links(artifact_id)
        return links

    async def pinned(self, artifact_id: str) -> bool:
        async def load(ids):
            pinned = await self._repository.pinned_artifact_ids(ids)
            return {artifact_id: artifact_id in pinned for artifact_id in ids}

        found = await self._cover(
            self._pinned, artifact_id, lambda: self._artifacts, load
        )
        if found is None:
            return await self._repository.get_pin(artifact_id) is not None
        return found

    async def load_previews(self) -> None:
        """Bring the page's previews into the session in one query.

        ``get_artifact`` then finds them, and their sources, without SQL.
        """
        if self._previews_current:
            return
        self._previews_current = True
        wanted = {
            str(preview_id)
            for artifact in self._artifacts.values()
            if (preview_id := (artifact.metadata_json or {}).get("preview_artifact_id"))
        } - set(self._previews)
        if wanted:
            for preview in await self._repository.get_artifacts(sorted(wanted)):
                self._previews[preview.artifact_id] = preview

    async def held(self, artifact_id: str, *, now: datetime) -> bool | None:
        """Whether an expired page artifact or preview is still held, if read here."""

        def expired():
            return {
                artifact_id
                for artifact_id, artifact in (self._artifacts | self._previews).items()
                if _expired_without_pin_class(artifact, now)
            }

        async def load(ids):
            held = await self._repository.held_past_expiry(ids, now=now)
            return {artifact_id: artifact_id in held for artifact_id in ids}

        return await self._cover(self._held, artifact_id, expired, load)

    async def owns_linked_execution(self, artifact_id: str, principal: str) -> bool:
        async def load(ids):
            owned = await self._repository.with_owned_linked_execution(
                ids, principal=principal
            )
            return {artifact_id: artifact_id in owned for artifact_id in ids}

        found = await self._cover(
            self._linked_owner.setdefault(principal, {}),
            artifact_id,
            lambda: self._artifacts,
            load,
        )
        if found is None:
            return await self._repository.principal_owns_linked_execution(
                artifact_id=artifact_id, principal=principal
            )
        return found

    async def owns_run(self, admission: Any, run: str) -> bool:
        from moonmind.security.run_access import owns_run

        if run not in self._owned_runs:
            self._owned_runs[run] = await owns_run(admission, run)
        return self._owned_runs[run]

    async def run_owner_id(self, run: str) -> str | None:
        from moonmind.security.run_access import run_owner_id

        if run not in self._run_owners:
            self._run_owners[run] = await run_owner_id(run)
        return self._run_owners[run]


class ArtifactTransactionOwnership(str, Enum):
    """The application chooses who makes artifact mutations durable."""

    CALLER = "caller"
    STANDALONE = "standalone"


class TemporalArtifactService:
    """Service implementing Temporal artifact semantics for local/dev runtime."""

    def __init__(
        self,
        repository: TemporalArtifactRepository,
        *,
        transaction_ownership: ArtifactTransactionOwnership = ArtifactTransactionOwnership.STANDALONE,
        store: TemporalArtifactStore | None = None,
        default_namespace: str | None = None,
        presign_ttl_seconds: int | None = None,
        direct_upload_max_bytes: int | None = None,
        lifecycle_hard_delete_after_seconds: int | None = None,
        lifecycle_purge_after_seconds: int | None = None,
    ) -> None:
        self._repository = repository
        self._reset_dependency_scan()
        self._transaction_ownership = ArtifactTransactionOwnership(
            transaction_ownership
        )
        self._store: TemporalArtifactStore = store or self._build_store_from_settings()
        self._default_namespace = (
            default_namespace
            or settings.workflow.temporal_artifact_default_namespace
            or "default"
        )
        self._presign_ttl_seconds = max(
            1,
            int(
                presign_ttl_seconds
                if presign_ttl_seconds is not None
                else settings.workflow.temporal_artifact_presign_ttl_seconds
            ),
        )
        configured_limit = (
            direct_upload_max_bytes
            if direct_upload_max_bytes is not None
            else settings.workflow.temporal_artifact_direct_upload_max_bytes
        )
        self._direct_upload_max_bytes = max(1, int(configured_limit))
        hard_delete_after_seconds = (
            lifecycle_hard_delete_after_seconds
            if lifecycle_hard_delete_after_seconds is not None
            else settings.workflow.temporal_artifact_lifecycle_hard_delete_after_seconds
        )
        purge_after_seconds = (
            lifecycle_purge_after_seconds
            if lifecycle_purge_after_seconds is not None
            else settings.workflow.temporal_artifact_lifecycle_purge_after_seconds
        )
        self._lifecycle = _StorageLifecycleConfig(
            hard_delete_after=timedelta(seconds=max(0, int(hard_delete_after_seconds))),
            purge_after=timedelta(seconds=max(0, int(purge_after_seconds))),
        )

    async def assessment_occurrence(self, *, access: ArtifactAccessContext):
        """Recheck continuing limits for passive evidence work without network rights."""
        from api_service.db.models import AssessmentOccurrenceRecord, TemporalExecutionCanonicalRecord
        from api_service.services.assessment_authorizations import admit_assessment_occurrence

        access = ArtifactAccessContext.require(access)
        if not access.execution_principal:
            raise TemporalArtifactAuthorizationError("assessment requires execution admission")
        workflow_id = access.execution_principal.removeprefix("workflow:")
        source = await self._repository._session.get(TemporalExecutionCanonicalRecord, workflow_id)
        if source is None:
            occurrence = await self._repository._session.get(AssessmentOccurrenceRecord, workflow_id)
            if occurrence is None:
                return None
        elif not (source.parameters or {}).get("assessmentScope"):
            return None
        result = await admit_assessment_occurrence(self._repository._session, workflow_id=workflow_id)
        await self._finish_mutation()
        return result

    async def record_assessment_occurrence_evidence(self, *, access: ArtifactAccessContext, comparison_ref: str):
        """Attach the existing typed comparison, never infer success from disappearance."""
        from api_service.db.models import AssessmentOccurrenceRecord
        from moonmind.security.assessments import Comparison

        access = ArtifactAccessContext.require(access)
        if not access.execution_principal:
            raise TemporalArtifactAuthorizationError("assessment requires execution admission")
        workflow_id = access.execution_principal.removeprefix("workflow:")
        source = await self._repository._session.get(AssessmentOccurrenceRecord, workflow_id)
        if source is None:
            return
        _, payload = await self.read(artifact_id=comparison_ref, access=access)
        comparison = Comparison.model_validate_json(payload)
        # Lock only after the read owner has completed any standalone mutation.
        source = await self._repository._session.get(
            AssessmentOccurrenceRecord, workflow_id, populate_existing=True, with_for_update=True,
        )
        occurrence = dict(source.authority_json)
        evidence = dict(occurrence.get("observations") or {})
        evidence[comparison_ref] = {
            "scanRef": comparison.scan_ref,
            "observedAt": comparison.observation.observed_at.isoformat(),
            "expiresAt": comparison.observation.expires_at.isoformat(),
            "coverage": comparison.coverage_status,
            "baselineStatus": comparison.baseline_status,
            "counts": comparison.counts,
            "intelligenceChanges": list(comparison.intelligence_changes),
        }
        occurrence.update(observations=evidence, evidenceRefs=list(evidence),
                          coverage=comparison.coverage_status,
                          comparisonDisposition=comparison.baseline_status)
        source.authority_json = occurrence
        await self._finish_mutation()

    async def _finish_mutation(self) -> None:
        """Flush borrowed work; only a standalone owner may publish it."""
        if self._transaction_ownership is ArtifactTransactionOwnership.CALLER:
            await self._repository.flush()
        else:
            await self._repository.commit()

    def _require_standalone_use(self) -> None:
        if self._transaction_ownership is ArtifactTransactionOwnership.CALLER:
            raise TemporalArtifactValidationError(
                "This artifact operation requires a standalone transaction owner"
            )

    @staticmethod
    def _build_store_from_settings() -> TemporalArtifactStore:
        backend = settings.workflow.temporal_artifact_backend
        if backend == db_models.TemporalArtifactStorageBackend.LOCAL_FS.value:
            return LocalTemporalArtifactStore(settings.workflow.temporal_artifact_root)
        if backend == db_models.TemporalArtifactStorageBackend.S3.value:
            try:
                return S3TemporalArtifactStore(
                    endpoint_url=settings.workflow.temporal_artifact_s3_endpoint,
                    bucket=settings.workflow.temporal_artifact_s3_bucket,
                    access_key_id=settings.workflow.temporal_artifact_s3_access_key_id,
                    secret_access_key=settings.workflow.temporal_artifact_s3_secret_access_key,
                    region_name=settings.workflow.temporal_artifact_s3_region,
                    use_ssl=settings.workflow.temporal_artifact_s3_use_ssl,
                    public_endpoint_url=settings.workflow.temporal_artifact_s3_public_endpoint,
                )
            except Exception as exc:
                _raise_storage_error(exc, artifact_id="", operation="initialize_store")
        raise TemporalArtifactValidationError(
            f"Unsupported temporal artifact backend '{backend}'"
        )

    @staticmethod
    def _coerce_execution_ref(
        link: dict[str, Any] | ExecutionRef | None,
    ) -> ExecutionRef | None:
        if link is None:
            return None
        if isinstance(link, ExecutionRef):
            return link
        namespace = str(link.get("namespace") or "").strip()
        workflow_id = str(link.get("workflow_id") or "").strip()
        run_id = str(link.get("run_id") or "").strip()
        link_type = str(link.get("link_type") or "").strip()
        if not namespace or not workflow_id or not run_id or not link_type:
            raise TemporalArtifactValidationError(
                "link requires namespace, workflow_id, run_id, and link_type"
            )
        return ExecutionRef(
            namespace=namespace,
            workflow_id=workflow_id,
            run_id=run_id,
            link_type=link_type,
            label=(link.get("label") or None),
            created_by_activity_type=(link.get("created_by_activity_type") or None),
            created_by_worker=(link.get("created_by_worker") or None),
        )

    @staticmethod
    def _owner_principal(artifact: db_models.TemporalArtifact) -> str:
        return (artifact.created_by_principal or "").strip()

    @staticmethod
    def _is_service_principal(principal: str) -> bool:
        return principal.startswith("service:")

    @staticmethod
    def _is_workflow_principal(principal: str) -> bool:
        return principal.startswith("workflow:")

    @staticmethod
    def _is_instance_operator_principal(principal: str | None) -> bool:
        """Whether a principal is a person the HTTP API admitted.

        That is the stable ``operator`` principal or a person's owner UUID.
        ``system`` and the ``workflow:``/``service:`` principals are machines,
        which stay bound to their own execution. A person reaches only what
        their admission may read or drive, never raw restricted bytes or
        quarantined content, which keep their owning checks.
        """
        text = str(principal or "").strip()
        if not text:
            return False
        if text.startswith("service:") or text.startswith("workflow:"):
            return False
        if text == "operator":
            return True
        # Legacy human-owner strings (UUIDs) are operator provenance for the
        # HTTP operator identity. The bare ``system`` owner value is not.
        if text == "system":
            return False
        try:
            from uuid import UUID as _UUID

            _UUID(text)
            return True
        except Exception:
            return False

    async def _admitted_caller_reads(
        self,
        artifact: db_models.TemporalArtifact,
        admission: Any,
        reads: _PageReads | None = None,
    ) -> bool:
        """Whether an admitted person may read an artifact.

        Their own and their runs' are readable. Anything else needs an
        administrator, whose read is recorded. Shared content, such as a system
        skill, reaches a launch as a verified input of its own catalog.
        """
        from moonmind.security.run_access import (
            reaches_every_run,
            record_administrator_read,
        )

        creator = self._owner_principal(artifact)
        if reaches_every_run(admission) or creator == admission.owner_id:
            return True
        reads = reads or _PageReads(self._repository)
        links = await reads.links(artifact.artifact_id)
        runs = {link.workflow_id for link in links if link.workflow_id}
        if producer := self._workflow_id_for_principal(creator):
            runs.add(producer)
        for run in sorted(runs):
            if await reads.owns_run(admission, run):
                return True
        if not admission.is_admin:
            return False
        # Recorded for the run that made it, so that its owner sees the read.
        run = min(self._producing_runs(artifact, links) or runs, default=None)
        owner = creator if names_owner(creator) else None
        await record_administrator_read(
            admission,
            run or artifact.artifact_id,
            owner_id=await reads.run_owner_id(run) if run else owner,
            what=f"artifact {artifact.artifact_id}",
        )
        return True

    @staticmethod
    def _workflow_id_for_principal(principal: str | None) -> str | None:
        """Return the workflow id for an execution-scoped principal."""
        text = str(principal or "").strip()
        if not text.startswith("workflow:"):
            return None
        candidate = text[len("workflow:"):].strip()
        return candidate or None

    def _assert_read_access(
        self,
        artifact: db_models.TemporalArtifact,
        *,
        access: ArtifactAccessContext,
    ) -> None:
        access = ArtifactAccessContext.require(access)
        principal = access.principal
        owner = self._owner_principal(artifact)
        candidates = access.candidates
        if access.execution_principal is None and owner in candidates:
            return
        # No blanket service-principal bypass: a bare service principal
        # without an admitted user/execution scope is denied here; linked
        # execution ownership is checked by the async wrapper for
        # non-service candidates. Service-to-service readers (for example
        # managed checkpoint restore) must carry the capture owner via
        # ``admitted_principal``.
        if candidates == {principal} and self._is_service_principal(principal):
            raise TemporalArtifactAuthorizationError(
                f"principal '{principal}' cannot read artifact "
                f"{artifact.artifact_id} without an admitted scope; "
                "service readers must carry trusted execution admission"
            )
        if any(
            not self._is_service_principal(candidate) for candidate in candidates
        ):
            # Defer to linked-execution check in the async wrapper.
            raise TemporalArtifactAuthorizationError(
                f"principal '{principal}' cannot read artifact {artifact.artifact_id}"
            )
        raise TemporalArtifactAuthorizationError(
            f"principal '{principal}' cannot read artifact {artifact.artifact_id}"
        )

    async def _assert_artifact_read_access(
        self,
        artifact: db_models.TemporalArtifact,
        *,
        access: ArtifactAccessContext,
        reads: _PageReads | None = None,
    ) -> None:
        access = ArtifactAccessContext.require(access)
        principal = access.principal
        if (artifact.metadata_json or {}).get("preview_of"):
            source = await self._preview_source(artifact)
            # A generated safe representation inherits current metadata
            # authority, never raw rights or historical creator ownership.
            # Raw quarantine intentionally leaves authorized safe diagnostics
            # readable, matching compute_preview; revocation and expiry do not.
            await self._assert_artifact_read_access(source, access=access, reads=reads)
            await self._validate_retained_availability(source, reads=reads)
            return
        if artifact.artifact_id in access.admitted_inputs:
            return
        if access.admission is not None:
            if await self._admitted_caller_reads(artifact, access.admission, reads):
                return
            # Another person's artifact answers as a missing one.
            raise _missing_artifact_error(artifact.artifact_id)
        # Execution-scoped workflow principals may read artifacts linked to
        # their own execution without an operator bypass.
        for candidate in access.candidates:
            workflow_id = self._workflow_id_for_principal(candidate)
            if workflow_id is None:
                continue
            reads = reads or _PageReads(self._repository)
            links = await reads.links(artifact.artifact_id)
            if any(
                str(getattr(link, "workflow_id", "") or "").strip() == workflow_id
                for link in links
            ):
                return
        try:
            self._assert_read_access(artifact, access=access)
            return
        except TemporalArtifactAuthorizationError:
            pass
        candidates = access.candidates
        for candidate in candidates:
            if self._is_service_principal(candidate):
                continue
            reads = reads or _PageReads(self._repository)
            if await reads.owns_linked_execution(artifact.artifact_id, candidate):
                return
        raise TemporalArtifactAuthorizationError(
            f"principal '{principal}' cannot read artifact {artifact.artifact_id}"
        )

    async def _preview_source(
        self,
        preview: db_models.TemporalArtifact,
    ) -> db_models.TemporalArtifact:
        metadata = preview.metadata_json or {}
        if (
            preview.redaction_level
            is not db_models.TemporalArtifactRedactionLevel.PREVIEW_ONLY
            or metadata.get("transformation") != EVIDENCE_TRANSFORMATION_VERSION
        ):
            raise TemporalArtifactStateError(
                "Safe artifact preview requires regeneration"
            )
        source = await self._repository.get_artifact(
            str(metadata.get("preview_of") or "")
        )
        source_metadata = source.metadata_json or {}
        if (
            source.artifact_id == preview.artifact_id
            or source_metadata.get("preview_of")
            or source.redaction_level
            is not db_models.TemporalArtifactRedactionLevel.RESTRICTED
            or source_metadata.get("preview_artifact_id") != preview.artifact_id
        ):
            raise TemporalArtifactStateError("Artifact preview relationship is invalid")
        return source

    async def _assert_mutation_access(
        self,
        artifact: db_models.TemporalArtifact,
        *,
        principal: str,
    ) -> None:
        # The single operator controls every artifact; machine
        # (workflow:/service:) mutation stays owner-bound.
        owner = self._owner_principal(artifact)
        if self._is_instance_operator_principal(principal):
            if owner == principal or await self._person_controls(artifact, principal):
                return
            raise _missing_artifact_error(artifact.artifact_id)
        if owner and owner != principal and not self._is_service_principal(principal):
            raise TemporalArtifactAuthorizationError(
                f"principal '{principal}' cannot mutate artifact {artifact.artifact_id}"
            )

    async def _person_controls(
        self, artifact: db_models.TemporalArtifact, principal: str
    ) -> bool:
        """Whether a person may change an artifact their principal did not make.

        That is one a service made for a run of theirs, never another person's.
        """
        from moonmind.security.run_access import principal_owner_id, run_owner_id

        person = await principal_owner_id(principal)
        if person == OPERATOR_OWNER_ID:
            return True
        if names_owner(self._owner_principal(artifact)):
            return False
        runs = self._producing_runs(
            artifact, await self._repository.list_links(artifact.artifact_id)
        )
        for run in sorted(runs):
            if await run_owner_id(run) != person:
                return False
        return bool(runs)

    def _producing_runs(
        self,
        artifact: db_models.TemporalArtifact,
        links: Iterable[db_models.TemporalArtifactLink],
    ) -> set[str]:
        """Runs that made an artifact, leaving out those that only used it.

        A run that uses another's output is linked to it as well, under any link
        type, but later than the run that made it. An ``input.`` link made after
        the artifact is a use even when it is the first: shared content, such as
        a catalog Skill, has no producing run.
        """
        if producer := self._workflow_id_for_principal(self._owner_principal(artifact)):
            return {producer}
        made = [
            link
            for link in links
            if link.workflow_id
            and (
                not link.link_type.startswith("input.")
                or link.created_at <= artifact.created_at
            )
        ]
        first = min((link.created_at for link in made), default=None)
        return {link.workflow_id for link in made if link.created_at == first}

    @staticmethod
    def _is_quarantined(artifact: db_models.TemporalArtifact) -> bool:
        """Metadata-based quarantine state for the raw-serving boundary."""
        metadata = dict(artifact.metadata_json or {})
        flagged = (
            str(metadata.get("quarantine", "")).strip().lower()
            not in {"", "false", "no", "0"}
        )
        marked = (
            str(metadata.get("availability", "")).strip().lower() == "quarantined"
        )
        return bool(flagged or marked)

    def _assert_not_quarantined(
        self,
        artifact: db_models.TemporalArtifact,
    ) -> None:
        if self._is_quarantined(artifact):
            raise TemporalArtifactStateError(
                "SAVED_WORK_QUARANTINED: artifact "
                f"{artifact.artifact_id} is quarantined; raw bytes are "
                "unavailable, use preview/diagnostics"
            )

    def _raw_access_allowed(
        self,
        artifact: db_models.TemporalArtifact,
        *,
        access: ArtifactAccessContext,
    ) -> bool:
        access = ArtifactAccessContext.require(access)
        recovery_principal = "operator" if access.operator_recovery else None
        if self._is_quarantined(artifact):
            # Quarantined bytes are never served raw, even to the owner or
            # an admitted scope, and even in local mode: quarantine is a
            # data-safety state, not an authentication decision. The trusted
            # preview path reads through an explicit internal bypass instead.
            return False
        if (
            artifact.redaction_level
            is not db_models.TemporalArtifactRedactionLevel.RESTRICTED
        ):
            return True
        owner = self._owner_principal(artifact)
        candidates = access.candidates
        if access.execution_principal is None and owner and owner in candidates:
            return True
        # HTTP operator recovery is access-only: unlike admitted_principal it
        # never replaces the owner of observed claims or quota accounting.
        if owner == "operator" and recovery_principal == "operator":
            return True
        if ("operator" in candidates or recovery_principal == "operator") and getattr(
            artifact, "operator_recovery_granted", False
        ):
            return True
        # No blanket service-principal bypass for restricted bytes.
        return False

    def _assert_raw_access(
        self,
        artifact: db_models.TemporalArtifact,
        *,
        access: ArtifactAccessContext,
    ) -> None:
        access = ArtifactAccessContext.require(access)
        principal = access.principal
        if self._raw_access_allowed(artifact, access=access):
            return
        raise TemporalArtifactAuthorizationError(
            f"principal '{principal}' cannot access restricted raw artifact {artifact.artifact_id}"
        )

    async def _assert_artifact_raw_access(
        self,
        artifact: db_models.TemporalArtifact,
        *,
        access: ArtifactAccessContext,
    ) -> None:
        access = ArtifactAccessContext.require(access)
        principal = access.principal
        self._assert_not_quarantined(artifact)
        if await self._artifact_raw_access_allowed(artifact, access=access):
            return
        raise TemporalArtifactAuthorizationError(
            f"principal '{principal}' cannot access restricted raw artifact {artifact.artifact_id}"
        )

    async def _artifact_raw_access_allowed(
        self,
        artifact: db_models.TemporalArtifact,
        *,
        access: ArtifactAccessContext,
        reads: _PageReads | None = None,
    ) -> bool:
        access = ArtifactAccessContext.require(access)
        reads = reads or _PageReads(self._repository)
        if self._is_quarantined(artifact):
            return False
        if artifact.artifact_id in access._recorded_publication_inputs:
            return True
        if self._raw_access_allowed(
            artifact,
            access=access,
        ):
            return True
        workflow_id = self._workflow_id_for_principal(access.execution_principal)
        if workflow_id is not None and any(
            link.workflow_id == workflow_id
            and link.link_type == _DELEGATED_RAW_LINK_TYPE
            for link in await reads.links(artifact.artifact_id)
        ):
            return True
        if (
            access.is_operator
            and artifact.status is db_models.TemporalArtifactStatus.COMPLETE
        ):
            links = await reads.links(artifact.artifact_id)
            producer_runs = {
                (link.namespace, link.workflow_id, link.run_id)
                for link in links
                if link.link_type == _DELEGATED_RAW_LINK_TYPE
                and link.namespace
                and link.workflow_id
                and link.run_id
            }
            if any(
                link.link_type == _OPERATOR_OUTPUT_LINK_TYPE
                and (link.namespace, link.workflow_id, link.run_id) in producer_runs
                for link in links
            ):
                return True
        candidates = access.candidates
        for candidate in candidates:
            if self._is_service_principal(candidate):
                continue
            if await reads.owns_linked_execution(artifact.artifact_id, candidate):
                return True
        return False

    async def _assert_saved_work_read_access(
        self, artifact: db_models.TemporalArtifact, *, access: ArtifactAccessContext
    ) -> None:
        await self._assert_artifact_read_access(artifact, access=access)

    @staticmethod
    def saved_work_availability_of(
        artifact: db_models.TemporalArtifact,
        *,
        bytes_missing: bool = False,
        digest_mismatch: bool = False,
        never_verified_complete: bool = False,
        now: datetime | None = None,
    ) -> str:
        """Evidence-based availability; never inferred from COMPLETE alone."""
        metadata = dict(artifact.metadata_json or {})
        quarantined = (
            artifact.redaction_level
            is db_models.TemporalArtifactRedactionLevel.RESTRICTED
            and str(metadata.get("quarantine", "")).strip().lower()
            not in {"", "false", "no", "0"}
        ) or str(metadata.get("availability", "")).strip().lower() == "quarantined"
        reference_now = now or datetime.now(UTC)
        expires_at = artifact.expires_at
        if expires_at is not None and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        expired = expires_at is not None and expires_at <= reference_now
        deletion_started = (
            artifact.status is db_models.TemporalArtifactStatus.DELETED
            or artifact.deleted_at is not None
            or artifact.hard_deleted_at is not None
        )
        status_value = getattr(artifact.status, "value", artifact.status)
        return _saved_work_retention.describe_artifact_availability(
            status=str(status_value) if status_value is not None else None,
            expires_at_expired=expired,
            bytes_missing=bytes_missing,
            digest_mismatch=digest_mismatch,
            quarantined=quarantined,
            deletion_started=deletion_started,
            never_verified_complete=never_verified_complete,
        )

    async def validate_saved_work_manifest_dependencies(
        self,
        dependencies: Any,
        *,
        access: ArtifactAccessContext,
    ) -> dict[str, Any]:
        """Validate a manifest's bounded dependency graph (#4017 impl-01)."""
        access = ArtifactAccessContext.require(access)
        entries = _saved_work_retention.validate_saved_work_dependency_entries(
            dependencies
        )

        async def _resolve(artifact_id: str) -> dict[str, Any] | None:
            try:
                artifact = await self._repository.get_artifact(artifact_id)
            except TemporalArtifactNotFoundError:
                return None
            status_value = getattr(artifact.status, "value", artifact.status)
            metadata = dict(artifact.metadata_json or {})
            raw = metadata.get("dependencies") or metadata.get("childIds") or []
            return {
                "artifactId": artifact.artifact_id,
                "status": str(status_value),
                "sha256": artifact.sha256,
                "sizeBytes": artifact.size_bytes,
                "dependencies": [str(item) for item in list(raw)],
            }

        cache: dict[str, dict[str, Any] | None] = {}

        async def _cached(artifact_id: str) -> dict[str, Any] | None:
            if artifact_id not in cache:
                cache[artifact_id] = await _resolve(artifact_id)
            result = cache[artifact_id]
            return dict(result) if result is not None else None

        def _sync_resolve(artifact_id: str) -> Mapping[str, Any] | None:
            # The graph validator walks synchronously over already-fetched
            # evidence; the service pre-resolves the bounded entry set first.
            return cache.get(artifact_id)

        for entry in entries:
            evidence = await _cached(entry["artifactId"])
            if evidence is None:
                continue
            try:
                artifact = await self._repository.get_artifact(entry["artifactId"])
            except TemporalArtifactNotFoundError:
                continue
            await self._assert_saved_work_read_access(
                artifact,
                access=access,
            )
            status_value = getattr(artifact.status, "value", artifact.status)
            if str(status_value).lower() != "complete":
                if entry["kind"] == "required":
                    raise TemporalArtifactStateError(
                        "SAVED_WORK_DEP_UNAVAILABLE: required dependency "
                        f"{entry['artifactId']!r} is not restorable "
                        f"(status {status_value})"
                    )
                continue

        def _authorize(artifact_id: str) -> bool:
            # Authorization was already enforced per entry above; the graph
            # validator re-checks through this callback for closure nodes.
            return True

        # Pre-resolve one bounded closure level so cycle detection cannot fan
        # out into an unbounded walk.
        for entry in entries:
            evidence = cache.get(entry["artifactId"])
            if not evidence:
                continue
            for child in list(evidence.get("dependencies") or [])[
                : _saved_work_retention.SAVED_WORK_MAX_DEPENDENCIES
            ]:
                await _cached(str(child))

        return _saved_work_retention.validate_saved_work_dependency_graph(
            entries,
            resolve_artifact=_sync_resolve,
            authorize_artifact=_authorize,
        )

    @staticmethod
    def download_policy_statement() -> str:
        """Honest revocation limitation for every signed-download surface."""
        return _saved_work_retention.SAVED_WORK_DOWNLOAD_REVOCATION_LIMITATIONS

    def _bounded_download_ttl(
        self,
        *,
        artifact: db_models.TemporalArtifact,
        use_ttl_seconds: int | None = None,
    ) -> tuple[int, str]:
        metadata = dict(artifact.metadata_json or {})
        artifact_ttl: int | None = None
        raw_ttl = metadata.get("downloadTtlSeconds")
        if raw_ttl is not None:
            try:
                artifact_ttl = max(1, int(raw_ttl))
            except (TypeError, ValueError):
                artifact_ttl = None
        return _saved_work_retention.resolve_download_ttl_seconds(
            configured_ttl_seconds=self._presign_ttl_seconds,
            artifact_ttl_seconds=artifact_ttl,
            use_ttl_seconds=use_ttl_seconds,
            restricted_content=artifact.redaction_level
            is db_models.TemporalArtifactRedactionLevel.RESTRICTED,
        )

    async def check_saved_work_quota(
        self,
        *,
        scope: str,
        logical_bytes: int = 0,
        physical_bytes: int = 0,
        claims: int = 0,
        quotas: Mapping[str, int] | None = None,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Enforce per-scope quotas from live DB evidence (#4017 impl-08)."""
        effective = dict(_saved_work_retention.SAVED_WORK_DEFAULT_QUOTAS)
        if quotas:
            effective.update({str(k): int(v) for k, v in dict(quotas).items()})
        usage = await self._repository.quota_usage_for_scope(scope)
        reference_now = now or datetime.now(UTC)
        live_claims = await self._repository.count_live_claims_for_owner(
            scope, now=reference_now
        )
        logical_after = usage["logicalBytes"] + max(0, logical_bytes)
        physical_after = usage["physicalBytes"] + max(0, physical_bytes)
        claims_after = live_claims + max(0, claims)
        if logical_after > effective["max_logical_bytes_per_scope"]:
            raise TemporalArtifactValidationError(
                "SAVED_WORK_QUOTA_LOGICAL: scope "
                f"{scope!r} exceeds retained-content quota "
                f"({logical_after} > {effective['max_logical_bytes_per_scope']})"
            )
        if physical_after > effective["max_physical_bytes_per_scope"]:
            raise TemporalArtifactValidationError(
                "SAVED_WORK_QUOTA_PHYSICAL: scope "
                f"{scope!r} exceeds restore-resource quota "
                f"({physical_after} > {effective['max_physical_bytes_per_scope']})"
            )
        if claims_after > effective["max_live_use_claims_per_scope"]:
            raise TemporalArtifactValidationError(
                "SAVED_WORK_QUOTA_CLAIMS: scope "
                f"{scope!r} exceeds live-use quota "
                f"({claims_after} > {effective['max_live_use_claims_per_scope']})"
            )
        return {
            "scope": scope,
            "logicalBytesUsed": usage["logicalBytes"],
            "physicalBytesUsed": usage["physicalBytes"],
            "liveClaimsUsed": live_claims,
        }

    async def acquire_saved_work_use(
        self,
        *,
        artifact_id: str,
        principal: str,
        access: ArtifactAccessContext,
        request_id: str,
        operation_kind: str,
        ttl_seconds: int = 3600,
        quotas: Mapping[str, int] | None = None,
    ) -> db_models.TemporalArtifactUseClaim:
        """Admit one restore/publication/download use (#4017 impl-03/04).

        Admission and eligibility-to-delete share the row-lock protocol: the
        artifact row is locked, state is rechecked (expired/deleting/
        unavailable yields an explicit error), and only then is the claim
        recorded. A use request therefore either holds protection before GC
        selects the dependency or receives an explicit terminal state.
        """
        self._require_standalone_use()
        access = ArtifactAccessContext.require(access)
        artifact = await self._repository.get_artifact_for_update(artifact_id)
        await self._assert_saved_work_read_access(
            artifact,
            access=access,
        )
        reference_now = datetime.now(UTC)
        availability = self.saved_work_availability_of(artifact, now=reference_now)
        if (
            availability == "expired"
            and await self._repository.has_saved_definition_reference(artifact_id)
        ):
            availability = "available"
        if availability == "expired" and any(
            claim.owner_principal == principal.strip()
            and claim.request_id == request_id.strip()
            for claim in await self._repository.list_live_use_claims(
                artifact_id, now=reference_now
            )
        ):
            # The operation's own live claim kept this content past its
            # expiry; re-admitting that operation refreshes its protection.
            availability = "available"
        if availability != "available":
            raise TemporalArtifactStateError(
                f"SAVED_WORK_USE_{availability.upper()}: artifact {artifact_id} "
                f"is {availability}, not admitted for {operation_kind}"
            )
        await self.check_saved_work_quota(
            scope=principal,
            claims=1,
            quotas=quotas,
            now=reference_now,
        )
        claim = await self._repository.acquire_use_claim(
            artifact_id=artifact_id,
            owner_principal=principal,
            request_id=request_id,
            operation_kind=operation_kind,
            expires_at=reference_now
            + timedelta(seconds=max(60, int(ttl_seconds))),
        )
        await self._finish_mutation()
        return claim

    async def release_saved_work_use(
        self,
        *,
        artifact_id: str,
        principal: str,
        request_id: str,
    ) -> bool:
        """Release exactly one operation's protection (#4017 impl-03)."""
        released = await self._repository.release_use_claim(
            artifact_id=artifact_id,
            owner_principal=principal,
            request_id=request_id,
        )
        await self._finish_mutation()
        return released

    async def release_saved_work_operation_uses(
        self,
        *,
        principal: str,
        request_id: str,
    ) -> int:
        """Release every claim one operation holds across its dependency closure."""
        released = await self._repository.release_use_claims_for_request(
            owner_principal=principal,
            request_id=request_id,
        )
        await self._finish_mutation()
        return released

    @staticmethod
    def _consumer_claim_owner(
        *, principal: str, admitted_principal: str | None
    ) -> str:
        return (admitted_principal or principal or "").strip()

    async def _begin_consumer_use(
        self,
        *,
        artifact_id: str,
        principal: str,
        admitted_principal: str | None,
        operation_kind: str,
        ttl_seconds: int,
    ) -> tuple[AsyncSessionTransaction, str] | None:
        """Begin the existing observation without committing its owner.

        Records a TTL-bounded use claim at each real serving boundary
        (inline reads, streaming, signed downloads, preview derivation)
        so lifecycle sweeps observe actual consumers instead of expiring
        artifacts mid-use. Recoverable database write failures roll back
        only the observation savepoint and are logged; the read proceeds
        under the sweep's row-lock recheck. Transaction-control failures
        propagate rather than hiding an unusable caller session.
        The serving boundary chooses durable TTL protection or a savepoint
        that remains held until a caller-owned read finishes.
        """
        owner = self._consumer_claim_owner(
            principal=principal, admitted_principal=admitted_principal
        )
        if not owner:
            return None
        request_id = f"{operation_kind}-{uuid4().hex}"
        outer, savepoint = await self._repository.begin_use_claim_savepoint()
        try:
            await self._repository.acquire_use_claim(
                artifact_id=artifact_id,
                owner_principal=owner,
                request_id=request_id,
                operation_kind=operation_kind,
                expires_at=datetime.now(UTC)
                + timedelta(seconds=max(60, int(ttl_seconds))),
            )
        except BaseException as exc:
            try:
                await savepoint.rollback()
            except BaseException as cleanup:
                exc.add_note(
                    f"Artifact observation rollback also failed: {type(cleanup).__name__}"
                )
                raise exc
            database_error = exc.__cause__ if (
                isinstance(exc, TemporalArtifactUnavailableError) and exc.dependency == "authority"
            ) else exc
            if (
                not isinstance(database_error, DBAPIError)
                or database_error.connection_invalidated
                or not outer.is_active
            ):
                raise
            logger.warning(
                "Temporal artifact use observation skipped artifact_id=%s "
                "kind=%s",
                artifact_id,
                operation_kind,
                exc_info=True,
            )
            return None
        return savepoint, request_id

    async def _observe_consumer_use(
        self,
        *,
        artifact_id: str,
        principal: str,
        admitted_principal: str | None,
        operation_kind: str,
        ttl_seconds: int,
    ) -> str | None:
        """Commit TTL protection for independently owned or bearer reads."""
        self._require_standalone_use()
        observation = await self._begin_consumer_use(
            artifact_id=artifact_id,
            principal=principal,
            admitted_principal=admitted_principal,
            operation_kind=operation_kind,
            ttl_seconds=ttl_seconds,
        )
        if observation is None:
            return None
        savepoint, request_id = observation
        await savepoint.commit()
        await self._finish_mutation()
        return request_id

    async def _release_observed_use(
        self,
        *,
        artifact_id: str,
        principal: str,
        admitted_principal: str | None,
        request_id: str | None,
    ) -> None:
        """Best-effort release of a bounded-operation observation claim."""
        if not request_id:
            return
        owner = self._consumer_claim_owner(
            principal=principal, admitted_principal=admitted_principal
        )
        if not owner:
            return
        outer, savepoint = await self._repository.begin_use_claim_savepoint()
        try:
            await self._repository.release_use_claim(
                artifact_id=artifact_id,
                owner_principal=owner,
                request_id=request_id,
            )
        except BaseException as exc:
            try:
                await savepoint.rollback()
            except BaseException as cleanup:
                exc.add_note(
                    f"Artifact observation rollback also failed: {type(cleanup).__name__}"
                )
                raise exc
            database_error = exc.__cause__ if (
                isinstance(exc, TemporalArtifactUnavailableError) and exc.dependency == "authority"
            ) else exc
            if (
                not isinstance(database_error, DBAPIError)
                or database_error.connection_invalidated
                or not outer.is_active
            ):
                raise
            logger.warning(
                "Temporal artifact use observation release skipped artifact_id=%s",
                artifact_id,
                exc_info=True,
            )
            return
        await savepoint.commit()
        await self._finish_mutation()

    @asynccontextmanager
    async def _bounded_consumer_use(
        self,
        *,
        artifact_id: str,
        principal: str,
        admitted_principal: str | None,
        ttl_seconds: int,
    ) -> AsyncIterator[None]:
        """Release observation without replacing an existing serving failure."""
        if self._transaction_ownership is ArtifactTransactionOwnership.CALLER:
            # Only the optional claim and storage read run inside this savepoint.
            # Caller changes are flushed before it begins. Rolling it back releases
            # the claim's FK lock before the next input is locked, without rolling
            # back caller mutations or relying on a nested Session's commit mode.
            observation = await self._begin_consumer_use(
                artifact_id=artifact_id,
                principal=principal,
                admitted_principal=admitted_principal,
                operation_kind="restore",
                ttl_seconds=ttl_seconds,
            )

            async def release() -> None:
                if observation is not None:
                    await observation[0].rollback()

        else:
            request_id = await self._observe_consumer_use(
                artifact_id=artifact_id,
                principal=principal,
                admitted_principal=admitted_principal,
                operation_kind="restore",
                ttl_seconds=ttl_seconds,
            )

            async def release() -> None:
                await self._release_observed_use(
                    artifact_id=artifact_id,
                    principal=principal,
                    admitted_principal=admitted_principal,
                    request_id=request_id,
                )

        try:
            yield
        except BaseException as primary:
            try:
                await release()
            except BaseException as cleanup:
                primary.add_note(
                    "Artifact consumer-use release also failed: "
                    f"{type(cleanup).__name__}; see the release diagnostic"
                )
                logger.warning(
                    "Temporal artifact release failed while preserving serving "
                    "failure artifact_id=%s cleanup_type=%s",
                    artifact_id,
                    type(cleanup).__name__,
                )
            raise
        else:
            # With no primary failure, cancellation and transaction/control
            # errors must still fail the operation rather than return bytes.
            await release()

    @staticmethod
    def _normalize_parts(parts: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        if not parts:
            return []
        normalized: list[dict[str, Any]] = []
        for item in parts:
            normalized.append(
                {
                    "part_number": int(item.get("part_number")),
                    "etag": str(item.get("etag") or "").strip(),
                }
            )
        return normalized

    @staticmethod
    def _compute_digest_and_size(payload: bytes) -> tuple[str, int]:
        # Artifact digests are content-address/integrity identifiers, not password hashes.
        digest = hashlib.file_digest(BytesIO(payload), "sha256")
        return digest.hexdigest(), len(payload)

    def _validate_integrity_declarations(
        self,
        artifact: db_models.TemporalArtifact,
        *,
        digest: str,
        size_bytes: int,
    ) -> None:
        expected_sha = _validate_sha256(artifact.sha256)
        if expected_sha is not None and digest != expected_sha:
            raise TemporalArtifactValidationError(
                "sha256 mismatch during upload completion"
            )
        if artifact.size_bytes is not None and artifact.size_bytes != size_bytes:
            raise TemporalArtifactValidationError(
                "size_bytes mismatch during upload completion"
            )

    def _preview_transaction_service(self) -> TemporalArtifactService:
        """Borrow this transaction so preview publication keeps its source fence."""
        return TemporalArtifactService(
            self._repository,
            transaction_ownership=ArtifactTransactionOwnership.CALLER,
            store=self._store,
            default_namespace=self._default_namespace,
            presign_ttl_seconds=self._presign_ttl_seconds,
            direct_upload_max_bytes=self._direct_upload_max_bytes,
            lifecycle_hard_delete_after_seconds=int(
                self._lifecycle.hard_delete_after.total_seconds()
            ),
            lifecycle_purge_after_seconds=int(
                self._lifecycle.purge_after.total_seconds()
            ),
        )

    async def _current_preview(
        self,
        artifact: db_models.TemporalArtifact,
        reads: _PageReads | None = None,
    ) -> db_models.TemporalArtifact | None:
        preview_id = (artifact.metadata_json or {}).get("preview_artifact_id")
        if not preview_id:
            return None
        if reads is not None:
            await reads.load_previews()
        try:
            preview = await self._repository.get_artifact(str(preview_id))
            source = await self._preview_source(preview)
            if source.artifact_id != artifact.artifact_id:
                raise TemporalArtifactStateError(
                    "Artifact preview relationship is invalid"
                )
            await self._validate_retained_availability(artifact, reads)
            await self._validate_retained_availability(preview, reads)
            return preview
        except (TemporalArtifactNotFoundError, TemporalArtifactStateError):
            return None

    async def _read_preview_input(
        self, artifact: db_models.TemporalArtifact
    ) -> bytes | None:
        """Bound upgrade reads and verify native identity before transforming."""
        if artifact.size_bytes is None or not artifact.sha256:
            raise TemporalArtifactStateError("Preview source integrity is unavailable")
        if artifact.size_bytes > _PREVIEW_INPUT_MAX_BYTES:
            # Only a generic withheld diagnostic is derived for large sources.
            return None

        def read_bounded() -> bytes:
            payload = bytearray()
            with _closing_artifact_stream(
                self._store.read_chunks(artifact.storage_key)
            ) as chunks:
                for chunk in chunks:
                    if len(payload) + len(chunk) > _PREVIEW_INPUT_MAX_BYTES:
                        raise TemporalArtifactStateError("Preview source size mismatch")
                    payload.extend(chunk)
            return bytes(payload)

        try:
            payload = await _settled_storage_call(read_bounded)
        except TemporalArtifactStateError:
            raise
        except Exception as exc:  # noqa: BLE001 - preserve storage failure categories
            _raise_storage_error(
                exc,
                artifact_id=artifact.artifact_id,
                operation="compute_preview",
                read=True,
            )
        if (
            len(payload) != artifact.size_bytes
            or hashlib.sha256(payload).hexdigest() != artifact.sha256
        ):
            raise TemporalArtifactStateError("Preview source integrity mismatch")
        return payload

    async def _regenerate_preview_for_reader(
        self, *, artifact: db_models.TemporalArtifact, access: ArtifactAccessContext
    ) -> db_models.TemporalArtifact:
        """Repair safe diagnostics, never grant the reader access to raw bytes."""
        # Reuse lifecycle's storage fence and fresh row lock. Concurrent HTTP
        # requests converge on one current preview, including after a restart.
        await self._repository.lock_storage_references(
            storage_backend=artifact.storage_backend, storage_key=artifact.storage_key
        )
        artifact = await self._repository.get_artifact_for_update(artifact.artifact_id)
        await self._assert_artifact_read_access(artifact, access=access)
        await self._validate_retained_availability(artifact)
        if (
            artifact.redaction_level
            is not db_models.TemporalArtifactRedactionLevel.RESTRICTED
            or (artifact.metadata_json or {}).get("preview_of")
        ):
            raise TemporalArtifactStateError(
                "Preview source is not restricted evidence"
            )
        preview = await self._current_preview(artifact)
        if preview is None:
            writer = self._preview_transaction_service()
            async with writer._bounded_consumer_use(
                artifact_id=artifact.artifact_id,
                principal=access.principal,
                admitted_principal=access.execution_principal,
                ttl_seconds=300,
            ):
                payload = await self._read_preview_input(artifact)
            await writer._create_preview_if_required(
                artifact=artifact,
                principal=access.principal,
                payload=payload,
                policy="read-repair",
            )
            preview = await self._current_preview(artifact)
            if preview is None:
                raise TemporalArtifactStateError("Safe artifact preview is unavailable")
        await self._finish_mutation()
        return preview

    async def _create_preview_if_required(
        self,
        *,
        artifact: db_models.TemporalArtifact,
        principal: str,
        payload: bytes | None,
        policy: str,
    ) -> None:
        if (
            artifact.redaction_level
            is not db_models.TemporalArtifactRedactionLevel.RESTRICTED
        ):
            return
        await self._repository.lock_storage_references(
            storage_backend=artifact.storage_backend, storage_key=artifact.storage_key
        )
        artifact = await self._repository.get_artifact_for_update(artifact.artifact_id)
        if await self._current_preview(artifact) is not None:
            await self._finish_mutation()
            return
        # Leave old bytes immutable. Publish only the complete new preview and
        # its pointer in one transaction, without releasing the source fence.
        metadata = dict(artifact.metadata_json or {})
        # A preview failure never removes completed native evidence or falls
        # back to its raw bytes. Parse structured content before transforming
        # quoted keys/values, and withhold opaque or malformed representations.
        try:
            if payload is None or len(payload) > _PREVIEW_INPUT_MAX_BYTES:
                raise ValueError("Preview input exceeds the transformation bound")
            source = payload.decode("utf-8")
            media_type = (artifact.content_type or "").split(";", 1)[0].strip().lower()
            if media_type == "application/json" or media_type.endswith("+json"):
                text = json.dumps(
                    redact_evidence_payload(json.loads(source)), ensure_ascii=False
                )
            elif media_type.startswith("text/"):
                text = redact_evidence_text(source)
            else:
                raise ValueError("Preview content type is unsupported")
            preview_payload = (
                text.encode("utf-8")[:_PREVIEW_MAX_BYTES]
                .decode("utf-8", errors="ignore")
                .encode("utf-8")
            )
        except (ValueError, TypeError, RecursionError):
            preview_payload = (
                b"Preview withheld: this evidence could not be safely transformed."
            )

        writer = self._preview_transaction_service()
        preview_artifact, _upload = await writer.create(
            principal=principal,
            content_type="text/plain",
            retention_class=db_models.TemporalArtifactRetentionClass.EPHEMERAL,
            metadata_json={
                "policy": policy,
                "transformation": EVIDENCE_TRANSFORMATION_VERSION,
                "limitations": list(EVIDENCE_TRANSFORMATION_LIMITATIONS),
            },
            redaction_level=db_models.TemporalArtifactRedactionLevel.PREVIEW_ONLY,
            encryption=db_models.TemporalArtifactEncryption.NONE,
        )
        # Relationship keys are server-owned and cannot be authored at create.
        preview_artifact.metadata_json = {
            **preview_artifact.metadata_json,
            "preview_of": artifact.artifact_id,
        }
        await writer.write_complete(
            artifact_id=preview_artifact.artifact_id,
            principal=principal,
            payload=preview_payload,
            content_type="text/plain",
        )

        metadata["preview_artifact_id"] = preview_artifact.artifact_id
        artifact.metadata_json = metadata
        await self._finish_mutation()

    async def create_for_activity(self, *, principal: str, **kwargs: Any):
        """Create under actual Activity scope and retain its producer raw right."""
        normalized_kwargs = dict(kwargs)
        from temporalio import activity

        if activity.in_activity():
            info = activity.info()
            link = self._coerce_execution_ref(normalized_kwargs.get("link"))
            if link is not None and (
                link.workflow_id != info.workflow_id
                or link.link_type in _RESERVED_READ_LINK_TYPES
            ):
                raise TemporalArtifactAuthorizationError(
                    "artifact creation target is outside the active execution"
                )
            if link is None:
                normalized_kwargs["link"] = ExecutionRef(
                    namespace=info.workflow_namespace,
                    workflow_id=info.workflow_id,
                    run_id=info.workflow_run_id,
                    link_type="output.artifact",
                )
        artifact, upload = await self.create(
            principal=principal,
            **normalized_kwargs,
        )
        if (
            activity.in_activity()
            and artifact.redaction_level
            is db_models.TemporalArtifactRedactionLevel.RESTRICTED
        ):
            # This owner just created the resource. Preserve its producer's raw
            # right without interpreting any historical creator label as a grant.
            await self._repository.add_link(
                artifact_id=artifact.artifact_id,
                execution=ExecutionRef(
                    namespace=info.workflow_namespace,
                    workflow_id=info.workflow_id,
                    run_id=info.workflow_run_id,
                    link_type=_DELEGATED_RAW_LINK_TYPE,
                ),
            )
            await self._finish_mutation()
        return artifact, upload

    async def grant_operator_output_read(self, *, artifact_id: str) -> None:
        """Mark a new assessment deliverable before its bytes become complete.

        Only the actual producing Activity can publish this intent. Paired links
        preserve its creator/quota provenance and allow either grant to be revoked.
        Pending-first ordering prevents retries from finding a completed output
        whose operator grant failed to persist. Historical rows are not upgraded.
        """
        from temporalio import activity

        if not activity.in_activity():
            raise TemporalArtifactAuthorizationError(
                "output publication requires its producing Activity"
            )
        info = activity.info()
        identity = (info.workflow_namespace, info.workflow_id, info.workflow_run_id)
        if not all(identity):
            raise TemporalArtifactAuthorizationError(
                "output publication requires its producing Activity"
            )
        artifact = await self._repository.get_artifact_for_update(artifact_id)
        self._assert_not_quarantined(artifact)
        if (
            artifact.status is not db_models.TemporalArtifactStatus.PENDING_UPLOAD
            or artifact.redaction_level
            is not db_models.TemporalArtifactRedactionLevel.RESTRICTED
        ):
            raise TemporalArtifactStateError(
                "operator output grant requires a new restricted upload"
            )
        links = await self._repository.list_links(artifact_id)
        if not any(
            link.link_type == _DELEGATED_RAW_LINK_TYPE
            and (link.namespace, link.workflow_id, link.run_id) == identity
            for link in links
        ):
            raise TemporalArtifactAuthorizationError(
                "output publication requires its producer raw grant"
            )
        if not any(
            link.link_type == _OPERATOR_OUTPUT_LINK_TYPE
            and (link.namespace, link.workflow_id, link.run_id) == identity
            for link in links
        ):
            await self._repository.add_link(
                artifact_id=artifact_id,
                execution=ExecutionRef(
                    namespace=identity[0],
                    workflow_id=identity[1],
                    run_id=identity[2],
                    link_type=_OPERATOR_OUTPUT_LINK_TYPE,
                ),
            )
        await self._finish_mutation()

    async def grant_remediation_context_output_read(
        self, *, artifact_id: str, access: ArtifactAccessContext
    ) -> None:
        """Publish a new context produced by the existing create admission.

        Contexts precede the workflow's first Activity. Their canonical
        remediation relationship, creator and pending producer link supply
        provenance; a historical reference or reader request cannot grant it.
        """
        access = ArtifactAccessContext.require(access)
        artifact = await self._repository.get_artifact_for_update(artifact_id)
        self._assert_not_quarantined(artifact)
        if self._owner_principal(artifact) != access.principal:
            raise TemporalArtifactAuthorizationError(
                "context publication requires its creator"
            )
        await self._assert_artifact_raw_access(artifact, access=access)
        if (
            artifact.status is not db_models.TemporalArtifactStatus.PENDING_UPLOAD
            or artifact.redaction_level
            is not db_models.TemporalArtifactRedactionLevel.RESTRICTED
        ):
            raise TemporalArtifactStateError(
                "context publication requires a new restricted upload"
            )
        metadata = artifact.metadata_json or {}
        links = await self._repository.list_links(artifact_id)
        producers = [link for link in links if link.link_type == "remediation.context"]
        if metadata.get("artifact_type") != "remediation.context" or len(producers) != 1:
            raise TemporalArtifactAuthorizationError(
                "context publication requires its producer link"
            )
        producer = producers[0]
        session = self._repository._session
        record = await session.get(
            db_models.TemporalExecutionCanonicalRecord, producer.workflow_id
        )
        relationship = await session.get(
            db_models.TemporalExecutionRemediationLink, producer.workflow_id
        )
        if (
            record is None
            or relationship is None
            or not producer.run_id
            or producer.namespace != record.namespace
            or producer.run_id != record.run_id
            or relationship.remediation_run_id != record.run_id
            or metadata.get("targetWorkflowId") != relationship.target_workflow_id
            or metadata.get("targetRunId") != relationship.target_run_id
        ):
            raise TemporalArtifactAuthorizationError(
                "context publication requires its canonical relationship"
            )
        identity = (producer.namespace, producer.workflow_id, producer.run_id)
        for link_type in (_DELEGATED_RAW_LINK_TYPE, _OPERATOR_OUTPUT_LINK_TYPE):
            if not any(
                link.link_type == link_type
                and (link.namespace, link.workflow_id, link.run_id) == identity
                for link in links
            ):
                await self._repository.add_link(
                    artifact_id=artifact_id,
                    execution=ExecutionRef(
                        namespace=producer.namespace,
                        workflow_id=producer.workflow_id,
                        run_id=producer.run_id,
                        link_type=link_type,
                    ),
                )
        await self._finish_mutation()

    async def _recover_activity_creation(self, artifact_id: str) -> None:
        """Drain retained creates that predate producer links, from run history.

        Remove this decoder once those runs leave retention. A creator label or
        a reference in an Activity payload is never evidence of creation.
        """
        from temporalio import activity
        from temporalio.service import RPCError

        def denied() -> NoReturn:
            raise TemporalArtifactAuthorizationError(
                "artifact write requires its recorded creation"
            )

        info = activity.info()
        client = activity.client()
        namespace = info.workflow_namespace
        if client.namespace != namespace:
            denied()
        creates: dict[int, bool] = {}
        completed: dict[str, bool] = {}
        proven = False
        try:
            async with asyncio.timeout(10):
                handle = client.get_workflow_handle(
                    info.workflow_id, run_id=info.workflow_run_id
                )
                async for event in handle.fetch_history_events(page_size=100):
                    if event.HasField("activity_task_scheduled_event_attributes"):
                        scheduled = event.activity_task_scheduled_event_attributes
                        if scheduled.activity_type.name == "artifact.create":
                            values = await client.data_converter.decode(
                                scheduled.input.payloads
                            )
                            if len(values) == 1 and isinstance(values[0], Mapping):
                                creates[event.event_id] = (
                                    values[0].get("redaction_level", "none")
                                    == "restricted"
                                )
                        elif scheduled.activity_id == info.activity_id:
                            values = await client.data_converter.decode(
                                scheduled.input.payloads
                            )
                            if (
                                scheduled.activity_type.name
                                == "artifact.write_complete"
                                and len(values) == 1
                                and isinstance(values[0], Mapping)
                                and values[0].get("artifact_id") == artifact_id
                                and artifact_id in completed
                            ):
                                proven = True
                            break
                    elif event.HasField("activity_task_completed_event_attributes"):
                        result = event.activity_task_completed_event_attributes
                        if result.scheduled_event_id not in creates:
                            continue
                        values = await client.data_converter.decode(
                            result.result.payloads
                        )
                        if (
                            len(values) == 1
                            and isinstance(values[0], (list, tuple))
                            and len(values[0]) == 2
                            and isinstance(values[0][0], Mapping)
                            and isinstance(values[0][0].get("artifact_id"), str)
                        ):
                            completed[values[0][0]["artifact_id"]] = creates[
                                result.scheduled_event_id
                            ]
        except (RPCError, TimeoutError, ConnectionError) as exc:
            raise TemporalArtifactUnavailableError(
                artifact_id, dependency="authority", operation="write_complete"
            ) from exc
        if not proven:
            denied()
        artifact = await self._repository.get_artifact_for_update(artifact_id)
        self._assert_not_quarantined(artifact)
        if artifact.status not in {
            db_models.TemporalArtifactStatus.PENDING_UPLOAD,
            db_models.TemporalArtifactStatus.COMPLETE,
        }:
            raise TemporalArtifactStateError("artifact cannot be completed")
        for link_type in (
            "output.artifact",
            *(
                (_DELEGATED_RAW_LINK_TYPE,)
                if completed[artifact_id]
                and artifact.redaction_level
                is db_models.TemporalArtifactRedactionLevel.RESTRICTED
                else ()
            ),
        ):
            await self._repository.add_link(
                artifact_id=artifact_id,
                execution=ExecutionRef(
                    namespace=namespace,
                    workflow_id=info.workflow_id,
                    run_id=info.workflow_run_id,
                    link_type=link_type,
                ),
            )
        await self._finish_mutation()

    async def write_for_activity(self, **kwargs: Any) -> db_models.TemporalArtifact:
        """Bind completion to the current producer, including retained creates."""
        from temporalio import activity

        if activity.in_activity():
            artifact_id = kwargs["artifact_id"]
            try:
                artifact, *_ = await self.get_metadata(
                    artifact_id=artifact_id, access=ArtifactAccessContext.for_activity()
                )
            except TemporalArtifactAuthorizationError:
                await self._recover_activity_creation(artifact_id)
                artifact = await self._repository.get_artifact(artifact_id)
            self._assert_not_quarantined(artifact)
        return await self.write_complete(**kwargs)

    async def create(
        self,
        *,
        principal: str,
        content_type: str | None = None,
        size_bytes: int | None = None,
        sha256: str | None = None,
        retention_class: db_models.TemporalArtifactRetentionClass | None = None,
        link: dict[str, Any] | ExecutionRef | None = None,
        metadata_json: dict[str, Any] | None = None,
        encryption: db_models.TemporalArtifactEncryption = db_models.TemporalArtifactEncryption.NONE,
        redaction_level: db_models.TemporalArtifactRedactionLevel = db_models.TemporalArtifactRedactionLevel.NONE,
        content_addressed_scope: str | None = None,
        retention_days: int | None = None,
        trusted_review_submission: bool = False,
    ) -> tuple[db_models.TemporalArtifact, ArtifactUploadDescriptor]:
        now = datetime.now(UTC)
        try:
            # Activity JSON carries the enum's string value, not its identity.
            redaction_level = db_models.TemporalArtifactRedactionLevel(redaction_level)
        except ValueError as exc:
            raise TemporalArtifactValidationError(
                "invalid artifact redaction level"
            ) from exc
        try:
            assert_model_agnostic_metadata(
                metadata_json,
                field_name="artifact metadata",
            )
        except ValueError as exc:
            raise TemporalArtifactValidationError(str(exc)) from exc
        _assert_not_reserved_input_attachment_metadata(metadata_json)
        if metadata_json and {"preview_of", "preview_artifact_id"} & metadata_json.keys():
            raise TemporalArtifactValidationError(
                "Artifact preview relationship metadata is reserved"
            )
        if metadata_json and _RETENTION_DAYS_METADATA_KEY in metadata_json:
            raise TemporalArtifactValidationError(
                "Artifact retention metadata is reserved"
            )
        if retention_days is not None:
            if type(retention_days) is not int or not 1 <= retention_days <= 3650:
                raise TemporalArtifactValidationError(
                    "retention_days must be a whole number of days from 1 to 3650"
                )
            # Recorded with the artifact because linking and unpinning it later
            # compute a new expiry.
            metadata_json = {
                **(metadata_json or {}),
                _RETENTION_DAYS_METADATA_KEY: retention_days,
            }
        declared_size: int | None = None
        if size_bytes is not None:
            declared_size = int(size_bytes)
            if declared_size < 0:
                raise TemporalArtifactValidationError("size_bytes must be non-negative")

        execution_ref = self._coerce_execution_ref(link)
        if execution_ref and execution_ref.link_type in {"review.set", "review.item"} and not trusted_review_submission:
            raise TemporalArtifactAuthorizationError("review artifacts require scoped submission")
        if (
            execution_ref is not None
            and execution_ref.link_type in _RESERVED_READ_LINK_TYPES
        ):
            raise TemporalArtifactAuthorizationError(
                "read grants require trusted publication or admission"
            )
        if execution_ref is not None:
            from moonmind.workflows.temporal.report_artifacts import (
                validate_report_artifact_contract,
            )

            validate_report_artifact_contract(
                link_type=execution_ref.link_type,
                metadata=metadata_json,
            )
        derived_retention = _derive_retention(
            retention_class,
            execution_ref.link_type if execution_ref else None,
        )
        expires_at = _expires_at_for_retention(
            derived_retention, now, retention_days=retention_days
        )
        artifact_id = generate_artifact_id(now)
        namespace = (
            execution_ref.namespace if execution_ref else self._default_namespace
        )
        declared_sha256 = _validate_sha256(sha256)
        if content_addressed_scope is not None:
            if declared_size is None or declared_sha256 is None:
                raise TemporalArtifactValidationError(
                    "content-addressed artifacts require declared size_bytes and sha256"
                )
            storage_key = self._store.build_content_addressed_storage_key(
                namespace=namespace,
                scope=content_addressed_scope,
                sha256=declared_sha256,
            )
        else:
            storage_key = self._store.build_storage_key(
                namespace=namespace,
                artifact_id=artifact_id,
                now=now,
            )
        upload_expires_at = now + timedelta(seconds=self._presign_ttl_seconds)

        mode = db_models.TemporalArtifactUploadMode.SINGLE_PUT
        upload_id: str | None = None
        upload_url: str | None = None
        required_headers: dict[str, str] = {}

        if (
            declared_size is not None
            and declared_size > self._direct_upload_max_bytes
            and self._transaction_ownership is ArtifactTransactionOwnership.STANDALONE
        ):
            if not self._store.supports_multipart:
                raise TemporalArtifactValidationError(
                    "artifact exceeds max bytes "
                    f"({self._direct_upload_max_bytes}) for direct uploads"
                )
            mode = db_models.TemporalArtifactUploadMode.MULTIPART
            try:
                upload_id = await _run_in_storage_executor(
                    None,
                    lambda: self._store.create_multipart_upload(
                        storage_key=storage_key,
                        content_type=content_type,
                    ),
                )
            except Exception as exc:
                _raise_storage_error(
                    exc, artifact_id=artifact_id, operation="create_upload"
                )
        else:
            upload_url = f"/api/artifacts/{artifact_id}/content"

        artifact = await self._repository.create_artifact(
            artifact_id=artifact_id,
            created_by_principal=principal,
            content_type=(content_type or None),
            size_bytes=declared_size,
            sha256=declared_sha256,
            storage_backend=self._store.backend,
            storage_key=storage_key,
            encryption=encryption,
            retention_class=derived_retention,
            redaction_level=redaction_level,
            metadata_json=metadata_json,
            expires_at=expires_at,
            upload_mode=mode,
            upload_id=upload_id,
            upload_expires_at=upload_expires_at,
        )
        if execution_ref is not None:
            await self._repository.add_link(
                artifact_id=artifact.artifact_id,
                execution=execution_ref,
            )

        upload_descriptor = ArtifactUploadDescriptor(
            mode=mode.value,
            upload_url=upload_url,
            upload_id=upload_id,
            expires_at=upload_expires_at,
            max_size_bytes=self._direct_upload_max_bytes,
            required_headers=required_headers,
        )
        logger.info(
            "Temporal artifact create operation principal=%s artifact_id=%s mode=%s backend=%s",
            principal,
            artifact.artifact_id,
            mode.value,
            self._store.backend.value,
        )
        await self._finish_mutation()
        return artifact, upload_descriptor

    async def put_content_addressed_payload_complete(
        self,
        *,
        principal: str,
        payload: bytes,
        content_type: str,
        scope: str,
        retention_class: db_models.TemporalArtifactRetentionClass | None = None,
        link: dict[str, Any] | ExecutionRef | None = None,
        metadata_json: dict[str, Any] | None = None,
        redaction_level: db_models.TemporalArtifactRedactionLevel = db_models.TemporalArtifactRedactionLevel.NONE,
        operator_output: bool = False,
    ) -> tuple[db_models.TemporalArtifact, bool]:
        """Create a logical artifact backed by one digest-addressed blob.

        Logical rows remain distinct so authorization, linkage, pinning, and
        expiry do not collapse across executions. Equivalent immutable payloads
        share only their storage object. The returned boolean reports whether
        the object already existed.
        """

        digest, size_bytes = self._compute_digest_and_size(payload)
        create = (
            self.create_for_activity
            if redaction_level == db_models.TemporalArtifactRedactionLevel.RESTRICTED
            else self.create
        )
        artifact, _upload = await create(
            principal=principal,
            content_type=content_type,
            size_bytes=size_bytes,
            sha256=digest,
            retention_class=retention_class,
            link=link,
            metadata_json=metadata_json,
            content_addressed_scope=scope,
            redaction_level=redaction_level,
        )
        if operator_output:
            await self.grant_operator_output_read(artifact_id=artifact.artifact_id)
        # The logical row is committed before this lock. Concurrent publishers
        # therefore converge on one visible storage-key group, and only the
        # lock owner that still observes a cold blob performs the upload.
        await self._repository.lock_storage_references(
            storage_backend=artifact.storage_backend,
            storage_key=artifact.storage_key,
        )
        object_matches = await _run_in_storage_executor(
            None,
            lambda: self._store.object_matches(
                artifact.storage_key,
                sha256=digest,
                size_bytes=size_bytes,
            ),
        )
        if not object_matches:
            completed = await self.write_payload_complete(
                artifact_id=artifact.artifact_id,
                principal=principal,
                payload=payload,
                content_type=content_type,
            )
            return completed, False

        await self._complete_from_stored_blob(
            artifact, sha256=digest, size_bytes=size_bytes, content_type=content_type
        )
        await self._create_preview_if_required(
            artifact=artifact,
            principal=principal,
            payload=payload,
            policy="auto-generated",
        )
        logger.info(
            "Temporal artifact reused content-addressed blob principal=%s "
            "artifact_id=%s scope=%s",
            principal,
            artifact.artifact_id,
            scope,
        )
        return artifact, True

    async def adopt_content_addressed_blob(
        self,
        *,
        principal: str,
        sha256: str,
        size_bytes: int,
        content_type: str,
        scope: str,
        retention_class: db_models.TemporalArtifactRetentionClass | None = None,
        metadata_json: dict[str, Any] | None = None,
    ) -> db_models.TemporalArtifact | None:
        """Reference an already stored blob without holding its bytes.

        A caller that knows an earlier capture produced exactly these bytes
        skips rebuilding and uploading them. The new logical row goes through
        the same creation fencing as an upload, and the stored object must
        still prove its digest and size (a server-kept SHA-256 or a full read).
        Returns ``None`` when it cannot, so the caller builds the payload.
        """

        digest = _validate_sha256(sha256)
        if digest is None or size_bytes < 0:
            raise TemporalArtifactValidationError(
                "blob adoption requires sha256 and non-negative size_bytes"
            )
        try:
            artifact, _upload = await self.create(
                principal=principal,
                content_type=content_type,
                size_bytes=size_bytes,
                sha256=digest,
                retention_class=retention_class,
                metadata_json=metadata_json,
                content_addressed_scope=scope,
            )
        except TemporalArtifactStateError:
            # A pending deletion owns the blob; the caller uploads afresh.
            return None
        await self._repository.lock_storage_references(
            storage_backend=artifact.storage_backend,
            storage_key=artifact.storage_key,
        )
        matches = await _run_in_storage_executor(
            None,
            lambda: self._store.object_matches(
                artifact.storage_key, sha256=digest, size_bytes=size_bytes
            ),
        )
        if not matches:
            await self._abort_redundant_upload(artifact)
            artifact.status = db_models.TemporalArtifactStatus.FAILED
            artifact.upload_id = None
            await self._finish_mutation()
            return None
        await self._complete_from_stored_blob(
            artifact, sha256=digest, size_bytes=size_bytes, content_type=content_type
        )
        logger.info(
            "Temporal artifact adopted content-addressed blob principal=%s "
            "artifact_id=%s scope=%s",
            principal,
            artifact.artifact_id,
            scope,
        )
        return artifact

    async def _abort_redundant_upload(self, artifact: db_models.TemporalArtifact) -> None:
        if not artifact.upload_id:
            return
        try:
            await _run_in_storage_executor(
                None,
                lambda: self._store.abort_multipart_upload(
                    storage_key=artifact.storage_key,
                    upload_id=artifact.upload_id or "",
                ),
            )
        except Exception as exc:  # pragma: no cover - cleanup is best effort
            logger.warning(
                "Failed to abort redundant content-addressed upload "
                "artifact_id=%s: %s",
                artifact.artifact_id,
                exc,
            )

    async def _complete_from_stored_blob(
        self,
        artifact: db_models.TemporalArtifact,
        *,
        sha256: str,
        size_bytes: int,
        content_type: str,
    ) -> None:
        await self._abort_redundant_upload(artifact)
        artifact.sha256 = sha256
        artifact.size_bytes = size_bytes
        artifact.content_type = content_type
        artifact.status = db_models.TemporalArtifactStatus.COMPLETE
        artifact.upload_id = None
        artifact.upload_expires_at = None
        await self._finish_mutation()

    async def write_complete(
        self,
        *,
        artifact_id: str,
        principal: str,
        payload: bytes,
        content_type: str | None = None,
        _trusted_in_process: bool = False,
        _trusted_review_image: bool = False,
    ) -> db_models.TemporalArtifact:
        artifact = await self._repository.get_artifact(artifact_id)
        if self._transaction_ownership is ArtifactTransactionOwnership.CALLER:
            await self._repository.lock_storage_references(
                storage_backend=artifact.storage_backend,
                storage_key=artifact.storage_key,
            )
            artifact = await self._repository.get_artifact_for_update(artifact_id)
        await self._assert_mutation_access(artifact, principal=principal)

        if _trusted_review_image:
            # Only the scoped submission transaction can write review media.
            # A caller-supplied MIME or metadata value does not grant this
            # path to an inbound attachment or general artifact upload.
            links = await self._repository.list_links(artifact_id)
            if (
                not _trusted_in_process
                or self._transaction_ownership is not ArtifactTransactionOwnership.CALLER
                or len(links) != 1
                or links[0].link_type != "review.item"
                or principal != f"workflow:{links[0].workflow_id}"
                or self._owner_principal(artifact) != principal
                or _is_task_input_attachment_metadata(artifact.metadata_json or {})
            ):
                raise TemporalArtifactAuthorizationError(
                    "review image writes require the scoped review submission transaction"
                )

        if artifact.status is db_models.TemporalArtifactStatus.DELETED:
            raise TemporalArtifactStateError("artifact is deleted")
        if artifact.status is db_models.TemporalArtifactStatus.COMPLETE:
            # A reused COMPLETE artifact is only proof for the current capture
            # when the newly supplied payload matches the stored result.
            # Same request + same immutable candidate may reuse it; a
            # conflicting candidate must fail (or start an explicitly new
            # attempt) rather than bind different bytes to one claimed
            # manifest (#4015 impl-05).
            digest, actual_size = self._compute_digest_and_size(payload)
            try:
                _assert_saved_work_complete_matches(
                    stored_digest=artifact.sha256,
                    stored_size=artifact.size_bytes,
                    new_digest=digest,
                    new_size=actual_size,
                )
            except ValueError as exc:
                raise TemporalArtifactStateError(str(exc)) from exc
            return artifact

        if artifact.upload_mode is db_models.TemporalArtifactUploadMode.MULTIPART:
            raise TemporalArtifactStateError(
                "artifact expects multipart completion; use /complete with parts"
            )
        max_bytes = (
            _TRUSTED_PUT_MAX_BYTES
            if _trusted_in_process
            and self._transaction_ownership is ArtifactTransactionOwnership.CALLER
            else self._direct_upload_max_bytes
        )
        if len(payload) > max_bytes:
            raise TemporalArtifactValidationError(
                f"artifact exceeds max bytes ({self._direct_upload_max_bytes})"
            )

        digest, actual_size = self._compute_digest_and_size(payload)
        if (
            artifact.upload_mode is db_models.TemporalArtifactUploadMode.SINGLE_PUT
            and actual_size > max_bytes
        ):
            artifact.status = db_models.TemporalArtifactStatus.FAILED
            await self._finish_mutation()
            raise TemporalArtifactValidationError(
                f"artifact exceeds max bytes ({self._direct_upload_max_bytes})"
            )
        try:
            self._validate_integrity_declarations(
                artifact,
                digest=digest,
                size_bytes=actual_size,
            )
        except TemporalArtifactValidationError:
            artifact.status = db_models.TemporalArtifactStatus.FAILED
            await self._finish_mutation()
            raise
        if _trusted_review_image or _requires_image_payload_validation(
            content_type=content_type or artifact.content_type,
            metadata=artifact.metadata_json,
        ):
            try:
                if _trusted_review_image:
                    from moonmind.workflows.review_sets import viewer_type

                    normalized = _normalized_content_type(content_type or artifact.content_type)
                    name = (artifact.metadata_json or {}).get("name")
                    if (
                        not normalized.startswith("image/")
                        or not isinstance(name, str)
                        or viewer_type(name, payload) != normalized
                        or normalized != _normalized_content_type(artifact.content_type)
                    ):
                        raise TemporalArtifactValidationError(
                            "review image type or signature validation failed"
                        )
                else:
                    _validate_attachment_payload(
                        content_type=content_type or artifact.content_type,
                        payload=payload,
                    )
            except TemporalArtifactValidationError:
                artifact.status = db_models.TemporalArtifactStatus.FAILED
                await self._finish_mutation()
                raise

        try:
            if self._transaction_ownership is ArtifactTransactionOwnership.CALLER:
                # Storage-owned intent survives the surrounding admission rollback.
                # It carries no payload or access grant. Only lifecycle reconciles it
                # after observing the committed outcome under the same key fence.
                await _settled_storage_call(
                    lambda: self._store.record_pending_write(
                        artifact_id=artifact.artifact_id, storage_key=artifact.storage_key
                    )
                )
            await _settled_storage_call(
                lambda: self._store.write_bytes(
                    artifact.storage_key,
                    payload,
                    content_type=content_type or artifact.content_type,
                ),
            )
        except Exception as exc:
            _raise_storage_error(exc, artifact_id=artifact.artifact_id, operation="write_complete")
        artifact.sha256 = digest
        artifact.size_bytes = actual_size
        artifact.content_type = content_type or artifact.content_type or None
        artifact.status = db_models.TemporalArtifactStatus.COMPLETE
        artifact.upload_id = None
        artifact.upload_expires_at = None
        await self._finish_mutation()

        await self._create_preview_if_required(
            artifact=artifact,
            principal=principal,
            payload=payload,
            policy="auto-generated",
        )

        logger.info(
            "Temporal artifact write_complete operation principal=%s artifact_id=%s",
            principal,
            artifact.artifact_id,
        )
        return artifact

    async def write_review_image_complete(
        self,
        *,
        artifact_id: str,
        principal: str,
        payload: bytes,
        content_type: str,
    ) -> db_models.TemporalArtifact:
        """Persist one already prepared review image under its distinct scope.

        Inbound attachments and generic artifact writes retain their existing
        configured allowlist. The reserved review.item link and caller-owned
        transaction are reverified in write_complete.
        """
        return await self.write_complete(
            artifact_id=artifact_id,
            principal=principal,
            payload=payload,
            content_type=content_type,
            _trusted_in_process=True,
            _trusted_review_image=True,
        )

    async def write_payload_complete(
        self,
        *,
        artifact_id: str,
        principal: str,
        payload: bytes,
        content_type: str | None = None,
    ) -> db_models.TemporalArtifact:
        """Persist a trusted in-process payload through its declared upload mode.

        HTTP single-put uploads continue to use :meth:`write_complete`, which
        rejects multipart artifacts. Activity-owned payloads already resident in
        process use this method so large evidence does not need to round-trip
        through presigned HTTP URLs.
        """

        artifact = await self._repository.get_artifact(artifact_id)
        await self._assert_mutation_access(artifact, principal=principal)
        if artifact.upload_mode is not db_models.TemporalArtifactUploadMode.MULTIPART:
            return await self.write_complete(
                artifact_id=artifact_id,
                principal=principal,
                payload=payload,
                content_type=content_type,
                _trusted_in_process=True,
            )
        if artifact.status is db_models.TemporalArtifactStatus.COMPLETE:
            digest, actual_size = self._compute_digest_and_size(payload)
            try:
                _assert_saved_work_complete_matches(
                    stored_digest=artifact.sha256,
                    stored_size=artifact.size_bytes,
                    new_digest=digest,
                    new_size=actual_size,
                )
            except ValueError as exc:
                raise TemporalArtifactStateError(str(exc)) from exc
            return artifact
        if artifact.status is db_models.TemporalArtifactStatus.DELETED:
            raise TemporalArtifactStateError("artifact is deleted")
        self._require_standalone_use()
        if not artifact.upload_id:
            raise TemporalArtifactStateError("multipart upload session is missing")
        if not payload:
            raise TemporalArtifactValidationError(
                "multipart payload must not be empty"
            )

        async def pieces() -> AsyncIterator[bytes]:
            for offset in range(0, len(payload), _MULTIPART_WRITE_CHUNK_BYTES):
                yield payload[offset : offset + _MULTIPART_WRITE_CHUNK_BYTES]

        return await self.complete(
            artifact_id=artifact_id,
            principal=principal,
            parts=await self._upload_parts(artifact, pieces()),
        )

    async def _upload_parts(
        self, artifact: db_models.TemporalArtifact, parts: AsyncIterator[bytes]
    ) -> list[dict[str, Any]]:
        """Upload one multipart artifact's parts, or abort the upload."""

        artifact_id = artifact.artifact_id
        storage_key = artifact.storage_key
        upload_id = artifact.upload_id
        uploaded: list[dict[str, Any]] = []
        try:
            async for part in parts:
                part_number = len(uploaded) + 1
                etag = await _run_in_storage_executor(
                    None,
                    lambda part_number=part_number, part=part: (
                        self._store.upload_multipart_part(
                            storage_key=storage_key,
                            upload_id=upload_id,
                            part_number=part_number,
                            payload=part,
                        )
                    ),
                )
                uploaded.append({"part_number": part_number, "etag": etag})
        except Exception as exc:
            try:
                await _run_in_storage_executor(
                    None,
                    lambda: self._store.abort_multipart_upload(
                        storage_key=storage_key,
                        upload_id=upload_id,
                    ),
                )
            except Exception as abort_exc:  # pragma: no cover - cleanup is best effort
                logger.warning(
                    "Failed to abort trusted multipart artifact upload artifact_id=%s: %s",
                    artifact_id,
                    abort_exc,
                )
            artifact = await self._repository.get_artifact(artifact_id)
            artifact.status = db_models.TemporalArtifactStatus.FAILED
            await self._finish_mutation()
            _raise_storage_error(exc, artifact_id=artifact_id, operation="upload_part")
        return uploaded

    async def write_pieces_complete(
        self,
        *,
        principal: str,
        pieces: AsyncIterator[bytes],
        content_type: str | None = None,
        link: dict[str, Any] | ExecutionRef | None = None,
        metadata_json: dict[str, Any] | None = None,
        retention_days: int | None = None,
    ) -> db_models.TemporalArtifact:
        """Publish a trusted in-process payload without holding all of it.

        Its size is known only once it ends. A payload within the direct-upload
        limit is written whole; a larger one is uploaded part by part while its
        pieces arrive.
        """

        self._require_standalone_use()
        digest = hashlib.sha256()
        size = 0
        buffer = bytearray()

        async def receive() -> bool:
            nonlocal size
            piece = await anext(pieces, None)
            if piece is None:
                return False
            digest.update(piece)
            size += len(piece)
            buffer.extend(piece)
            return True

        more = True
        while more and size <= self._direct_upload_max_bytes:
            more = await receive()
        artifact, _upload = await self.create(
            principal=principal,
            content_type=content_type,
            size_bytes=size,
            sha256=None if more else digest.hexdigest(),
            link=link,
            metadata_json=metadata_json,
            retention_days=retention_days,
        )
        artifact_id = artifact.artifact_id
        if artifact.upload_mode is not db_models.TemporalArtifactUploadMode.MULTIPART:
            return await self.write_payload_complete(
                artifact_id=artifact_id,
                principal=principal,
                payload=bytes(buffer),
                content_type=content_type,
            )

        async def parts() -> AsyncIterator[bytes]:
            more = True
            while more:
                while more and len(buffer) < _MULTIPART_WRITE_CHUNK_BYTES:
                    more = await receive()
                while len(buffer) >= _MULTIPART_WRITE_CHUNK_BYTES or (
                    buffer and not more
                ):
                    part = bytes(buffer[:_MULTIPART_WRITE_CHUNK_BYTES])
                    del buffer[:_MULTIPART_WRITE_CHUNK_BYTES]
                    yield part

        uploaded = await self._upload_parts(artifact, parts())
        # Completion reads the stored object back and compares it with these.
        artifact = await self._repository.get_artifact(artifact_id)
        artifact.size_bytes = size
        artifact.sha256 = digest.hexdigest()
        return await self.complete(
            artifact_id=artifact_id, principal=principal, parts=uploaded
        )

    async def complete(
        self,
        *,
        artifact_id: str,
        principal: str,
        parts: list[dict[str, Any]] | None = None,
        expected_sha256: str | None = None,
        expected_size_bytes: int | None = None,
    ) -> db_models.TemporalArtifact:
        artifact = await self._repository.get_artifact(artifact_id)
        await self._assert_mutation_access(artifact, principal=principal)

        if artifact.status is db_models.TemporalArtifactStatus.COMPLETE:
            # Idempotent completion without new bytes reuses the stored
            # result. When the caller names the candidate it expects, verify
            # it so a reused COMPLETE artifact cannot bind different bytes
            # to the caller's manifest (#4015 impl-05).
            if expected_sha256 is not None or expected_size_bytes is not None:
                try:
                    _assert_saved_work_complete_matches(
                        stored_digest=artifact.sha256,
                        stored_size=artifact.size_bytes,
                        new_digest=expected_sha256 or artifact.sha256 or "",
                        new_size=(
                            expected_size_bytes
                            if expected_size_bytes is not None
                            else artifact.size_bytes or 0
                        ),
                    )
                except ValueError as exc:
                    raise TemporalArtifactStateError(str(exc)) from exc
            return artifact
        if artifact.status is db_models.TemporalArtifactStatus.DELETED:
            raise TemporalArtifactStateError("artifact is deleted")

        validates_image = _requires_image_payload_validation(
            content_type=artifact.content_type,
            metadata=artifact.metadata_json,
        )
        payload: bytes | None = None
        if artifact.upload_mode is db_models.TemporalArtifactUploadMode.MULTIPART:
            self._require_standalone_use()
            if not artifact.upload_id:
                raise TemporalArtifactStateError("multipart upload session is missing")
            normalized_parts = self._normalize_parts(parts)
            if not normalized_parts:
                raise TemporalArtifactValidationError(
                    "parts are required for multipart completion"
                )
            try:
                await _run_in_storage_executor(
                    None,
                    lambda: self._store.complete_multipart_upload(
                        storage_key=artifact.storage_key,
                        upload_id=artifact.upload_id,
                        parts=normalized_parts,
                    ),
                )
            except Exception as exc:
                artifact.status = db_models.TemporalArtifactStatus.FAILED
                await self._finish_mutation()
                _raise_storage_error(
                    exc, artifact_id=artifact_id, operation="complete_upload"
                )
            if (
                validates_image
                or artifact.redaction_level
                is db_models.TemporalArtifactRedactionLevel.RESTRICTED
            ):
                payload = await self._read_storage_bytes(artifact, operation="complete")
            else:
                digest, actual_size = await self._stored_digest_and_size(artifact)
        else:
            payload = await self._read_single_put_payload_with_retry(artifact)

        if payload is not None:
            digest, actual_size = self._compute_digest_and_size(payload)
        if (
            artifact.upload_mode is db_models.TemporalArtifactUploadMode.SINGLE_PUT
            and actual_size > self._direct_upload_max_bytes
        ):
            artifact.status = db_models.TemporalArtifactStatus.FAILED
            await self._finish_mutation()
            raise TemporalArtifactValidationError(
                f"artifact exceeds max bytes ({self._direct_upload_max_bytes})"
            )
        try:
            self._validate_integrity_declarations(
                artifact,
                digest=digest,
                size_bytes=actual_size,
            )
        except TemporalArtifactValidationError:
            artifact.status = db_models.TemporalArtifactStatus.FAILED
            await self._finish_mutation()
            raise
        if validates_image:
            try:
                _validate_attachment_payload(
                    content_type=artifact.content_type,
                    payload=payload,
                )
            except TemporalArtifactValidationError:
                artifact.status = db_models.TemporalArtifactStatus.FAILED
                await self._finish_mutation()
                raise

        artifact.sha256 = digest
        artifact.size_bytes = actual_size
        artifact.status = db_models.TemporalArtifactStatus.COMPLETE
        artifact.upload_id = None
        artifact.upload_expires_at = None
        await self._finish_mutation()

        await self._create_preview_if_required(
            artifact=artifact,
            principal=principal,
            payload=payload,
            policy="auto-generated",
        )

        logger.info(
            "Temporal artifact complete operation principal=%s artifact_id=%s",
            principal,
            artifact.artifact_id,
        )
        return artifact

    async def _stored_digest_and_size(
        self, artifact: db_models.TemporalArtifact
    ) -> tuple[str, int]:
        """Hash a stored object without holding it in memory."""

        storage_key = artifact.storage_key

        def read() -> tuple[str, int]:
            digest = hashlib.sha256()
            size = 0
            for chunk in self._store.read_chunks(storage_key):
                digest.update(chunk)
                size += len(chunk)
            return digest.hexdigest(), size

        try:
            return await _run_in_storage_executor(None, read)
        except Exception as exc:
            _raise_storage_error(
                exc, artifact_id=artifact.artifact_id, operation="complete", read=True
            )

    async def _read_single_put_payload_with_retry(
        self,
        artifact: db_models.TemporalArtifact,
    ) -> bytes:
        last_error: Exception | None = None
        attempt_delays = (0.0, *_SINGLE_PUT_READ_RETRY_DELAYS_SECONDS)
        for attempt, delay_seconds in enumerate(attempt_delays, start=1):
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            try:
                return await _run_in_storage_executor(
                    None, self._store.read_bytes, artifact.storage_key
                )
            except Exception as exc:
                if not _is_retryable_single_put_read_error(exc):
                    raise
                last_error = exc
                if attempt < len(attempt_delays):
                    logger.debug(
                        "Temporal artifact single-put completion read retry pending "
                        "artifact_id=%s attempt=%s",
                        artifact.artifact_id,
                        attempt,
                    )
        raise TemporalArtifactStateError(
            "artifact upload is not complete"
        ) from last_error

    async def _read_storage_bytes(self, artifact, *, operation: str) -> bytes:
        try:
            return await _run_in_storage_executor(
                None, self._store.read_bytes, artifact.storage_key
            )
        except Exception as exc:
            _raise_storage_error(exc, artifact_id=artifact.artifact_id, operation=operation, read=True)

    async def validate_dependency_availability(
        self,
        artifact: db_models.TemporalArtifact,
        *,
        access: ArtifactAccessContext,
    ) -> None:
        """Check current retained-input metadata without bytes or a new grant.

        Previews do not reserve content. Integrity/admission still rechecks
        this owner before recording a required dependency or consuming bytes.
        """
        await self._assert_artifact_read_access(artifact, access=access)
        self._assert_not_quarantined(artifact)
        await self._validate_retained_availability(artifact)

    async def _validate_retained_availability(
        self,
        artifact: db_models.TemporalArtifact,
        reads: _PageReads | None = None,
    ) -> None:
        """Use lifecycle authority before bytes or a new consumer claim."""
        if (
            artifact.status is not db_models.TemporalArtifactStatus.COMPLETE
            or artifact.deleted_at is not None
            or artifact.hard_deleted_at is not None
        ):
            raise TemporalArtifactStateError("Dependency artifact is not available")
        now = datetime.now(UTC)
        if not _expired_without_pin_class(artifact, now):
            return
        held = await reads.held(artifact.artifact_id, now=now) if reads else None
        if held is None:
            held = artifact.artifact_id in await self._repository.held_past_expiry(
                [artifact.artifact_id], now=now
            )
        if not held:
            raise TemporalArtifactStateError("Dependency artifact is expired")

    async def _verify_dependency_bytes(
        self,
        artifact: db_models.TemporalArtifact,
        *,
        access: ArtifactAccessContext,
        expected_sha256: str | None,
        verified: set[_StorageIdentity],
    ) -> None:
        # Integrity verification returns no raw bytes and creates no raw grant.
        # Preserve metadata-authorized restricted-input admission separately
        # from the ordinary consumer raw-serving policy.
        await self.validate_dependency_availability(artifact, access=access)
        if (
            not artifact.sha256
            or artifact.size_bytes is None
            or (expected_sha256 is not None and artifact.sha256 != expected_sha256)
        ):
            raise TemporalArtifactStateError("Dependency artifact digest mismatch")
        identity = _storage_identity(artifact)
        if identity in verified:
            return
        try:
            matches = await _settled_storage_call(
                lambda: self._store.object_matches(
                    artifact.storage_key,
                    sha256=artifact.sha256,
                    size_bytes=artifact.size_bytes,
                )
            )
        except Exception as exc:  # noqa: BLE001 - preserve unknown storage errors
            _raise_storage_error(
                exc,
                artifact_id=artifact.artifact_id,
                operation="verify_dependencies",
                read=True,
            )
        if not matches:
            raise TemporalArtifactStateError(
                "Dependency artifact bytes unavailable or digest mismatch"
            )
        verified.add(identity)

    async def _lock_dependencies(
        self, root_artifact_id: str, entries: tuple[ArtifactDependency, ...]
    ) -> dict[str, db_models.TemporalArtifact]:
        """Keep the same nonblocking lock order for admission and later use."""
        locked = {}
        required_ids = {entry.artifact_id for entry in entries if entry.required} | {
            root_artifact_id
        }
        for artifact_id in sorted(
            {entry.artifact_id for entry in entries} | {root_artifact_id}
        ):
            try:
                locked[artifact_id] = await self._repository.get_artifact_for_update(
                    artifact_id, wait=False
                )
            except TemporalArtifactNotFoundError:
                if artifact_id in required_ids:
                    raise
        return locked

    async def _read_back_publication(
        self,
        root: db_models.TemporalArtifact,
        publication: ArtifactPublication,
        *,
        principal: str,
    ) -> None:
        if self._transaction_ownership is not ArtifactTransactionOwnership.CALLER:
            raise TemporalArtifactValidationError(
                "Verified publication requires a caller-owned transaction"
            )
        # Raw access is checked before the new link can confer any rights.
        # A matching payload alone cannot certify a different row identity.
        _, restored = await self.read(
            artifact_id=root.artifact_id, access=publication.read_access
        )
        if restored != publication.payload or self._compute_digest_and_size(
            restored
        ) != (root.sha256, root.size_bytes):
            raise TemporalArtifactReadbackError(
                "Remote checkpoint differs from the saved candidate"
            )
        if publication.link is not None:
            await self.link_artifact(
                artifact_id=root.artifact_id,
                principal=principal,
                execution_ref=publication.link,
            )

    async def record_verified_dependencies(
        self,
        *,
        root_artifact_id: str,
        dependencies: Iterable[ArtifactDependency],
        access: ArtifactAccessContext,
        bytes_only_roles: Iterable[str] = (),
        publication: ArtifactPublication | None = None,
    ) -> ArtifactDependencyClosure:
        """Atomically seal producer-verified immutable input identities.

        A publication reads back its locked root and stages any new link in
        this same transaction. Only positive storage checks can be shared,
        and only until this call returns.

        Entries in ``bytes_only_roles`` keep only their own exact bytes: history
        a root cites but does not consume, whose own closure follows that
        cited root's lifetime instead of accumulating into every successor.
        """
        access = ArtifactAccessContext.require(access)
        bytes_only_roles = frozenset(bytes_only_roles)
        entries = _normalized_dependencies(dependencies)
        # The direct request is distinct from its frozen transitive result.
        # A lost-ack retry must not expand a child's later first seal.
        root = await self._repository.get_artifact_for_update(
            root_artifact_id, wait=False
        )
        verified: set[_StorageIdentity] = set()
        if publication is not None:
            await self._read_back_publication(
                root, publication, principal=access.principal
            )
            verified.add(_storage_identity(root))
        request_digest = _dependency_digest(root.sha256, entries)
        previous = await self._repository.get_verified_dependencies(root_artifact_id)
        if previous is not None:
            if root.dependency_request_sha256 != request_digest:
                raise TemporalArtifactStateError(
                    "Immutable artifact dependency request already differs"
                )
            return await self._verify_sealed_entries(
                root_artifact_id, previous, access, verified
            )
        expanded = list(entries)
        observed_closures = {}
        for entry in entries:
            if entry.role in bytes_only_roles:
                continue
            try:
                nested = await self._repository.get_verified_dependencies(
                    entry.artifact_id
                )
            except TemporalArtifactNotFoundError:
                if entry.required:
                    raise
                continue
            observed_closures[entry.artifact_id] = nested
            for child in nested or ():
                expanded.append(
                    ArtifactDependency(
                        child.artifact_id,
                        child.sha256,
                        entry.required and child.required,
                        child.role,
                    )
                )
        entries = _normalized_dependencies(expanded)
        if any(entry.artifact_id == root_artifact_id for entry in entries):
            raise TemporalArtifactValidationError(
                "Artifact dependency closure cannot contain its root"
            )
        locked = await self._lock_dependencies(root_artifact_id, entries)
        for artifact_id, observed in observed_closures.items():
            if artifact_id not in locked:
                continue
            if (
                await self._repository.get_verified_dependencies(artifact_id)
                != observed
            ):
                raise TemporalArtifactStateError(
                    "Dependency closure changed during admission; retry"
                )
        root = locked[root_artifact_id]
        await self._verify_dependency_bytes(
            root, access=access, expected_sha256=root.sha256, verified=verified
        )
        available, missing = [], []
        for entry in entries:
            artifact = locked.get(entry.artifact_id)
            if artifact is None:
                missing.append(entry.artifact_id)
                continue
            # Authorization and policy failures never become optional absence.
            await self._assert_artifact_read_access(artifact, access=access)
            self._assert_not_quarantined(artifact)
            try:
                await self._verify_dependency_bytes(
                    artifact,
                    access=access,
                    expected_sha256=entry.sha256,
                    verified=verified,
                )
            except (TemporalArtifactNotFoundError, TemporalArtifactStateError):
                if entry.required:
                    raise
                missing.append(entry.artifact_id)
                continue
            available.append(
                ArtifactDependency(
                    entry.artifact_id, artifact.sha256, entry.required, entry.role
                )
            )
        verified_by_key = {
            (entry.artifact_id, entry.role): entry for entry in available
        }
        entries = tuple(
            verified_by_key.get((entry.artifact_id, entry.role), entry)
            for entry in entries
        )
        digest = _dependency_digest(root.sha256, entries, request_digest)
        previous = await self._repository.get_verified_dependencies(root_artifact_id)
        if previous is not None:
            if previous != entries:
                raise TemporalArtifactStateError(
                    "Immutable artifact dependency closure already differs"
                )
        else:
            for entry in entries:
                self._repository._session.add(
                    db_models.TemporalArtifactDependency(
                        root_artifact_id=root_artifact_id,
                        dependency_artifact_id=entry.artifact_id,
                        sha256=entry.sha256,
                        required=entry.required,
                        role=entry.role,
                    )
                )
            root.dependency_request_sha256 = request_digest
            root.dependency_closure_version = 1
            root.dependency_closure_sha256 = digest
            await self._finish_mutation()
        return ArtifactDependencyClosure(
            tuple(available), tuple(sorted(set(missing))), digest
        )

    async def dependency_proof(
        self, *, root_artifact_id: str, access: ArtifactAccessContext
    ) -> tuple[ArtifactDependency, ...] | None:
        """Return root-authorized producer proof, never bytes or child grants.

        Admission consumers must independently bind this root to their original
        trusted plan before using the proof in the existing delegation owner.
        """
        root = await self._repository.get_artifact(root_artifact_id)
        await self._verify_dependency_bytes(
            root,
            access=ArtifactAccessContext.require(access),
            expected_sha256=root.sha256,
            verified=set(),
        )
        return await self._repository.get_verified_dependencies(root_artifact_id)

    async def verified_dependencies(
        self, *, root_artifact_id: str, access: ArtifactAccessContext
    ) -> ArtifactDependencyClosure | None:
        """Verify retained closure availability without adding permission links."""
        access = ArtifactAccessContext.require(access)
        root = await self._repository.get_artifact(root_artifact_id)
        # Authorize before inspecting references, but defer storage I/O until
        # the complete set is locked. Unsealed roots have no set to lock.
        await self.validate_dependency_availability(root, access=access)
        entries = await self._repository.get_verified_dependencies(root_artifact_id)
        if entries is None:
            await self._verify_dependency_bytes(
                root, access=access, expected_sha256=root.sha256, verified=set()
            )
            return None
        return await self._verify_sealed_entries(
            root_artifact_id, entries, access, set()
        )

    async def _verify_sealed_entries(
        self,
        root_artifact_id: str,
        entries: tuple[ArtifactDependency, ...],
        access: ArtifactAccessContext,
        verified: set[_StorageIdentity],
    ) -> ArtifactDependencyClosure:
        locked = await self._lock_dependencies(root_artifact_id, entries)
        root = locked[root_artifact_id]
        await self._verify_dependency_bytes(
            root, access=access, expected_sha256=root.sha256, verified=verified
        )
        # No expansion here: a child's newly sealed closure cannot redefine
        # the exact immutable revision already admitted by this root.
        available, missing = [], []
        for entry in entries:
            artifact = locked.get(entry.artifact_id)
            if artifact is None:
                missing.append(entry.artifact_id)
                continue
            try:
                await self._assert_artifact_read_access(artifact, access=access)
            except TemporalArtifactAuthorizationError:
                if entry.required:
                    raise
                missing.append(entry.artifact_id)
                continue
            if entry.sha256 is None:
                # Missing original optional bytes never acquire invented provenance.
                missing.append(entry.artifact_id)
                continue
            try:
                await self._verify_dependency_bytes(
                    artifact,
                    access=access,
                    expected_sha256=entry.sha256,
                    verified=verified,
                )
            except (TemporalArtifactNotFoundError, TemporalArtifactStateError):
                if entry.required:
                    raise
                missing.append(entry.artifact_id)
                continue
            available.append(entry)
        return ArtifactDependencyClosure(
            tuple(available),
            tuple(sorted(set(missing))),
            root.dependency_closure_sha256,
        )

    async def read(
        self,
        *,
        artifact_id: str,
        access: ArtifactAccessContext,
    ) -> tuple[db_models.TemporalArtifact, bytes]:
        """Read bytes using trusted admission, with separate raw/quarantine gates."""
        access = ArtifactAccessContext.require(access)
        principal = access.principal
        admitted_principal = access.execution_principal
        artifact = await self._repository.get_artifact(artifact_id)
        await self._assert_artifact_read_access(artifact, access=access)
        if artifact.status is not db_models.TemporalArtifactStatus.COMPLETE:
            raise TemporalArtifactStateError("artifact is not readable")
        self._assert_not_quarantined(artifact)
        await self._validate_retained_availability(artifact)
        await self._assert_artifact_raw_access(
            artifact,
            access=access,
        )
        async with self._bounded_consumer_use(
            artifact_id=artifact.artifact_id,
            principal=principal,
            admitted_principal=admitted_principal,
            ttl_seconds=300,
        ):
            data = await self._read_storage_bytes(artifact, operation="read")
        logger.info(
            "Temporal artifact read operation principal=%s artifact_id=%s",
            principal,
            artifact.artifact_id,
        )
        return artifact, data

    async def verify_game_math_job_output(
        self, *, artifact_id: str, job, access: ArtifactAccessContext
    ) -> str:
        """Verify retained math output against its durable Container Job manifest.

        All byte reads still require current artifact authority. A copied JSON
        envelope or caller-authored metadata cannot join a job's publication.
        """
        from moonmind.schemas.container_job_models import ContainerJobArtifactPage

        artifact, body = await self.read(artifact_id=artifact_id, access=access)
        record = await self._repository.container_job_evidence_record(job.job_id)
        metadata = artifact.metadata_json or {}
        if (
            record is None
            or not record.artifacts_ref
            or metadata.get("container_job_id") != job.job_id
            or metadata.get("evidence_producer") != "game-math"
            or record.state != job.terminal_state
            or (record.terminal_outcome_json or {}).get("exitCode") != job.exit_code
        ):
            raise ValueError("game math output lacks matching job publication")
        _, manifest_body = await self.read(
            artifact_id=record.artifacts_ref, access=access
        )
        if len(manifest_body) > 1024 * 1024:
            raise ValueError("game math job manifest exceeds bound")
        manifest = ContainerJobArtifactPage.model_validate_json(manifest_body)
        if manifest.job_id != job.job_id or not any(
            row.name == "assessment"
            and row.artifact_ref == artifact_id
            and row.sha256 == hashlib.sha256(body).hexdigest()
            and row.collection_status == "collected"
            for row in manifest.artifacts
        ):
            raise ValueError("game math output differs from job manifest")
        return record.artifacts_ref

    async def read_chunks(
        self,
        *,
        artifact_id: str,
        access: ArtifactAccessContext,
        chunk_size: int = _STREAM_CHUNK_BYTES,
    ) -> tuple[db_models.TemporalArtifact, Iterable[bytes]]:
        access = ArtifactAccessContext.require(access)
        principal = access.principal
        admitted_principal = access.execution_principal
        artifact = await self._repository.get_artifact(artifact_id)
        await self._assert_artifact_read_access(artifact, access=access)
        if artifact.status is not db_models.TemporalArtifactStatus.COMPLETE:
            raise TemporalArtifactStateError("artifact is not readable")
        self._assert_not_quarantined(artifact)
        await self._validate_retained_availability(artifact)
        await self._assert_artifact_raw_access(
            artifact,
            access=access,
        )
        await self._observe_consumer_use(
            artifact_id=artifact.artifact_id,
            principal=principal,
            admitted_principal=admitted_principal,
            operation_kind="restore",
            ttl_seconds=300,
        )
        # Streaming iterables outlive this call, so the claim is held for
        # its TTL (then pruned) rather than released on return.
        def chunks():
            try:
                yield from self._store.read_chunks(artifact.storage_key, chunk_size=chunk_size)
            except Exception as exc:
                _raise_storage_error(exc, artifact_id=artifact.artifact_id, operation="read_chunks", read=True)

        iterator = chunks()
        # Open lazy transports before HTTP response headers commit to success.
        sentinel = object()
        first = await _run_in_storage_executor(None, next, iterator, sentinel)

        def remaining():
            try:
                if first is not sentinel:
                    yield first
                    yield from iterator
            finally:
                iterator.close()

        return artifact, remaining()

    async def read_path(
        self,
        *,
        artifact_id: str,
        access: ArtifactAccessContext,
    ) -> tuple[db_models.TemporalArtifact, Path]:
        access = ArtifactAccessContext.require(access)
        principal = access.principal
        admitted_principal = access.execution_principal
        artifact = await self._repository.get_artifact(artifact_id)
        await self._assert_artifact_read_access(artifact, access=access)
        if artifact.status is not db_models.TemporalArtifactStatus.COMPLETE:
            raise TemporalArtifactStateError("artifact is not readable")
        self._assert_not_quarantined(artifact)
        await self._validate_retained_availability(artifact)
        await self._assert_artifact_raw_access(
            artifact,
            access=access,
        )
        async with self._bounded_consumer_use(
            artifact_id=artifact.artifact_id,
            principal=principal,
            admitted_principal=admitted_principal,
            ttl_seconds=300,
        ):
            try:
                path = await _run_in_storage_executor(
                    None, self._store.read_path, artifact.storage_key
                )
                path.stat()
            except TemporalArtifactValidationError:
                raise
            except Exception as exc:
                _raise_storage_error(exc, artifact_id=artifact.artifact_id, operation="read_path", read=True)
            return artifact, path

    async def get_read_policy(
        self,
        *,
        artifact: db_models.TemporalArtifact,
        access: ArtifactAccessContext,
    ) -> ArtifactReadPolicy:
        access = ArtifactAccessContext.require(access)
        await self._assert_artifact_read_access(artifact, access=access)
        return await self._authorized_read_policy(artifact, access=access)

    async def _authorized_read_policy(
        self,
        artifact: db_models.TemporalArtifact,
        *,
        access: ArtifactAccessContext,
        reads: _PageReads | None = None,
    ) -> ArtifactReadPolicy:
        """Read policy of an artifact this request has already let ``access`` read.

        The read decision is not made again, so an administrator's read is
        recorded once per artifact and request.
        """
        preview = await self._current_preview(artifact, reads)
        retained = True
        try:
            await self._validate_retained_availability(artifact, reads)
        except TemporalArtifactStateError:
            retained = False
        if (
            preview is None
            and retained
            and artifact.redaction_level
            is db_models.TemporalArtifactRedactionLevel.RESTRICTED
            and not (artifact.metadata_json or {}).get("preview_of")
        ):
            preview = await self._regenerate_preview_for_reader(
                artifact=artifact, access=access
            )
        preview_ref = build_artifact_ref(preview) if preview is not None else None
        raw_access_allowed = retained and await self._artifact_raw_access_allowed(
            artifact,
            access=access,
            reads=reads,
        )
        default_read_ref = (
            preview_ref
            if preview_ref is not None and not raw_access_allowed
            else build_artifact_ref(artifact)
        )
        return ArtifactReadPolicy(
            raw_access_allowed=raw_access_allowed,
            preview_artifact_ref=preview_ref,
            default_read_ref=default_read_ref,
        )

    async def recover_recorded_saved_work_inputs(self, *, contract: Any) -> None:
        """Decode retained publication input admission in this concrete session.

        Workers call this operation through their session-bound artifact proxy;
        private repository operations stay within the artifact-service owner.
        """
        from moonmind.workflows.temporal.publication_recovery import (
            recover_recorded_saved_work_inputs,
        )

        await recover_recorded_saved_work_inputs(self, contract)

    async def find_saved_work_publication_decisions(
        self, *, workflow_id: str, operation_key: str
    ) -> list[dict[str, Any]]:
        return await find_saved_work_publication_decisions(
            self, workflow_id=workflow_id, operation_key=operation_key
        )

    async def persist_saved_work_publication_decision(
        self,
        *,
        workflow_id: str,
        run_id: str,
        operation_key: str,
        decision: Mapping[str, Any],
    ) -> None:
        await persist_saved_work_publication_decision(
            self,
            workflow_id=workflow_id,
            run_id=run_id,
            operation_key=operation_key,
            decision=decision,
        )

    async def persist_publication_record(
        self,
        *,
        name: str,
        link_type: str,
        payload: dict[str, Any],
        workflow_id: str,
        run_id: str,
        operation_key: str,
        producer: str,
        labels: list[str],
        identity: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        return await _persist_publication_record(
            self,
            name=name,
            link_type=link_type,
            payload=payload,
            workflow_id=workflow_id,
            run_id=run_id,
            operation_key=operation_key,
            producer=producer,
            labels=labels,
            identity=identity,
        )

    async def readmit_continuation_attachment(
        self,
        *,
        artifact_id: str,
        execution: ExecutionRef,
        access: ArtifactAccessContext,
    ) -> None:
        """Restore a lost link only from the pre-dispatch copied-evidence receipt.

        Old receipts without copy admission keep existing links, but cannot mint
        replacement grants from mutable parameters or caller-supplied provenance.
        """
        from temporalio import activity

        from api_service.services.linked_continuation import (
            LinkedContinuationConflict,
            compute_request_digest,
            evidence_copy_admission,
        )

        from moonmind.workflows.temporal.service import TemporalExecutionService

        access = ArtifactAccessContext.require(access)
        info = activity.info()
        namespace = getattr(info, "workflow_namespace", None) or info.namespace
        if (
            execution.link_type != "input.attachment"
            or execution.workflow_id != info.workflow_id
            or execution.run_id != info.workflow_run_id
            or execution.namespace != namespace
            or access.execution_principal != f"workflow:{info.workflow_id}"
        ):
            raise TemporalArtifactAuthorizationError(
                "continuation evidence link target is not the active execution"
            )
        canonical, receipt = await self._repository.continuation_attachment_admission(
            info.workflow_id
        )
        if canonical is None or receipt is None or canonical.namespace != namespace:
            raise TemporalArtifactAuthorizationError(
                "continuation evidence has no destination admission"
            )
        expected_key = "continue:" + compute_request_digest(
            {
                "sourceWorkflowId": receipt.source_workflow_id,
                "sourceRunId": receipt.source_run_id,
                "idempotencyKey": receipt.idempotency_key,
            }
        )
        pending = (
            receipt.reserved_at is None
            and receipt.destination_run_id is None
            and TemporalExecutionService.has_pending_start_attempt(canonical)
        )
        if (
            receipt.relationship_type != "linked_continuation"
            or receipt.destination_workflow_id != info.workflow_id
            or canonical.create_idempotency_key != expected_key
            or (
                receipt.destination_run_id
                and receipt.destination_run_id != info.workflow_run_id
            )
            or (canonical.run_id != info.workflow_run_id and not pending)
        ):
            raise TemporalArtifactAuthorizationError(
                "continuation evidence conflicts with destination admission"
            )
        try:
            copies = evidence_copy_admission(receipt, namespace=namespace)
        except LinkedContinuationConflict as exc:
            raise TemporalArtifactAuthorizationError(str(exc)) from exc
        proof = next(
            (entry for entry in copies if entry["artifactId"] == artifact_id), None
        )
        if proof is None:
            raise TemporalArtifactAuthorizationError(
                "artifact is not a recorded continuation evidence copy"
            )
        artifact = await self._repository.get_artifact(artifact_id)
        metadata = artifact.metadata_json or {}
        if (
            artifact.status is not db_models.TemporalArtifactStatus.COMPLETE
            or artifact.hard_deleted_at is not None
            or metadata.get("artifact_class") != "linked_continuation_source_evidence"
            or metadata.get("source_ref") != proof["sourceRef"]
            or artifact.sha256 != proof["sha256"]
            or artifact.size_bytes != proof["sizeBytes"]
            or artifact.content_type != proof["contentType"]
        ):
            raise TemporalArtifactAuthorizationError(
                "continuation evidence copy no longer matches its admission"
            )
        # The exact receipt admits ordinary bytes, never a raw/recovery bypass.
        # Reading also checks quarantine and availability before restoring links.
        _, body = await self.read(
            artifact_id=artifact_id, access=access._with_verified_inputs((artifact_id,))
        )
        if (
            len(body) != proof["sizeBytes"]
            or hashlib.sha256(body).hexdigest() != proof["sha256"]
        ):
            raise TemporalArtifactAuthorizationError(
                "continuation evidence bytes conflict with admitted digest"
            )

    async def get_metadata(
        self,
        *,
        artifact_id: str,
        access: ArtifactAccessContext,
    ) -> tuple[
        db_models.TemporalArtifact,
        list[db_models.TemporalArtifactLink],
        bool,
        ArtifactReadPolicy,
    ]:
        access = ArtifactAccessContext.require(access)
        artifact = await self._repository.get_artifact(artifact_id)
        await self._assert_artifact_read_access(artifact, access=access)
        links = await self._repository.list_links(artifact.artifact_id)
        pinned = await self._repository.get_pin(artifact.artifact_id)
        read_policy = await self._authorized_read_policy(artifact, access=access)
        return artifact, links, pinned is not None, read_policy

    async def list_authorized_collection(
        self,
        *,
        access: ArtifactAccessContext,
        category: str,
        query: str | None,
        offset: int,
        limit: int,
    ) -> tuple[
        list[tuple[db_models.TemporalArtifact, list[db_models.TemporalArtifactLink]]],
        bool,
    ]:
        """Return one authorized collection page and whether another follows.

        Category, search, ordering and paging run in SQL, so a page for an
        admitted caller costs one bounded query plus one link lookup; a person
        sees their own artifacts and an administrator everyone's. Other readers
        keep the per-artifact read check and scan filtered candidates until the
        page fills; there is no exact total because counting every match is the
        unbounded part.
        """
        access = ArtifactAccessContext.require(access)
        if access.admission is not None:
            from moonmind.security.run_access import reads_every_run

            page = await self._repository.list_collection_page(
                category=category,
                query=query,
                offset=offset,
                limit=limit + 1,
                owner_id=(
                    None
                    if reads_every_run(access.admission)
                    else access.admission.owner_id
                ),
            )
        else:
            page = []
            authorized = 0
            candidate_offset = 0
            batch_size = max(100, 2 * (limit + 1))
            while len(page) <= limit:
                candidates = await self._repository.list_collection_page(
                    category=category,
                    query=query,
                    offset=candidate_offset,
                    limit=batch_size,
                )
                for artifact in candidates:
                    try:
                        await self._assert_artifact_read_access(
                            artifact,
                            access=access,
                        )
                    except TemporalArtifactAuthorizationError:
                        continue
                    if authorized >= offset:
                        page.append(artifact)
                        if len(page) > limit:
                            break
                    authorized += 1
                if len(candidates) < batch_size:
                    break
                candidate_offset += batch_size
        has_more = len(page) > limit
        page = page[:limit]
        links_by_artifact: dict[str, list[db_models.TemporalArtifactLink]] = {
            artifact.artifact_id: [] for artifact in page
        }
        for link in await self._repository.list_links_for_artifacts(
            list(links_by_artifact)
        ):
            links_by_artifact[link.artifact_id].append(link)
        return [
            (artifact, links_by_artifact[artifact.artifact_id]) for artifact in page
        ], has_more

    async def presign_download(
        self,
        *,
        artifact_id: str,
        access: ArtifactAccessContext,
        use_ttl_seconds: int | None = None,
    ) -> tuple[db_models.TemporalArtifact, datetime, str]:
        access = ArtifactAccessContext.require(access)
        principal = access.principal
        admitted_principal = access.execution_principal
        artifact = await self._repository.get_artifact(artifact_id)
        await self._assert_artifact_read_access(artifact, access=access)
        if artifact.status is not db_models.TemporalArtifactStatus.COMPLETE:
            raise TemporalArtifactStateError("artifact is not readable")
        self._assert_not_quarantined(artifact)
        await self._validate_retained_availability(artifact)
        await self._assert_artifact_raw_access(
            artifact,
            access=access,
        )

        # Bound signed-download validity by artifact/use/security policy
        # (#4017 impl-07): restricted content always uses the short bound.
        # Issued URLs are bearer tokens until expiry; UI state never retracts
        # them (see download_policy_statement()).
        bounded_ttl, _revocation = self._bounded_download_ttl(
            artifact=artifact,
            use_ttl_seconds=use_ttl_seconds,
        )
        # The bearer URL outlives this call, so hold a matching use claim
        # for the URL lifetime; the sweeper observes it as an in-flight
        # consumer instead of expiring the artifact mid-download.
        await self._observe_consumer_use(
            artifact_id=artifact.artifact_id,
            principal=principal,
            admitted_principal=admitted_principal,
            operation_kind="download",
            ttl_seconds=bounded_ttl,
        )
        expires_at = datetime.now(UTC) + timedelta(seconds=bounded_ttl)
        if artifact.storage_backend is db_models.TemporalArtifactStorageBackend.S3:
            is_json = (artifact.content_type or "").split(";", 1)[
                0
            ].strip().lower() == "application/json"
            download_filename = (
                f"{artifact.artifact_id}.json" if is_json else artifact.artifact_id
            )
            url = self._store.presign_download(
                storage_key=artifact.storage_key,
                expires_in_seconds=bounded_ttl,
                download_filename=download_filename,
            )
        else:
            url = f"/api/artifacts/{artifact.artifact_id}/download"
        logger.info(
            "Temporal artifact presign_download principal=%s artifact_id=%s",
            principal,
            artifact.artifact_id,
        )
        return artifact, expires_at, url

    async def keep_schedule_input_copies(
        self, *, definition_id: UUID, root_artifact_id: str
    ) -> bool:
        """Hold a schedule's current saved inputs in the database as well.

        Storage would otherwise hold the only copy of what a schedule runs,
        including its authored instructions: once those objects are lost, the
        schedule can neither start nor be rebuilt. Copies follow the saved
        revision, so an input that left it is dropped. The bytes stay inside
        this service; a copy is not another way to read an artifact. Returns
        whether the held copies changed, for the caller to commit.
        """
        await self.restore_schedule_inputs(definition_id=definition_id)
        try:
            saved = await self._schedule_revision_inputs(root_artifact_id)
        except TemporalArtifactError as exc:
            # Keep what is held: an unreadable seal does not say which inputs
            # left the revision.
            logger.warning(
                "Schedule %s saved inputs were not copied: %s", definition_id, exc
            )
            return False
        held = await self._repository.schedule_input_copy_ids(definition_id)
        await self._repository.drop_schedule_input_copies(
            definition_id, held - saved.keys()
        )
        changed = bool(held - saved.keys())
        for artifact_id in sorted(saved.keys() - held):
            artifact = saved[artifact_id]
            try:
                body = await self._read_storage_bytes(
                    artifact, operation="keep_schedule_input"
                )
            except TemporalArtifactBytesMissingError:
                # Lost before a copy existed. The read that needs it says so.
                continue
            except TemporalArtifactError as exc:
                # The next schedule refresh takes the copy again.
                logger.warning(
                    "Schedule %s input %s was not copied: %s",
                    definition_id,
                    artifact_id,
                    exc,
                )
                continue
            if hashlib.sha256(body).hexdigest() != artifact.sha256:
                logger.warning(
                    "Schedule %s input %s differs from its recorded digest and "
                    "was not copied",
                    definition_id,
                    artifact_id,
                )
                continue
            await self._repository.add_schedule_input_copy(
                definition_id, artifact_id, body
            )
            changed = True
        return changed

    async def _schedule_revision_inputs(
        self, root_artifact_id: str
    ) -> dict[str, db_models.TemporalArtifact]:
        """The saved revision's root and required inputs that fit a copy."""
        entries = await self._repository.get_verified_dependencies(root_artifact_id)
        inputs = {}
        for artifact_id in {root_artifact_id} | {
            entry.artifact_id for entry in entries or () if entry.required
        }:
            artifact = await self._repository.get_artifact(artifact_id)
            if _schedule_input_can_be_copied(artifact):
                inputs[artifact_id] = artifact
        return inputs

    async def restore_schedule_inputs(self, *, definition_id: UUID) -> None:
        """Put back saved inputs that storage no longer holds intact.

        Only a copy matching the artifact's recorded digest is written, to the
        key the artifact already names, so no reference or grant changes.
        """
        for artifact_id in sorted(
            await self._repository.schedule_input_copy_ids(definition_id)
        ):
            try:
                artifact = await self._repository.get_artifact(artifact_id)
            except TemporalArtifactNotFoundError:
                continue
            if not _schedule_input_can_be_copied(artifact):
                continue
            try:
                intact = await _settled_storage_call(
                    functools.partial(
                        self._store.object_matches,
                        artifact.storage_key,
                        sha256=artifact.sha256,
                        size_bytes=artifact.size_bytes,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - preserve unknown storage errors
                _raise_storage_error(
                    exc, artifact_id=artifact_id, operation="restore_schedule_input"
                )
            if intact:
                continue
            body = await self._repository.schedule_input_copy(
                definition_id, artifact_id
            )
            if body is None or hashlib.sha256(body).hexdigest() != artifact.sha256:
                logger.warning(
                    "Schedule %s copy of input %s differs from its recorded "
                    "digest and was not restored",
                    definition_id,
                    artifact_id,
                )
                continue
            try:
                await _settled_storage_call(
                    functools.partial(
                        self._store.write_bytes,
                        artifact.storage_key,
                        body,
                        content_type=artifact.content_type,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - preserve unknown storage errors
                _raise_storage_error(
                    exc, artifact_id=artifact_id, operation="restore_schedule_input"
                )
            logger.warning(
                "Restored schedule %s input %s to artifact storage from its "
                "database copy",
                definition_id,
                artifact_id,
            )

    async def readmit_scheduled_inputs(
        self,
        *,
        artifact_ids: Iterable[str] | None,
        execution: ExecutionRef,
    ) -> Mapping[str, Any]:
        """Delegate exact saved-revision inputs to the actual scheduled Activity.

        A dependency seal is integrity/retention, never raw-read permission.
        The scheduler's immutable start selects a revision whose existing grant
        links record the original operator's explicit direct input selection.
        """
        from temporalio import activity
        from temporalio.service import RPCError, RPCStatusCode

        from moonmind.workflows.temporal.client import TemporalClientAdapter
        from moonmind.workflows.temporal.schedule_mapping import (
            scheduled_definition_id,
            scheduled_input_scope,
        )

        info = activity.info()
        if (execution.namespace, execution.workflow_id, execution.run_id) != (
            info.namespace,
            info.workflow_id,
            info.workflow_run_id,
        ):
            raise TemporalArtifactAuthorizationError(
                "scheduled input target conflicts with Activity authority"
            )
        definition_id = scheduled_definition_id(execution.workflow_id)
        if definition_id is None:
            raise TemporalArtifactAuthorizationError(
                "execution is not a native scheduled occurrence"
            )
        adapter = TemporalClientAdapter()
        try:
            client = await adapter.get_client()
            if client.namespace != execution.namespace:
                raise ValueError("namespace mismatch")
            admitted = await asyncio.wait_for(
                adapter.read_scheduled_workflow_start_input(
                    execution.workflow_id, run_id=execution.run_id
                ),
                timeout=10,
            )
        except Exception as exc:  # noqa: BLE001 - Preserve bounded retries without retaining transport payloads.
            if isinstance(exc, (ValueError, TypeError)) or (
                isinstance(exc, RPCError)
                and exc.status
                in {
                    RPCStatusCode.INVALID_ARGUMENT,
                    RPCStatusCode.NOT_FOUND,
                    RPCStatusCode.PERMISSION_DENIED,
                    RPCStatusCode.UNAUTHENTICATED,
                    RPCStatusCode.FAILED_PRECONDITION,
                }
            ):
                raise TemporalArtifactAuthorizationError(
                    "scheduled original-start authority is invalid or denied"
                ) from None
            # Existing Activity budgets own transient authority-read retries.
            # Never serialize transport details or start arguments in history.
            raise TemporalArtifactUnavailableError(
                "", dependency="scheduled_authority", operation="read_original_start"
            ) from None
        root_id = admitted.get("scheduled_input_artifact_ref")
        if root_id is None:
            # Retained starts predating revision grants gain no new rights.
            # Existing admitted execution rights remain usable as before.
            return admitted
        if not isinstance(root_id, str) or not ARTIFACT_ID_PATTERN.fullmatch(root_id):
            raise TemporalArtifactAuthorizationError(
                "scheduled input revision authority is unavailable"
            )
        source_access = ArtifactAccessContext.for_execution(
            scheduled_input_scope(definition_id, root_id)
        )
        # The occurrence that finds storage emptied still starts.
        await self.restore_schedule_inputs(definition_id=definition_id)
        root, _body = await self.read(artifact_id=root_id, access=source_access)
        if (root.metadata_json or {}).get("artifact_class") not in {
            "schedule.input_manifest",
            "omnigent.execution_plan",
        }:
            raise TemporalArtifactAuthorizationError(
                "scheduled input revision authority is invalid"
            )
        selected = schedule_input_artifact_ids(
            {
                "initialParameters": admitted.get("initial_parameters"),
                "inputArtifactRef": admitted.get("input_artifact_ref"),
                "planArtifactRef": admitted.get("plan_artifact_ref"),
            }
        )
        requested = selected if artifact_ids is None else set(artifact_ids)
        if not requested <= selected:
            raise TemporalArtifactAuthorizationError(
                "artifact is not a selected scheduled input"
            )
        proof = await self.dependency_proof(root_artifact_id=root_id, access=source_access)
        if proof is None:
            raise TemporalArtifactAuthorizationError(
                "scheduled input revision lacks its integrity seal"
            )
        # The verified retention closure authorizes only internal integrity
        # checks. Raw grants below still use the exact direct-input scope.
        closure = await self.verified_dependencies(
            root_artifact_id=root_id,
            access=source_access._with_verified_inputs(
                entry.artifact_id for entry in proof
            ),
        )
        if closure is None:
            raise TemporalArtifactAuthorizationError(
                "scheduled input revision lacks its integrity seal"
            )
        dependencies = {entry.artifact_id: entry for entry in closure.dependencies}
        for artifact_id in sorted(requested):
            if artifact_id == root_id:
                continue
            if artifact_id not in dependencies or not dependencies[artifact_id].required:
                raise TemporalArtifactAuthorizationError(
                    "scheduled input is outside the saved revision"
                )
            artifact, body = await self.read(artifact_id=artifact_id, access=source_access)
            if (
                artifact.sha256 != dependencies[artifact_id].sha256
                or hashlib.sha256(body).hexdigest() != artifact.sha256
            ):
                raise TemporalArtifactStateError("scheduled input integrity mismatch")
        await self.delegate_read_access(
            artifact_ids=requested | {root_id},
            workflow_id=execution.workflow_id,
            namespace=execution.namespace,
            access=source_access,
        )
        return admitted

    async def delegate_read_access(
        self,
        *,
        artifact_ids: Iterable[str],
        workflow_id: str,
        access: ArtifactAccessContext,
        namespace: str | None = None,
    ) -> None:
        """Persist the exact read rights approved by an existing admission owner.

        Uses ordinary artifact execution links. An empty run identifies this
        workflow's input admission before Temporal assigns its first run; it
        never claims a source run was a destination run. Only restricted bytes
        explicitly authorized at admission receive a raw-read link. Quarantine
        always overrides these grants. Creator and quota ownership are untouched.
        """
        access = ArtifactAccessContext.require(access)
        if not str(workflow_id or "").strip():
            raise TemporalArtifactValidationError("delegated workflow is required")
        admitted = []
        for artifact_id in sorted(set(artifact_ids)):
            artifact = await self._repository.get_artifact_for_update(artifact_id)
            await self._assert_artifact_read_access(artifact, access=access)
            await self._assert_artifact_raw_access(artifact, access=access)
            await self._validate_retained_availability(artifact)
            admitted.append(artifact)
        namespace = namespace or self._default_namespace
        for artifact in admitted:
            link_type = (
                _DELEGATED_RAW_LINK_TYPE
                if artifact.redaction_level
                is db_models.TemporalArtifactRedactionLevel.RESTRICTED
                else _DELEGATED_INPUT_LINK_TYPE
            )
            if any(
                link.namespace == namespace
                and link.workflow_id == workflow_id
                and link.link_type == link_type
                for link in await self._repository.list_links(artifact.artifact_id)
            ):
                continue
            await self._repository.add_link(
                artifact_id=artifact.artifact_id,
                execution=ExecutionRef(
                    namespace=namespace,
                    workflow_id=workflow_id,
                    run_id="",
                    link_type=link_type,
                    label="Admitted workflow input",
                ),
            )
        await self._finish_mutation()

    async def link_artifact(
        self,
        *,
        artifact_id: str,
        principal: str,
        execution_ref: dict[str, Any] | ExecutionRef,
    ) -> db_models.TemporalArtifactLink:
        # Lock before the insert so a tombstone purge cannot delete the row
        # between this read and the link's foreign-key check.
        artifact = await self._repository.get_artifact_for_update(artifact_id)
        coerced_execution_ref = self._coerce_execution_ref(execution_ref)
        if coerced_execution_ref.link_type in {"review.set", "review.item"}:
            raise TemporalArtifactAuthorizationError("review artifacts require scoped submission")
        if coerced_execution_ref.link_type in _RESERVED_READ_LINK_TYPES:
            raise TemporalArtifactAuthorizationError(
                "read grants require trusted input admission"
            )
        # Single-user (#4351): execution-scoped workflow principals may link
        # to their own execution without an operator bypass; linking to any
        # other execution still requires owner/operator mutation access.
        workflow_id = self._workflow_id_for_principal(principal)
        if (
            workflow_id is not None
            and str(getattr(coerced_execution_ref, "workflow_id", "") or "").strip()
            == workflow_id
        ):
            pass
        else:
            await self._assert_mutation_access(artifact, principal=principal)
        from moonmind.workflows.temporal.report_artifacts import (
            validate_report_artifact_contract,
        )

        validate_report_artifact_contract(
            link_type=coerced_execution_ref.link_type,
            metadata=artifact.metadata_json,
            allow_internal_metadata=True,
        )
        link = await self._repository.add_link(
            artifact_id=artifact_id,
            execution=coerced_execution_ref,
        )
        if (
            artifact.retention_class
            is db_models.TemporalArtifactRetentionClass.STANDARD
        ):
            derived = _derive_retention(None, link.link_type)
            artifact.retention_class = derived
            artifact.expires_at = _expires_at_for_retention(
                derived,
                datetime.now(UTC),
                retention_days=_chosen_retention_days(artifact),
            )
        await self._finish_mutation()
        logger.info(
            "Temporal artifact link operation principal=%s artifact_id=%s",
            principal,
            artifact.artifact_id,
        )
        return link

    async def list_for_execution(
        self,
        *,
        namespace: str,
        workflow_id: str,
        run_id: str,
        access: ArtifactAccessContext,
        link_type: str | None = None,
        latest_only: bool = False,
    ) -> list[db_models.TemporalArtifact]:
        artifacts, _reads, _more = await self._readable_for_execution(
            namespace=namespace,
            workflow_id=workflow_id,
            run_id=run_id,
            access=access,
            link_type=link_type,
            latest_only=latest_only,
        )
        return artifacts

    async def list_execution_metadata(
        self,
        *,
        namespace: str,
        workflow_id: str,
        run_id: str,
        access: ArtifactAccessContext,
        link_type: str | None = None,
        latest_only: bool = False,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> tuple[
        list[
            tuple[
                db_models.TemporalArtifact,
                list[db_models.TemporalArtifactLink],
                bool,
                ArtifactReadPolicy,
            ]
        ],
        str | None,
    ]:
        """A page of one execution's artifacts with their metadata and read policy.

        Each artifact's read is decided once, and its links, pin, preview and
        retention are read for the whole page, so a page costs a fixed number
        of statements however many artifacts it holds. Without ``limit`` the
        page is every readable artifact. The returned cursor names the page's
        last artifact when another readable one follows; pass it back as
        ``cursor`` to continue.
        """
        artifacts, reads, more = await self._readable_for_execution(
            namespace=namespace,
            workflow_id=workflow_id,
            run_id=run_id,
            access=access,
            link_type=link_type,
            latest_only=latest_only,
            limit=limit,
            cursor=cursor,
        )
        reads.narrow(artifacts)
        rows = []
        for artifact in artifacts:
            rows.append(
                (
                    artifact,
                    await reads.links(artifact.artifact_id),
                    await reads.pinned(artifact.artifact_id),
                    await self._authorized_read_policy(
                        artifact, access=access, reads=reads
                    ),
                )
            )
        return rows, artifacts[-1].artifact_id if more else None

    async def _readable_for_execution(
        self,
        *,
        namespace: str,
        workflow_id: str,
        run_id: str,
        access: ArtifactAccessContext,
        link_type: str | None,
        latest_only: bool,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> tuple[list[db_models.TemporalArtifact], _PageReads, bool]:
        """Artifacts of one execution ``access`` may read, newest link first.

        Also returns the page's reads and whether another readable artifact
        follows. Unreadable ones are passed over without a trace, so a page
        never shows that someone else's artifacts exist.
        """
        access = ArtifactAccessContext.require(access)
        if not access.principal:
            raise TemporalArtifactAuthorizationError("principal required")
        reads = _PageReads(self._repository)

        async def readable(artifact):
            try:
                await self._assert_artifact_read_access(
                    artifact, access=access, reads=reads
                )
            except (TemporalArtifactAuthorizationError, TemporalArtifactNotFoundError):
                return False
            return True

        if latest_only and link_type:
            latest = await self._repository.latest_for_execution_link(
                namespace=namespace,
                workflow_id=workflow_id,
                run_id=run_id,
                link_type=link_type,
            )
            reads.add([latest] if latest else [])
            visible = [latest] if latest and await readable(latest) else []
            return visible, reads, False
        execution = {
            "namespace": namespace,
            "workflow_id": workflow_id,
            "run_id": run_id,
            "link_type": link_type,
        }
        stale = TemporalArtifactValidationError(
            "Artifact list cursor is no longer in this list; start again"
        )
        # A cursor must name an artifact of this list that the caller may read.
        # Any other answers as one no longer in the list, so a cursor cannot
        # tell someone else's run from a missing one.
        anchor = None
        if cursor is not None:
            anchor = await self._repository.get_linked_artifact(
                artifact_id=cursor, **execution
            )
            if anchor is None:
                raise stale
        # Read one past the page, to learn whether another follows, and enough
        # rows at a time that unreadable ones cost few round trips.
        batch_size = None if limit is None else max(limit + 1, 100)
        visible: list[db_models.TemporalArtifact] = []
        after = cursor
        while True:
            batch = await self._repository.list_for_execution(
                **execution, after=after, limit=batch_size
            )
            if anchor is not None:
                # Decided with the first batch, so they share its reads.
                reads.add([anchor, *batch])
                if not await readable(anchor):
                    raise stale
                anchor = None
            else:
                reads.add(batch)
            for artifact in batch:
                if limit is not None and len(visible) > limit:
                    break
                if await readable(artifact):
                    visible.append(artifact)
            if batch_size is None or len(batch) < batch_size or len(visible) > limit:
                break
            after = batch[-1].artifact_id
        if limit is None or len(visible) <= limit:
            return visible, reads, False
        return visible[:limit], reads, True

    async def pin(
        self,
        *,
        artifact_id: str,
        principal: str,
        reason: str | None,
    ) -> db_models.TemporalArtifactPin:
        # Locked for the same reason as link_artifact.
        artifact = await self._repository.get_artifact_for_update(artifact_id)
        await self._assert_mutation_access(artifact, principal=principal)
        pin = await self._repository.pin_artifact(
            artifact_id=artifact_id,
            principal=principal,
            reason=reason,
        )
        artifact.retention_class = db_models.TemporalArtifactRetentionClass.PINNED
        artifact.expires_at = None
        await self._finish_mutation()
        return pin

    async def unpin(
        self,
        *,
        artifact_id: str,
        principal: str,
    ) -> None:
        artifact = await self._repository.get_artifact(artifact_id)
        await self._assert_mutation_access(artifact, principal=principal)
        await self._repository.unpin_artifact(artifact_id)
        if artifact.retention_class is db_models.TemporalArtifactRetentionClass.PINNED:
            links = await self._repository.list_links(artifact_id)
            artifact.retention_class = _strongest_retention_class(
                _derive_retention(None, link.link_type) for link in links
            )
            artifact.expires_at = _expires_at_for_retention(
                artifact.retention_class,
                datetime.now(UTC),
                retention_days=_chosen_retention_days(artifact),
            )
        await self._finish_mutation()

    async def soft_delete(
        self,
        *,
        artifact_id: str,
        principal: str,
        admin: bool = False,
        admin_reason: str | None = None,
    ) -> db_models.TemporalArtifact:
        # Eligibility and admission share one row-lock recheck (#4017
        # impl-04): a soft delete either observes no live protection or is an
        # explicit administrator deletion with a stated reason.
        artifact = await self._repository.get_artifact_for_update(artifact_id)
        await self._assert_mutation_access(artifact, principal=principal)
        if await self._repository.has_saved_definition_reference(artifact_id):
            raise TemporalArtifactStateError(
                f"SAVED_WORK_DELETE_BLOCKED: artifact {artifact_id} is retained by a saved schedule or Skill definition"
            )
        if artifact.status is db_models.TemporalArtifactStatus.DELETED:
            return artifact
        reference_now = datetime.now(UTC)
        live_claims = await self._repository.list_live_use_claims(
            artifact_id, now=reference_now
        )
        if not admin and await self._repository.has_active_journal_reference(
            artifact_id
        ):
            raise TemporalArtifactStateError(
                "SAVED_WORK_DELETE_BLOCKED: artifact "
                f"{artifact_id} is an active recovery journal"
            )
        if live_claims and not admin:
            holders = sorted({claim.owner_principal for claim in live_claims})
            raise TemporalArtifactStateError(
                "SAVED_WORK_DELETE_BLOCKED: artifact "
                f"{artifact_id} has live use protection "
                f"({', '.join(holders)}); use explicit administrator deletion"
            )
        if admin and not (admin_reason or "").strip():
            raise TemporalArtifactValidationError(
                "administrator deletion requires an explicit reason"
            )
        if admin and live_claims:
            logger.warning(
                "Temporal artifact admin soft_delete overrides live use "
                "principal=%s artifact_id=%s consumers=%s reason=%s",
                principal,
                artifact.artifact_id,
                ",".join(sorted({c.owner_principal for c in live_claims})),
                admin_reason,
            )
        artifact.status = db_models.TemporalArtifactStatus.DELETED
        artifact.deleted_at = reference_now
        await self._repository.unpin_artifact(artifact.artifact_id)
        await self._finish_mutation()
        logger.info(
            "Temporal artifact soft_delete principal=%s artifact_id=%s",
            principal,
            artifact.artifact_id,
        )
        return artifact

    async def admin_delete(
        self,
        *,
        artifact_id: str,
        principal: str,
        reason: str,
    ) -> dict[str, Any]:
        """Explicit administrator deletion, separate from ordinary expiry.

        Active consumers are named (not silently dropped): their use claims
        stay on the row so subsequent reads/admissions observe an explicit
        deleting state instead of silent loss.
        """
        artifact = await self.soft_delete(
            artifact_id=artifact_id,
            principal=principal,
            admin=True,
            admin_reason=reason,
        )
        reference_now = datetime.now(UTC)
        live_claims = await self._repository.list_live_use_claims(
            artifact_id, now=reference_now
        )
        return {
            "artifactId": artifact.artifact_id,
            "status": str(getattr(artifact.status, "value", artifact.status)),
            "adminReason": reason,
            "activeConsumers": sorted({c.owner_principal for c in live_claims}),
        }

    async def _delete_object_recoverably(
        self,
        *,
        artifact: db_models.TemporalArtifact,
        principal: str,
    ) -> None:
        """Delete object bytes through a persisted intent (#4017 impl-05)."""
        await self._repository.record_deletion_intent(
            artifact_id=artifact.artifact_id, principal=principal
        )
        await self._repository.flush()
        try:
            await _run_in_storage_executor(
                None, self._store.delete, artifact.storage_key
            )
        except FileNotFoundError as exc:
            # Absent objects already converge to gone; reconcile, don't fail.
            await self._repository.note_deletion_attempt(
                artifact_id=artifact.artifact_id,
                error=f"object-absent:{exc}",
            )
            return
        except Exception as exc:  # noqa: BLE001 - recorded for reconciliation
            await self._repository.note_deletion_attempt(
                artifact_id=artifact.artifact_id,
                error=f"{type(exc).__name__}:{exc}",
            )
            raise TemporalArtifactStateError(
                "SAVED_WORK_DELETE_RETRY: object-store delete failed for "
                f"{artifact.artifact_id}; intent persisted for sweeper "
                "reconciliation"
            ) from exc
        await self._repository.note_deletion_attempt(
            artifact_id=artifact.artifact_id, error=None
        )

    async def _reconcile_pending_writes(
        self, *, now: datetime, limit: int
    ) -> tuple[int, bool]:
        """Use the existing lifecycle budget to retire settled upload intents."""
        self._pending_write_page_advanced = False
        if getattr(self, "_pending_write_draining", False) and getattr(
            self, "_pending_write_scan_complete", False
        ):
            return 0, bool(
                await _settled_storage_call(self._store.pending_writes_exist)
            )
        keys = await _settled_storage_call(
            lambda: self._store.pending_write_keys(
                limit=limit, after=getattr(self, "_pending_write_cursor", None)
            )
        )
        self._pending_write_cursor = keys[-1] if keys else None
        self._pending_write_page_advanced = bool(keys)
        if not keys:
            self._pending_write_scan_complete = True
        reconciled = 0
        pending = len(keys) >= limit
        for key in keys:
            try:
                marker = await _settled_storage_call(
                    lambda key=key: self._store.read_pending_write(key)
                )
                if (
                    datetime.fromisoformat(marker["createdAt"]) + _PENDING_WRITE_SETTLE
                    > now
                ):
                    pending = True
                    continue
                target = marker["storageKey"]
                if not await self._repository.fence_storage_key(
                    storage_backend=self._store.backend, storage_key=target, wait=False
                ):
                    pending = True
                    continue
                if not await self._repository.has_live_storage_reference(
                    storage_backend=self._store.backend, storage_key=target
                ):
                    # Absent metadata after the writer fence is the rolled-back
                    # case. A sibling COMPLETE or PENDING row owns shared bytes.
                    await _settled_storage_call(
                        lambda target=target: self._store.delete(target)
                    )
                    if await _settled_storage_call(
                        lambda target=target: self._store.object_exists(target)
                    ):
                        pending = True
                        continue
                await _settled_storage_call(lambda key=key: self._store.delete(key))
                reconciled += 1
            except Exception:  # Preserve marker and continue bounded reconciliation.
                pending = True
                logger.warning(
                    "Pending artifact upload reconciliation unavailable key=%s",
                    key,
                    exc_info=True,
                )
            finally:
                # This method runs only under the standalone lifecycle owner.
                # Never accumulate key locks across candidates in opposite order.
                await self._repository.commit()
        pending = pending or bool(
            await _settled_storage_call(lambda: self._store.pending_writes_exist())
        )
        return reconciled, pending

    async def reconcile_deletion_intents(
        self,
        *,
        principal: str,
        limit: int = 500,
    ) -> int:
        """Converge persisted deletion intents after failures/restarts."""
        self._require_standalone_use()
        reconciled, _examined = await self._reconcile_deletion_intent_page(
            principal=principal, limit=limit
        )
        return reconciled

    async def _reconcile_deletion_intent_page(
        self,
        *,
        principal: str,
        limit: int,
        on_progress: Callable[[], None] | None = None,
    ) -> tuple[int, int]:
        """Reconcile one page of intents; return (reconciled, examined)."""
        reconciled = 0
        intents = await self._repository.list_pending_deletion_intents(limit=limit)
        for intent in intents:
            if on_progress is not None:
                on_progress()
            try:
                artifact = await self._repository.get_artifact(intent.artifact_id)
            except TemporalArtifactNotFoundError:
                await self._repository.clear_deletion_intent(intent.artifact_id)
                reconciled += 1
                continue
            if artifact.hard_deleted_at is None:
                # DB commit never landed: the tombstone is still missing, so
                # the artifact must not be reported as deleted. Keep the
                # intent for the next pass instead of clearing it.
                await self._repository.note_deletion_attempt(
                    artifact_id=artifact.artifact_id,
                    error="tombstone-missing: db commit never landed",
                )
                continue
            if await self._repository.has_live_storage_reference(
                storage_backend=artifact.storage_backend,
                storage_key=artifact.storage_key,
            ):
                # Another logical owner still references the bytes; only the
                # intent clears.
                await self._repository.clear_deletion_intent(artifact.artifact_id)
                reconciled += 1
                continue
            try:
                await self._delete_object_recoverably(
                    artifact=artifact, principal=principal
                )
            except TemporalArtifactStateError:
                continue
            await self._repository.clear_deletion_intent(artifact.artifact_id)
            reconciled += 1
        await self._finish_mutation()
        return reconciled, len(intents)

    async def hard_delete(
        self,
        *,
        artifact_id: str,
        principal: str,
    ) -> db_models.TemporalArtifact:
        self._require_standalone_use()
        artifact = await self._repository.get_artifact(artifact_id)
        await self._assert_mutation_access(artifact, principal=principal)
        # Storage identities are immutable. Lock the whole group before its
        # target row so another owner taking artifact IDs in order cannot
        # hold an earlier alias while this operation holds only the target.
        await self._repository.lock_storage_references(
            storage_backend=artifact.storage_backend,
            storage_key=artifact.storage_key,
        )
        artifact = await self._repository.get_artifact_for_update(artifact_id)
        await self._assert_mutation_access(artifact, principal=principal)
        if await self._repository.has_saved_definition_reference(artifact_id):
            raise TemporalArtifactStateError(
                f"SAVED_WORK_DELETE_BLOCKED: artifact {artifact_id} is retained by a saved schedule or Skill definition"
            )
        if artifact.hard_deleted_at is not None:
            return artifact
        if artifact.status is not db_models.TemporalArtifactStatus.DELETED:
            raise TemporalArtifactStateError(
                "artifact must be soft-deleted before hard delete"
            )

        # Recheck under the shared protocol: a use claim admitted just before
        # this lock must block physical deletion rather than race it.
        reference_now = datetime.now(UTC)
        if await self._repository.has_live_use_claim(
            artifact_id, now=reference_now
        ) or await self._repository.has_active_journal_reference(artifact_id):
            raise TemporalArtifactStateError(
                "SAVED_WORK_DELETE_BLOCKED: artifact "
                f"{artifact_id} has live recovery/use protection; refusing hard delete"
            )
        now = datetime.now(UTC)
        artifact.hard_deleted_at = now
        artifact.tombstoned_at = now
        await self._repository.flush()
        if not await self._repository.has_live_storage_reference(
            storage_backend=artifact.storage_backend,
            storage_key=artifact.storage_key,
        ):
            # Publish the tombstone + deletion intent before touching the
            # object store so a concurrent creation in another transaction
            # observes the pending deletion through
            # has_pending_deletion_for_storage_key and backs off instead of
            # attaching a phantom logical reference to bytes being removed
            # (#4017 impl-02). The intent is idempotent; the final clear
            # below converges the success path while failures keep the
            # intent for sweeper reconciliation.
            await self._repository.record_deletion_intent(
                artifact_id=artifact.artifact_id, principal=principal
            )
            await self._finish_mutation()
            # Re-acquire after the publish commit and recheck: a creator
            # that committed a new live reference just before our publish
            # must keep the bytes.
            artifact = await self._repository.get_artifact_for_update(artifact_id)
            if await self._repository.has_live_storage_reference(
                storage_backend=artifact.storage_backend,
                storage_key=artifact.storage_key,
            ):
                await self._repository.clear_deletion_intent(artifact.artifact_id)
                await self._finish_mutation()
                return artifact
            await self._delete_object_recoverably(
                artifact=artifact, principal=principal
            )
        await self._repository.clear_deletion_intent(artifact.artifact_id)
        await self._finish_mutation()
        logger.info(
            "Temporal artifact hard_delete principal=%s artifact_id=%s",
            principal,
            artifact.artifact_id,
        )
        return artifact

    async def _purge_tombstone_page(
        self,
        *,
        principal: str,
        now: datetime,
        limit: int,
        on_progress: Callable[[], None] | None = None,
    ) -> dict[str, int]:
        """Reclaim one page of tombstone metadata after confirmed deletion.

        A tombstone can commit before its object delete finishes, so purging
        requires no pending deletion intent and either another live row owning
        the shared bytes or the object store reporting the key absent. Bytes
        that are still present, or whose state is unknown, go back to
        deletion-intent reconciliation; the row stays until a later pass
        confirms the deletion. Rows and links are removed in one transaction,
        so a failed commit leaves every tombstone for the next pass.
        """
        backend = self._store.backend
        cutoff = now - self._lifecycle.purge_after
        candidates = await self._repository.list_purge_candidates(
            cutoff=cutoff, now=now, storage_backend=backend, limit=limit
        )
        counts = {"candidates": len(candidates), "purged": 0, "links": 0}
        counts["unconfirmed"] = counts["errors"] = 0
        eligible = await self._repository.filter_purge_eligible(
            [artifact_id for artifact_id, _key, _at in candidates],
            cutoff=cutoff,
            now=now,
            storage_backend=backend,
        )
        # Selection excludes withheld tombstones, so count those the page
        # walked past, including any protected since selection; a short page
        # walked to the cutoff.
        counts["protected"] = await self._repository.count_protected_tombstones(
            frontier=candidates[-1][2] if len(candidates) >= limit else cutoff,
            now=now,
            storage_backend=backend,
        )
        if not candidates:
            return counts
        rows = [(item, key) for item, key, _at in candidates if item in eligible]
        shared = await self._repository.storage_keys_with_live_reference(
            storage_backend=backend, storage_keys={key for _item, key in rows}
        )
        purge_ids: list[str] = []
        for artifact_id, storage_key in rows:
            if on_progress is not None:
                on_progress()
            if storage_key in shared:
                # Another live owner keeps the bytes; this reference is gone.
                purge_ids.append(artifact_id)
                continue
            try:
                present = await _run_in_storage_executor(
                    None, self._store.object_exists, storage_key
                )
                outcome, error = "unconfirmed", "purge-unconfirmed: object present"
            except Exception as exc:  # noqa: BLE001 - recorded on the intent
                present = True
                outcome, error = "errors", f"purge-check:{type(exc).__name__}:{exc}"
            if not present:
                purge_ids.append(artifact_id)
                continue
            await self._repository.record_deletion_intent(
                artifact_id=artifact_id, principal=principal
            )
            await self._repository.note_deletion_attempt(
                artifact_id=artifact_id, error=error
            )
            counts[outcome] += 1
        counts["purged"], counts["links"] = await self._repository.purge_artifacts(
            purge_ids
        )
        await self._finish_mutation()
        return counts

    async def seal_admitted_assessment_root(
        self, *, root_artifact_id: str, access: ArtifactAccessContext
    ) -> None:
        """Give an unsealed assessment root that ``access`` admitted backfill's seal.

        As in backfill, the seal runs under the producer execution the root's
        own link records, so a later occurrence in another workflow can admit
        it. The admitting execution gains no read of that producer's evidence.
        """
        from moonmind.workflows.skills.security_assessment import (
            seal_retained_assessment_root,
        )

        artifact, payload = await self.read(artifact_id=root_artifact_id, access=access)
        producer = next(
            (
                link.workflow_id
                for link in reversed(await self._repository.list_links(root_artifact_id))
                if link.link_type in _ASSESSMENT_ROOT_LINKS
            ),
            None,
        )
        if (
            not producer
            or (artifact.metadata_json or {}).get("producer") != _ASSESSMENT_PRODUCER
        ):
            raise TemporalArtifactStateError(
                "Retained assessment root has no recorded producer execution"
            )
        await seal_retained_assessment_root(
            self,
            artifact=artifact,
            payload=payload,
            access=ArtifactAccessContext.for_execution(producer),
        )

    def _reset_dependency_scan(self) -> None:
        self._saved_dependency_failures: set[str] = set()
        self._saved_dependency_cursor: str | None = None
        self._saved_dependency_scan_complete = False
        self._saved_dependency_retry_needed = False
        self._saved_dependency_page_advanced = False

    async def _backfill_retained_dependencies(
        self, *, now, limit, on_progress=None
    ) -> bool:
        """Migrate one bounded page before expiry, using original linked authority."""
        from copy import copy

        from moonmind.workflows.skills.security_assessment import (
            seal_retained_assessment_root,
        )
        from moonmind.workflows.temporal.saved_work_dependencies import (
            verify_saved_work_dependencies,
        )

        self._saved_dependency_page_advanced = False
        if self._saved_dependency_scan_complete:
            if getattr(self, "_pending_write_draining", False):
                return bool(self._saved_dependency_failures)
            self._reset_dependency_scan()

        candidates = await self._repository.list_unsealed_retained_roots(
            now=now,
            limit=limit,
            after=self._saved_dependency_cursor,
            excluding=self._saved_dependency_failures,
        )
        self._saved_dependency_page_advanced = bool(candidates)
        for root_id, _namespace, workflow_id, _original_run in candidates:
            self._saved_dependency_cursor = root_id
            if on_progress is not None:
                on_progress()
            # Keep original read/link authority. Neither a retention pointer
            # nor a current workflow run invents a grant to historical bytes.
            if workflow_id is None:
                self._saved_dependency_failures.add(root_id)
                logger.warning(
                    "Retained artifact dependency backfill has no recorded producer execution root=%s",
                    root_id,
                )
                continue
            access = ArtifactAccessContext.for_execution(workflow_id)
            participant = copy(self)
            participant._transaction_ownership = ArtifactTransactionOwnership.CALLER
            try:
                artifact, payload = await participant.read(
                    artifact_id=root_id, access=access
                )
                if (artifact.metadata_json or {}).get(
                    "producer"
                ) == _ASSESSMENT_PRODUCER:
                    await seal_retained_assessment_root(
                        participant,
                        artifact=artifact,
                        payload=payload,
                        access=access,
                    )
                else:
                    await verify_saved_work_dependencies(
                        participant,
                        artifact=artifact,
                        payload=payload,
                        access=access,
                    )
                await self._finish_mutation()
            except BaseException as primary:
                try:
                    await self._repository._session.rollback()
                except BaseException as cleanup:  # noqa: BLE001
                    primary.add_note(
                        f"Dependency backfill rollback failed: {type(cleanup).__name__}"
                    )
                    raise primary
                if not isinstance(primary, Exception):
                    raise
                self._saved_dependency_failures.add(root_id)
                # Temporary contention can hide required evidence with no
                # legacy run-link guard. Retry before expiring any such bytes.
                if isinstance(primary, TemporalArtifactUnavailableError):
                    self._saved_dependency_retry_needed = True
                logger.warning(
                    "Retained artifact dependency backfill unavailable root=%s",
                    root_id,
                    exc_info=True,
                )
        if candidates and await self._repository.has_unsealed_retained_roots(now=now):
            self._saved_dependency_scan_complete = False
            return True
        self._saved_dependency_scan_complete = True
        self._saved_dependency_cursor = None
        return bool(self._saved_dependency_failures)

    async def _resume_new_dependency_backfill(self, now: datetime) -> bool:
        # A late commit can sort *before* the last cursor. Failed or ownerless
        # roots already visited in this pass must not cause endless restarts.
        if not await self._repository.has_unsealed_retained_roots(
            now=now, excluding=self._saved_dependency_failures
        ):
            return False
        self._saved_dependency_cursor = None
        self._saved_dependency_scan_complete = False
        self._saved_dependency_page_advanced = True
        return True

    async def sweep_lifecycle(
        self,
        *,
        principal: str,
        run_id: str | None = None,
        now: datetime | None = None,
        limit: int = 500,
        on_progress: Callable[[], None] | None = None,
    ) -> LifecycleSweepSummary:
        """Bounded, paginated, idempotent, observable lifecycle sweep.

        ``on_progress`` runs before each candidate to report work within a page.
        """
        self._require_standalone_use()
        sweep_now = now or datetime.now(UTC)
        lifecycle_run_id = run_id or str(uuid4())
        page_size = max(1, int(limit))
        pending_saved_dependencies = await self._backfill_retained_dependencies(
            now=sweep_now, limit=page_size, on_progress=on_progress
        )
        if pending_saved_dependencies and self._saved_dependency_page_advanced:
            # Later pages may cite expired evidence without a dependency guard.
            # Visit them before expiry can make their seals unrecoverable. A
            # failed root advances the cursor, so it cannot stall cleanup forever.
            logger.info("Artifact expiry deferred while retained roots are backfilled")
            await self._finish_mutation()
            return LifecycleSweepSummary(
                run_id=lifecycle_run_id,
                expired_candidate_count=0,
                soft_deleted_count=0,
                hard_deleted_count=0,
                drained=False,
            )
        pruned = await self._repository.prune_expired_use_claims(now=sweep_now)
        expired = []
        if not self._saved_dependency_retry_needed:
            expired = await self._repository.list_expired_artifacts(
                now=sweep_now, limit=page_size
            )

        soft_deleted = 0
        skipped_in_use = 0
        for artifact in expired:
            if on_progress is not None:
                on_progress()
            artifact = await self._repository.get_artifact_for_update(
                artifact.artifact_id
            )
            if artifact.status is db_models.TemporalArtifactStatus.DELETED:
                artifact.last_lifecycle_run_id = lifecycle_run_id
                await self._finish_mutation()
                continue
            # Recheck protection at the sweep boundary: expiry eligibility
            # alone never removes content under a live claim or operator pin.
            if (
                await self._repository.has_live_use_claim(
                    artifact.artifact_id, now=sweep_now
                )
                or await self._repository.has_active_journal_reference(
                    artifact.artifact_id
                )
                or await self._repository.has_saved_definition_reference(
                    artifact.artifact_id
                )
            ):
                skipped_in_use += 1
                artifact.last_lifecycle_run_id = lifecycle_run_id
                await self._finish_mutation()
                continue
            if await self._repository.get_pin(artifact.artifact_id) is not None:
                skipped_in_use += 1
                artifact.last_lifecycle_run_id = lifecycle_run_id
                await self._finish_mutation()
                continue
            # An assessment can be published between selection and this lock,
            # before its evidence has any sealed dependency edge.
            if await self._resume_new_dependency_backfill(sweep_now):
                pending_saved_dependencies = True
                await self._finish_mutation()
                break
            artifact.status = db_models.TemporalArtifactStatus.DELETED
            artifact.deleted_at = sweep_now
            soft_deleted += 1
            artifact.last_lifecycle_run_id = lifecycle_run_id
            # Do not carry expiry-order locks into the next candidate: a
            # schedule admits several inputs in artifact-ID order.
            await self._finish_mutation()

        cutoff = sweep_now - self._lifecycle.hard_delete_after
        hard_candidates = await self._repository.list_deleted_for_hard_delete(
            cutoff=cutoff, limit=page_size
        )
        hard_deleted = 0
        for artifact in hard_candidates:
            if on_progress is not None:
                on_progress()
            await self._repository.lock_storage_references(
                storage_backend=artifact.storage_backend,
                storage_key=artifact.storage_key,
            )
            if (
                await self._repository.has_live_use_claim(
                    artifact.artifact_id, now=sweep_now
                )
                or await self._repository.has_active_journal_reference(
                    artifact.artifact_id
                )
                or await self._repository.has_saved_definition_reference(
                    artifact.artifact_id
                )
            ):
                skipped_in_use += 1
                artifact.last_lifecycle_run_id = lifecycle_run_id
                await self._finish_mutation()
                continue
            artifact.hard_deleted_at = sweep_now
            artifact.tombstoned_at = sweep_now
            artifact.last_lifecycle_run_id = lifecycle_run_id
            await self._repository.flush()
            if not await self._repository.has_live_storage_reference(
                storage_backend=artifact.storage_backend,
                storage_key=artifact.storage_key,
            ):
                # Publish the tombstone + deletion intent before touching
                # the object store (mirroring hard_delete): a crash after
                # this commit leaves a truthful tombstone and a persisted
                # intent for sweeper reconciliation instead of rolling back
                # to COMPLETE with missing bytes.
                await self._repository.record_deletion_intent(
                    artifact_id=artifact.artifact_id, principal=principal
                )
                await self._finish_mutation()
                # Re-acquire under row lock and recheck: a creator that
                # committed a new live reference just before our publish
                # must keep the bytes.
                artifact = await self._repository.get_artifact_for_update(
                    artifact.artifact_id
                )
                if await self._repository.has_live_storage_reference(
                    storage_backend=artifact.storage_backend,
                    storage_key=artifact.storage_key,
                ):
                    await self._repository.clear_deletion_intent(artifact.artifact_id)
                    await self._finish_mutation()
                    hard_deleted += 1
                    continue
                try:
                    await self._delete_object_recoverably(
                        artifact=artifact, principal=principal
                    )
                except TemporalArtifactStateError:
                    # Intent persisted; reconciliation converges later. The
                    # tombstone row stays truthful about the pending delete.
                    await self._finish_mutation()
                    continue
                await self._repository.clear_deletion_intent(artifact.artifact_id)
                await self._finish_mutation()
            hard_deleted += 1
            # Shared-live and protected outcomes must release their alias
            # group too; no later candidate may reverse that lock order.
            await self._finish_mutation()

        upload_reconciled, pending_uploads = await self._reconcile_pending_writes(
            now=sweep_now, limit=page_size
        )
        reconciled, intent_count = await self._reconcile_deletion_intent_page(
            principal=principal, limit=page_size, on_progress=on_progress
        )
        purge = await self._purge_tombstone_page(
            principal=principal,
            now=sweep_now,
            limit=page_size,
            on_progress=on_progress,
        )
        # A short intent page can still contain failed or uncommitted deletes.
        # Only report drainage after reconciliation leaves no pending intent.
        pending_intents = await self._repository.list_pending_deletion_intents(limit=1)
        short_page = all(
            count < page_size
            for count in (
                len(expired),
                len(hard_candidates),
                intent_count,
                purge["candidates"],
            )
        )
        # Full pages already report backlog. Probe at the end of the scan,
        # even when fresh uploads prevent a drained result.
        if short_page and not (pending_uploads and self._pending_write_page_advanced):
            pending_saved_dependencies = await self._resume_new_dependency_backfill(
                sweep_now
            )
            if not pending_saved_dependencies and self._saved_dependency_failures:
                pending_saved_dependencies = (
                    await self._repository.has_unsealed_retained_roots(now=sweep_now)
                )
        await self._finish_mutation()
        logger.info(
            "Temporal artifact sweep_lifecycle principal=%s run_id=%s "
            "soft_deleted=%s hard_deleted=%s reconciled=%s purge_candidates=%s "
            "purged=%s purged_links=%s purge_protected=%s purge_unconfirmed=%s "
            "purge_errors=%s",
            principal,
            lifecycle_run_id,
            soft_deleted,
            hard_deleted,
            reconciled,
            purge["candidates"],
            purge["purged"],
            purge["links"],
            purge["protected"],
            purge["unconfirmed"],
            purge["errors"],
        )
        return LifecycleSweepSummary(
            run_id=lifecycle_run_id,
            expired_candidate_count=len(expired),
            soft_deleted_count=soft_deleted,
            hard_deleted_count=hard_deleted,
            skipped_in_use_count=skipped_in_use,
            reconciled_deletion_count=reconciled + upload_reconciled,
            pruned_claim_count=pruned,
            hard_delete_candidate_count=len(hard_candidates),
            drained=not pending_intents
            and not pending_uploads
            and not pending_saved_dependencies
            and not self._saved_dependency_retry_needed
            and short_page,
            purge_candidate_count=purge["candidates"],
            purged_count=purge["purged"],
            purged_link_count=purge["links"],
            purge_protected_count=purge["protected"],
            purge_unconfirmed_count=purge["unconfirmed"],
            purge_error_count=purge["errors"],
        )

    async def drain_lifecycle(
        self,
        *,
        principal: str,
        time_budget: timedelta,
        run_id: str | None = None,
        now: datetime | None = None,
        limit: int = 500,
        on_page: Callable[[LifecycleSweepSummary], None] | None = None,
        on_progress: Callable[[], None] | None = None,
    ) -> LifecycleSweepSummary:
        """Repeat bounded sweep pages until drained or the budget is spent.

        A single page per hourly pass could not keep pace with artifact
        creation, so expired blobs accumulated until the object store filled.
        Pages repeat while backlog remains and the last page made progress;
        a page whose candidates are all protected or stalled stops the pass
        instead of spinning on them. Remaining work resumes in the next pass.
        """
        lifecycle_run_id = run_id or str(uuid4())
        deadline = time.monotonic() + max(0.0, time_budget.total_seconds())
        pages: list[LifecycleSweepSummary] = []
        self._pending_write_draining = True
        self._pending_write_scan_complete = False
        self._reset_dependency_scan()
        try:
            while True:
                page = await self.sweep_lifecycle(
                    principal=principal,
                    run_id=lifecycle_run_id,
                    now=now,
                    limit=limit,
                    on_progress=on_progress,
                )
                pages.append(page)
                if on_page is not None:
                    on_page(page)
                # Store errors are not progress: an outage hands at most one page
                # of tombstones to reconciliation per pass.
                progressed = (
                    page.soft_deleted_count
                    + page.hard_deleted_count
                    + page.reconciled_deletion_count
                    + page.purged_count
                    + page.purge_unconfirmed_count
                    > 0
                )
                progressed = progressed or getattr(
                    self, "_pending_write_page_advanced", False
                )
                progressed = progressed or self._saved_dependency_page_advanced
                if page.drained or not progressed or time.monotonic() >= deadline:
                    break
            return LifecycleSweepSummary(
                run_id=lifecycle_run_id,
                expired_candidate_count=sum(p.expired_candidate_count for p in pages),
                soft_deleted_count=sum(p.soft_deleted_count for p in pages),
                hard_deleted_count=sum(p.hard_deleted_count for p in pages),
                skipped_in_use_count=sum(p.skipped_in_use_count for p in pages),
                reconciled_deletion_count=sum(
                    p.reconciled_deletion_count for p in pages
                ),
                pruned_claim_count=sum(p.pruned_claim_count for p in pages),
                hard_delete_candidate_count=sum(
                    p.hard_delete_candidate_count for p in pages
                ),
                pages=len(pages),
                drained=pages[-1].drained,
                purge_candidate_count=sum(p.purge_candidate_count for p in pages),
                purged_count=sum(p.purged_count for p in pages),
                purged_link_count=sum(p.purged_link_count for p in pages),
                # Every page recounts the same withheld rows; the last is current.
                purge_protected_count=pages[-1].purge_protected_count,
                purge_unconfirmed_count=sum(p.purge_unconfirmed_count for p in pages),
                purge_error_count=sum(p.purge_error_count for p in pages),
            )
        finally:
            self._pending_write_draining = False

    async def compute_preview(
        self,
        *,
        artifact_id: str,
        access: ArtifactAccessContext,
        policy: str | None = None,
    ) -> ArtifactRef:
        """Serve a safe preview separately from raw restore (#4017 impl-06).

        Preview generation requires the same owner/admitted/linked
        authorization as a raw read: a bare service principal cannot mint a
        preview of another owner's quarantined bytes. The returned preview
        artifact carries its own redacted bytes; raw bytes never flow to an
        unauthorized caller through this path. Quarantined artifacts are
        readable here through a trusted internal bypass so a safe preview
        can still be generated while direct raw surfaces stay blocked.
        """
        access = ArtifactAccessContext.require(access)
        principal = access.principal
        admitted_principal = access.execution_principal
        artifact = await self._repository.get_artifact(artifact_id)
        await self._assert_artifact_read_access(artifact, access=access)
        if self._is_quarantined(artifact):
            # Trusted preview path: quarantined bytes are never served raw,
            # but an authorized caller may still derive a safe preview.
            # The raw-access gate stays enforced for non-quarantined content.
            pass
        else:
            await self._assert_artifact_raw_access(artifact, access=access)
        if artifact.status is not db_models.TemporalArtifactStatus.COMPLETE:
            raise TemporalArtifactStateError("artifact is not readable")
        await self._validate_retained_availability(artifact)
        async with self._bounded_consumer_use(
            artifact_id=artifact.artifact_id,
            principal=principal,
            admitted_principal=admitted_principal,
            ttl_seconds=3600,
        ):
            payload = await self._read_storage_bytes(artifact, operation="compute_preview")
        await self._create_preview_if_required(
            artifact=artifact,
            principal=principal,
            payload=payload,
            policy=policy or "manual",
        )
        preview_id = (artifact.metadata_json or {}).get("preview_artifact_id")
        if not preview_id:
            raise TemporalArtifactStateError("preview artifact is unavailable")
        preview = await self._repository.get_artifact(str(preview_id))
        return build_artifact_ref(preview)

    async def write_integration_result_artifact(
        self,
        *,
        principal: str,
        execution: ExecutionRef,
        integration_name: str,
        correlation_id: str,
        payload: dict[str, Any] | bytes,
        content_type: str = "application/json",
        metadata_json: dict[str, Any] | None = None,
    ) -> ArtifactRef:
        """Persist one integration result envelope using standard output retention."""

        encoded = (
            payload
            if isinstance(payload, bytes)
            else json.dumps(payload, sort_keys=True).encode("utf-8")
        )
        metadata = {
            "integration_name": integration_name,
            "correlation_id": correlation_id,
            "artifact_kind": "integration_result",
        }
        metadata.update(metadata_json or {})
        artifact, _upload = await self.create(
            principal=principal,
            content_type=content_type,
            size_bytes=len(encoded),
            link=ExecutionRef(
                namespace=execution.namespace,
                workflow_id=execution.workflow_id,
                run_id=execution.run_id,
                link_type="output.primary",
                label=execution.label or f"{integration_name}:result",
            ),
            metadata_json=metadata,
            redaction_level=db_models.TemporalArtifactRedactionLevel.RESTRICTED,
        )
        artifact = await self.write_complete(
            artifact_id=artifact.artifact_id,
            principal=principal,
            payload=encoded,
            content_type=content_type,
        )
        return build_artifact_ref(artifact)

    async def write_integration_failure_artifact(
        self,
        *,
        principal: str,
        execution: ExecutionRef,
        integration_name: str,
        correlation_id: str,
        external_operation_id: str,
        normalized_status: str,
        provider_status: str | None,
        summary: str,
        diagnostics: dict[str, Any] | None = None,
    ) -> ArtifactRef:
        """Persist a compact provider failure summary with restricted preview semantics."""

        payload = {
            "integrationName": integration_name,
            "correlationId": correlation_id,
            "externalOperationId": external_operation_id,
            "normalizedStatus": normalized_status,
            "providerStatus": provider_status,
            "summary": summary,
            "diagnostics": diagnostics or {},
        }
        return await self.write_integration_result_artifact(
            principal=principal,
            execution=ExecutionRef(
                namespace=execution.namespace,
                workflow_id=execution.workflow_id,
                run_id=execution.run_id,
                link_type="output.summary",
                label=execution.label or f"{integration_name}:failure",
            ),
            integration_name=integration_name,
            correlation_id=correlation_id,
            payload=payload,
            metadata_json={"artifact_kind": "integration_failure"},
        )

    async def publish_report_bundle(
        self,
        *,
        principal: str,
        namespace: str,
        workflow_id: str,
        run_id: str,
        report_type: str,
        report_scope: str,
        primary: Mapping[str, Any] | None = None,
        summary: Mapping[str, Any] | None = None,
        structured: Mapping[str, Any] | None = None,
        evidence: Iterable[Mapping[str, Any]] = (),
        sensitivity: str | None = None,
        counts: Mapping[str, Any] | None = None,
        step_id: str | None = None,
        attempt: int | None = None,
        scope: str | None = None,
    ) -> dict[str, Any]:
        """Publish an MM-461 compact artifact-backed report bundle."""

        from moonmind.workflows.temporal.report_artifacts import (
            build_report_bundle_result,
        )

        normalized_report_scope = str(report_scope or "").strip().lower()
        evidence_components = tuple(evidence or ())
        if normalized_report_scope == "final":
            if primary is None:
                raise TemporalArtifactValidationError(
                    "final report bundles require a primary report"
                )
            extra_final_markers = sum(
                1
                for component in (
                    tuple(item for item in (summary, structured) if item is not None)
                    + evidence_components
                )
                if bool((component.get("metadata") or {}).get("is_final_report"))
            )
            if extra_final_markers:
                raise TemporalArtifactValidationError(
                    "final report bundles must identify exactly one final report"
                )

        common_metadata: dict[str, Any] = {
            "report_type": str(report_type),
            "report_scope": normalized_report_scope or str(report_scope),
        }
        if sensitivity is not None:
            common_metadata["sensitivity"] = str(sensitivity)
        if counts is not None:
            common_metadata["counts"] = dict(counts)
        if step_id is not None:
            common_metadata["step_id"] = str(step_id)
        if attempt is not None:
            common_metadata["attempt"] = int(attempt)
        if scope is not None:
            common_metadata["scope"] = str(scope)

        primary_ref = None
        summary_ref = None
        structured_ref = None
        evidence_refs: list[dict[str, Any]] = []

        if primary is not None:
            metadata = dict(common_metadata)
            metadata.update(dict(primary.get("metadata") or {}))
            if normalized_report_scope == "final":
                metadata["is_final_report"] = True
                metadata["report_scope"] = "final"
            primary_ref = await self._publish_report_bundle_component(
                principal=principal,
                namespace=namespace,
                workflow_id=workflow_id,
                run_id=run_id,
                link_type="report.primary",
                component=primary,
                metadata=metadata,
            )
        if summary is not None:
            summary_ref = await self._publish_report_bundle_component(
                principal=principal,
                namespace=namespace,
                workflow_id=workflow_id,
                run_id=run_id,
                link_type="report.summary",
                component=summary,
                metadata={
                    **common_metadata,
                    **dict(summary.get("metadata") or {}),
                },
            )
        if structured is not None:
            structured_ref = await self._publish_report_bundle_component(
                principal=principal,
                namespace=namespace,
                workflow_id=workflow_id,
                run_id=run_id,
                link_type="report.structured",
                component=structured,
                metadata={
                    **common_metadata,
                    **dict(structured.get("metadata") or {}),
                },
            )
        for component in evidence_components:
            evidence_refs.append(
                await self._publish_report_bundle_component(
                    principal=principal,
                    namespace=namespace,
                    workflow_id=workflow_id,
                    run_id=run_id,
                    link_type="report.evidence",
                    component=component,
                    metadata={
                        **common_metadata,
                        **dict(component.get("metadata") or {}),
                    },
                )
            )

        return build_report_bundle_result(
            primary_report_ref=primary_ref,
            summary_ref=summary_ref,
            structured_ref=structured_ref,
            evidence_refs=evidence_refs,
            report_type=report_type,
            report_scope=normalized_report_scope or str(report_scope),
            sensitivity=sensitivity,
            counts=counts,
        )

    async def _publish_report_bundle_component(
        self,
        *,
        principal: str,
        namespace: str,
        workflow_id: str,
        run_id: str,
        link_type: str,
        component: Mapping[str, Any],
        metadata: Mapping[str, Any],
    ) -> dict[str, Any]:
        payload = component.get("payload")
        if payload is None:
            raise TemporalArtifactValidationError("report component payload is required")
        if isinstance(payload, str):
            encoded = payload.encode("utf-8")
        elif isinstance(payload, bytes):
            encoded = payload
        elif isinstance(payload, Mapping | list):
            try:
                encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise TemporalArtifactValidationError(
                    "report component payload must be bytes, text, or JSON-serializable"
                ) from exc
        else:
            encoded = bytes(payload)

        content_type = component.get("content_type") or "application/octet-stream"
        if metadata.get("report_type") == "optional_quality_review":
            # An interrupted save may have committed any prefix of the bundle.
            # Reconcile each complete part before repeating a write; retained
            # observations and metadata, rather than a new attempt, identify it.
            digest = hashlib.sha256(encoded).hexdigest()
            for saved in await self.list_for_execution(
                namespace=namespace,
                workflow_id=workflow_id,
                run_id=run_id,
                link_type=link_type,
                access=ArtifactAccessContext.for_service(principal),
            ):
                if (
                    saved.status == db_models.TemporalArtifactStatus.COMPLETE
                    and saved.sha256 == digest
                    and saved.content_type == str(content_type)
                    and {
                        key: value
                        for key, value in (saved.metadata_json or {}).items()
                        if key != "preview_artifact_id"
                    }
                    == dict(metadata)
                ):
                    ref = build_artifact_ref(saved)
                    return {
                        "artifact_ref_v": ref.artifact_ref_v,
                        "artifact_id": ref.artifact_id,
                    }
        artifact, _upload = await self.create(
            principal=principal,
            content_type=str(content_type),
            size_bytes=len(encoded),
            link=ExecutionRef(
                namespace=namespace,
                workflow_id=workflow_id,
                run_id=run_id,
                link_type=link_type,
                label=component.get("label"),
            ),
            metadata_json=dict(metadata),
            redaction_level=db_models.TemporalArtifactRedactionLevel.RESTRICTED,
        )
        completed = await self.write_complete(
            artifact_id=artifact.artifact_id,
            principal=principal,
            payload=encoded,
            content_type=str(content_type),
        )
        ref = build_artifact_ref(completed)
        return {"artifact_ref_v": ref.artifact_ref_v, "artifact_id": ref.artifact_id}


SAVED_WORK_PUBLICATION_RESULT_NAME = "saved-work-publication-result.json"
SAVED_WORK_PUBLICATION_DECISION_NAME = "saved-work-publication-decision.json"
SAVED_WORK_PUBLICATION_DECISION_SCHEMA_VERSION = "saved-work-publication-decision-v1"
# Not a ``result`` link: a decision is pre-effect evidence, not saved output.
_SAVED_WORK_PUBLICATION_DECISION_LINK = "publication.decision"


def _publication_key_hash(operation_key: str) -> str:
    return hashlib.sha256(operation_key.encode()).hexdigest()


async def _persist_publication_record(
    service: TemporalArtifactService,
    *,
    name: str,
    link_type: str,
    payload: dict[str, Any],
    workflow_id: str,
    run_id: str,
    operation_key: str,
    producer: str,
    labels: list[str],
    identity: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Write one publication record per run and identity, idempotently."""
    principal = f"workflow:{workflow_id}"
    match = {
        "name": name,
        "idempotencyKeyHash": _publication_key_hash(operation_key),
        **(identity or {}),
    }
    for artifact in await service.list_for_execution(
        namespace=service._default_namespace,
        workflow_id=workflow_id,
        run_id=run_id,
        link_type=link_type,
        access=ArtifactAccessContext.for_execution(workflow_id),
    ):
        metadata = dict(artifact.metadata_json or {})
        if artifact.status is db_models.TemporalArtifactStatus.COMPLETE and all(
            metadata.get(key) == value for key, value in match.items()
        ):
            return {
                **payload,
                "resultArtifactRef": asdict(build_artifact_ref(artifact)),
            }
    encoded = (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode()
    artifact, _upload = await service.create(
        principal=principal,
        content_type="application/json",
        size_bytes=len(encoded),
        link=ExecutionRef(
            namespace=service._default_namespace,
            workflow_id=workflow_id,
            run_id=run_id,
            link_type=link_type,
        ),
        metadata_json={**match, "producer": producer, "labels": labels},
    )
    completed = await service.write_complete(
        artifact_id=artifact.artifact_id,
        principal=principal,
        payload=encoded,
        content_type="application/json",
    )
    return {
        **payload,
        "resultArtifactRef": asdict(build_artifact_ref(completed)),
    }


async def persist_saved_work_publication_decision(
    service: TemporalArtifactService,
    *,
    workflow_id: str,
    run_id: str,
    operation_key: str,
    decision: Mapping[str, Any],
) -> None:
    """Durably record one run's admitted decision and candidate before any effect.

    A later run of the same operation reuses it even when this run ends before
    its terminal result, for example when terminated after its push (#4018).
    """
    await _persist_publication_record(
        service,
        name=SAVED_WORK_PUBLICATION_DECISION_NAME,
        link_type=_SAVED_WORK_PUBLICATION_DECISION_LINK,
        payload={
            **decision,
            "schemaVersion": SAVED_WORK_PUBLICATION_DECISION_SCHEMA_VERSION,
            "destinationWorkflowId": workflow_id,
            "destinationRunId": run_id,
            "publicationIdempotencyKey": operation_key,
        },
        workflow_id=workflow_id,
        run_id=run_id,
        operation_key=operation_key,
        producer="activity:publication_recovery.saved_work_prepare",
        labels=["publication-recovery", "decision"],
        identity={"decisionDigest": str(decision.get("decisionDigest") or "")},
    )


async def find_saved_work_publication_decisions(
    service: TemporalArtifactService, *, workflow_id: str, operation_key: str
) -> list[dict[str, Any]]:
    """Return every persisted decision of one operation, newest first.

    Decisions are linked per run, so a later run of the same workflow id reads
    the earlier runs' decisions; the caller reuses the newest one that is
    exactly its own request under the current authority (#4018).
    """
    key_hash = _publication_key_hash(operation_key)
    decisions: list[dict[str, Any]] = []
    for artifact in await service._repository.list_for_workflow(
        namespace=service._default_namespace,
        workflow_id=workflow_id,
        link_type=_SAVED_WORK_PUBLICATION_DECISION_LINK,
    ):
        metadata = dict(artifact.metadata_json or {})
        if (
            metadata.get("name") != SAVED_WORK_PUBLICATION_DECISION_NAME
            or metadata.get("idempotencyKeyHash") != key_hash
            or artifact.status is not db_models.TemporalArtifactStatus.COMPLETE
        ):
            continue
        try:
            _artifact, payload = await service.read(
                artifact_id=artifact.artifact_id,
                access=ArtifactAccessContext.for_execution(workflow_id),
            )
            record = json.loads(payload)
        except (TemporalArtifactUnavailableError, TemporalArtifactStorageAccessError):
            # An unreadable prior decision is not evidence that no effect ran.
            raise
        except (TemporalArtifactError, ValueError) as exc:
            # An unreadable record proves no decision; a fresh admission is
            # still guarded by the push lease against overwriting its effect.
            logger.warning(
                "saved_work_publication_record_unreadable artifact_id=%s error=%s",
                artifact.artifact_id,
                type(exc).__name__,
            )
            continue
        if (
            isinstance(record, dict)
            and record.get("schemaVersion")
            == SAVED_WORK_PUBLICATION_DECISION_SCHEMA_VERSION
            and record.get("publicationIdempotencyKey") == operation_key
            and record.get("admission")
            and (record.get("candidate") or {}).get("headSha")
        ):
            decisions.append(record)
    return decisions


class TemporalArtifactActivities:
    """Activity-friendly facade used by Temporal workflow/activity code."""

    def __init__(self, service: TemporalArtifactService) -> None:
        self._service = service

    async def artifact_review_set_refs(self, _request: Mapping[str, Any] | None = None) -> list[str]:
        """Read only completed review sets linked to the Activity's own run."""
        from temporalio import activity
        from moonmind.workflows.review_sets import REVIEW_SET_LINK

        info = activity.info()
        rows = await self._service.list_for_execution(
            namespace=info.workflow_namespace,
            workflow_id=info.workflow_id,
            run_id=info.workflow_run_id,
            link_type=REVIEW_SET_LINK,
            access=ArtifactAccessContext.for_activity(),
        )
        return [
            row.artifact_id for row in rows
            if row.status is db_models.TemporalArtifactStatus.COMPLETE
            and (row.metadata_json or {}).get("reviewSubmissionId")
        ]

    async def publication_recovery_persist_result(
        self, request: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Persist compact terminal evidence without changing source semantics."""
        if not isinstance(request, Mapping):
            raise TemporalArtifactValidationError(
                "publication_recovery.persist_result requires an object"
            )
        from moonmind.workflows.temporal.publication_recovery import (
            SAVED_WORK_PUBLICATION_SCHEMA_VERSION,
        )

        contract = request.get("contract")
        if (
            isinstance(contract, Mapping)
            and contract.get("schemaVersion") == SAVED_WORK_PUBLICATION_SCHEMA_VERSION
        ):
            return await self._persist_saved_work_publication_result(request)
        verified = request.get("verifiedEvidence")
        reconciliation = request.get("reconciliation")
        operation_key = str(request.get("idempotencyKey") or "").strip()
        workflow_id = str(request.get("destinationWorkflowId") or "").strip()
        run_id = str(request.get("destinationRunId") or "").strip()
        if (
            not isinstance(contract, Mapping)
            or not isinstance(verified, Mapping)
            or not isinstance(reconciliation, Mapping)
            or not operation_key
            or not workflow_id
            or not run_id
        ):
            raise TemporalArtifactValidationError(
                "contract, verifiedEvidence, reconciliation, idempotencyKey, "
                "destinationWorkflowId, and destinationRunId are required"
            )
        from moonmind.workflows.temporal.publication_recovery import (
            PublicationRecoveryEvidence,
        )

        evidence = PublicationRecoveryEvidence.model_validate(verified)
        if (
            evidence.destination_workflow_id != workflow_id
            or evidence.publication_idempotency_key != operation_key
            or evidence.source_workflow_id != contract.get("sourceWorkflowId")
            or evidence.source_run_id != contract.get("sourceRunId")
        ):
            raise TemporalArtifactValidationError(
                "verified publication evidence lineage does not match persistence request"
            )
        payload = {
            "schemaVersion": "publication-recovery-result-v1",
            "sourceWorkflowId": contract.get("sourceWorkflowId"),
            "sourceRunId": contract.get("sourceRunId"),
            "sourceSemanticOutcome": contract.get("sourceSemanticOutcome"),
            "semanticContext": (contract.get("target") or {}).get("semanticContext"),
            "reconciliation": dict(reconciliation),
            "publication": dict(request.get("publication") or {}),
            "verifiedEvidence": evidence.model_dump(
                by_alias=True, mode="json", exclude_none=True
            ),
            "destinationWorkflowId": workflow_id,
            "destinationRunId": run_id,
        }
        return await self._persist_publication_result_artifact(
            name="publication-recovery-result.json",
            payload=payload,
            workflow_id=workflow_id,
            run_id=run_id,
            operation_key=operation_key,
        )

    async def _persist_saved_work_publication_result(
        self, request: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Persist one saved-work publication record with separate effects."""
        from moonmind.workflows.temporal.publication_recovery import (
            SavedWorkPublicationResult,
        )

        contract = dict(request.get("contract") or {})
        operation_key = str(request.get("idempotencyKey") or "").strip()
        workflow_id = str(request.get("destinationWorkflowId") or "").strip()
        run_id = str(request.get("destinationRunId") or "").strip()
        try:
            result = SavedWorkPublicationResult.model_validate(
                request.get("savedWorkResult") or {}
            )
        except ValueError as exc:
            raise TemporalArtifactValidationError(
                f"saved-work publication result is invalid: {exc}"
            ) from exc
        if (
            not operation_key
            or result.destination_workflow_id != workflow_id
            or result.destination_run_id != run_id
            or result.publication_idempotency_key != operation_key
            or operation_key != contract.get("publicationIdempotencyKey")
            or result.source_workflow_id != contract.get("sourceWorkflowId")
            or result.source_run_id != contract.get("sourceRunId")
            or result.saved_work_digest != contract.get("savedWorkDigest")
        ):
            raise TemporalArtifactValidationError(
                "saved-work publication result lineage does not match persistence request"
            )
        return await self._persist_publication_result_artifact(
            name=SAVED_WORK_PUBLICATION_RESULT_NAME,
            payload=result.model_dump(by_alias=True, mode="json", exclude_none=True),
            workflow_id=workflow_id,
            run_id=run_id,
            operation_key=operation_key,
        )

    async def _persist_publication_result_artifact(
        self,
        *,
        name: str,
        payload: dict[str, Any],
        workflow_id: str,
        run_id: str,
        operation_key: str,
    ) -> dict[str, Any]:
        return await self._service.persist_publication_record(
            name=name,
            link_type="result",
            payload=payload,
            workflow_id=workflow_id,
            run_id=run_id,
            operation_key=operation_key,
            producer="activity:publication_recovery.persist_result",
            labels=["publication-recovery", "terminal"],
        )

    async def pr_resolver_write_terminal_result(
        self, request: Mapping[str, Any] | None = None
    ) -> dict[str, str]:
        """Publish resolver terminal and auto-publish evidence in one activity."""

        if not isinstance(request, Mapping):
            raise TemporalArtifactValidationError(
                "pr_resolver.write_terminal_result requires an object"
            )
        principal = str(request.get("principal") or "").strip()
        terminal = request.get("terminalResult")
        idempotency_key = str(request.get("idempotencyKey") or "").strip()
        execution = request.get("executionRef")
        if not principal or not isinstance(terminal, Mapping) or not idempotency_key:
            raise TemporalArtifactValidationError(
                "principal, terminalResult, and idempotencyKey are required"
            )
        execution = execution if isinstance(execution, Mapping) else {}
        namespace = str(execution.get("namespace") or self._service._default_namespace)
        workflow_id = str(execution.get("workflow_id") or "").strip()
        run_id = str(execution.get("run_id") or "").strip()

        async def existing_ref(*, name: str, link_type: str) -> str | None:
            if not workflow_id or not run_id:
                return None
            artifacts = await self._service.list_for_execution(
                namespace=namespace,
                workflow_id=workflow_id,
                run_id=run_id,
                link_type=link_type,
                access=ArtifactAccessContext.for_activity(),
            )
            for artifact in artifacts:
                metadata = dict(artifact.metadata_json or {})
                if (
                    metadata.get("idempotencyKey") == idempotency_key
                    and metadata.get("name") == name
                    and artifact.status is db_models.TemporalArtifactStatus.COMPLETE
                ):
                    return artifact.artifact_id
            return None

        async def write_json(
            *, name: str, payload: Mapping[str, Any], link_type: str
        ) -> str:
            prior = await existing_ref(name=name, link_type=link_type)
            if prior:
                return prior
            encoded = (json.dumps(dict(payload), sort_keys=True, indent=2) + "\n").encode(
                "utf-8"
            )
            link = None
            if workflow_id and run_id:
                link = ExecutionRef(
                    namespace=namespace,
                    workflow_id=workflow_id,
                    run_id=run_id,
                    link_type=link_type,
                )
            artifact, _upload = await self._service.create(
                principal=principal,
                content_type="application/json",
                size_bytes=len(encoded),
                link=link,
                metadata_json={
                    "name": name,
                    "producer": "activity:pr_resolver.write_terminal_result",
                    "labels": ["pr-resolver", "terminal"],
                    "idempotencyKey": idempotency_key,
                },
            )
            completed = await self._service.write_complete(
                artifact_id=artifact.artifact_id,
                principal=principal,
                payload=encoded,
                content_type="application/json",
            )
            return build_artifact_ref(completed).artifact_id

        status = str(terminal.get("status") or "failed")
        publish_payload = {
            "schemaVersion": "moonmind.publish.auto.v1",
            "mode": "auto",
            "owner": "agent",
            "skillId": "pr-resolver",
            "executionRef": terminal.get("executionRef") or idempotency_key,
            "status": "verified"
            if status in {"merged", "already_merged"}
            else "blocked",
            "action": "merge"
            if status in {"merged", "already_merged"}
            else "none",
            "repository": terminal.get("repository"),
            "branch": terminal.get("headBranch")
            or f"pull-request/{terminal.get('prNumber') or 'unknown'}",
            "localHead": terminal.get("verifiedHeadSha"),
            "remoteBranchHead": terminal.get("verifiedHeadSha"),
            "remoteVerified": status in {"merged", "already_merged"},
            "pushed": False,
            "merged": status in {"merged", "already_merged"},
            "prUrl": terminal.get("prUrl"),
            "blockedReason": None if status in {"merged", "already_merged"} else terminal.get("reasonCode"),
            "verificationCommands": ["pr_resolver.verify_merged"],
            "idempotencyKey": idempotency_key,
        }
        publish_ref = await write_json(
            name="artifacts/publish_result.json",
            payload=publish_payload,
            link_type="pr_resolver.publish_evidence",
        )
        terminal_payload = dict(terminal)
        terminal_payload["publishEvidenceRef"] = publish_ref
        result_ref = await write_json(
            name="var/pr_resolver/result.json",
            payload=terminal_payload,
            link_type="pr_resolver.terminal_result",
        )
        return {"resultRef": result_ref, "publishEvidenceRef": publish_ref}

    @staticmethod
    def _normalize_activity_artifact_id(
        artifact_ref: ArtifactRef | Mapping[str, Any] | str,
    ) -> str:
        from moonmind.schemas.temporal_artifact_models import ArtifactRefModel

        if isinstance(artifact_ref, (ArtifactRef, ArtifactRefModel)):
            return artifact_ref.artifact_id
        if isinstance(artifact_ref, Mapping):
            raw_artifact_id = artifact_ref.get("artifact_id") or artifact_ref.get(
                "artifactId"
            )
            normalized = str(raw_artifact_id or "").strip()
            if not normalized:
                raise TemporalArtifactValidationError(
                    "artifact_ref.artifact_id is required"
                )
            return normalized
        normalized = str(artifact_ref or "").strip()
        if not normalized:
            raise TemporalArtifactValidationError("artifact_ref is required")
        return normalized

    async def artifact_create(
        self, *, principal: str, **kwargs: Any
    ) -> tuple[ArtifactRef, ArtifactUploadDescriptor]:
        normalized_kwargs = dict(kwargs)
        legacy_name = str(normalized_kwargs.pop("name", "") or "").strip()
        if legacy_name:
            metadata_json = normalized_kwargs.get("metadata_json")
            if isinstance(metadata_json, Mapping):
                metadata = dict(metadata_json)
            else:
                metadata = {}
            metadata.setdefault("name", legacy_name)
            normalized_kwargs["metadata_json"] = metadata
        artifact, upload = await self._service.create_for_activity(
            principal=principal, **normalized_kwargs
        )
        return build_artifact_ref(artifact), upload

    async def artifact_read(
        self,
        request: "ArtifactReadInput | Mapping[str, Any] | None" = None,
    ) -> bytes:
        # Retained histories may contain a principal field. It is decoded as
        # an ignored extra, never as authority; new callers send only the ref.
        from pydantic import ValidationError

        from moonmind.schemas.temporal_activity_models import ArtifactReadInput

        try:
            model = ArtifactReadInput.model_validate(request)
        except ValidationError as exc:
            raise TemporalArtifactValidationError(
                "artifact.read requires a valid artifact_ref"
            ) from exc
        _artifact, payload = await self._service.read(
            artifact_id=self._normalize_activity_artifact_id(model.artifact_ref),
            access=ArtifactAccessContext.for_activity(),
        )
        return payload

    async def artifact_write_complete(
        self,
        request: "ArtifactWriteCompleteInput | Mapping[str, Any] | None" = None,
    ) -> ArtifactRef:
        from moonmind.schemas.temporal_activity_models import ArtifactWriteCompleteInput
        try:
            from pydantic import ValidationError
        except ImportError:
            ValidationError = Exception

        model = None
        artifact_id = None
        payload = None
        principal = None
        content_type = None

        if request is not None and isinstance(request, ArtifactWriteCompleteInput):
            # Model fast path
            model = request
        elif isinstance(request, Mapping):
            try:
                # Validate legacy dictionary through the new model
                model = ArtifactWriteCompleteInput.model_validate(request)
            except ValidationError as e:
                logger.warning(
                    "Failed to parse artifact.write_complete legacy payload as ArtifactWriteCompleteInput: %s",
                    e,
                )
                principal = request.get("principal")
                artifact_id = request.get("artifact_id")
                payload = request.get("payload")
                if "content_type" in request:
                    content_type = request.get("content_type")

        if model:
            principal = model.principal
            artifact_id = model.artifact_id
            payload = model.payload
            content_type = model.content_type

        if not artifact_id:
            raise TemporalArtifactValidationError("artifact_id is required")
        if payload is None:
            raise TemporalArtifactValidationError("payload is required")
        if not principal:
            raise TemporalArtifactValidationError("principal is required")

        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        elif isinstance(payload, list):
            payload = bytes(payload)
        elif not isinstance(payload, bytes):
            payload = bytes(payload)

        artifact = await self._service.write_for_activity(
            artifact_id=artifact_id,
            principal=principal,
            payload=payload,
            content_type=content_type,
        )
        return build_artifact_ref(artifact)

    async def step_checkpoint_create(
        self,
        request: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        from moonmind.workflows.temporal.activity_runtime import (
            TemporalCheckpointActivities,
        )

        return await TemporalCheckpointActivities(
            artifact_service=self._service,
        ).step_checkpoint_create(request or {})

    async def step_checkpoint_validate(
        self,
        request: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        from moonmind.workflows.temporal.activity_runtime import (
            TemporalCheckpointActivities,
        )

        return await TemporalCheckpointActivities(
            artifact_service=self._service,
        ).step_checkpoint_validate(request or {})

    async def artifact_publish_report_bundle(
        self,
        request: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(request, Mapping):
            raise TemporalArtifactValidationError(
                "report bundle publication request is required"
            )
        return await self._service.publish_report_bundle(**dict(request))

    async def execution_dependency_status_snapshot(
        self,
        request: Mapping[str, Any] | None = None,
    ) -> dict[str, dict[str, Any]]:
        from api_service.db.base import get_async_session_context
        from moonmind.schemas.temporal_activity_models import (
            DependencyStatusSnapshotInput,
        )
        from moonmind.workflows.temporal.service import TemporalExecutionService

        workflow_ids: list[str] = []
        if request is not None:
            model = DependencyStatusSnapshotInput.model_validate(request)
            workflow_ids = [
                str(workflow_id or "").strip()
                for workflow_id in model.workflow_ids
                if str(workflow_id or "").strip()
            ]

        if not workflow_ids:
            return {}

        async with get_async_session_context() as session:
            service = TemporalExecutionService(session)
            snapshot = await service.get_dependency_status_snapshot(workflow_ids)

        return {
            workflow_id: {
                "workflowId": item.workflow_id,
                "title": item.title,
                "summary": item.summary,
                "state": item.state,
                "closeStatus": item.close_status,
                "workflowType": item.workflow_type,
                "attentionRequired": bool(item.attention_required),
            }
            for workflow_id, item in snapshot.items()
        }

    async def execution_record_terminal_state(
        self,
        request: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        from api_service.db.base import get_async_session_context
        from moonmind.schemas.temporal_activity_models import (
            ExecutionTerminalStateInput,
        )
        from moonmind.workflows.temporal.service import (
            TemporalExecutionNotFoundError,
            TemporalExecutionService,
        )

        model = ExecutionTerminalStateInput.model_validate(request or {})

        async with get_async_session_context() as session:
            service = TemporalExecutionService(session)
            try:
                record = await service.record_terminal_state(
                    workflow_id=model.workflow_id,
                    state=model.state,
                    close_status=model.close_status,
                    summary=model.summary,
                    error_category=model.error_category,
                    finish_outcome_code=model.finish_outcome_code,
                    finish_summary=model.finish_summary,
                    attention_required=model.attention_required,
                )
            except TemporalExecutionNotFoundError:
                # Internally-started child workflows can reach terminal state
                # before the asynchronous Temporal projection sees their start.
                # Temporal history remains authoritative; the projector will
                # reconcile the row after close, so this auxiliary handoff must
                # not turn primary success into an Activity failure.
                return {
                    "workflowId": model.workflow_id,
                    "state": model.state,
                    "closeStatus": model.close_status,
                    "projectionDeferred": True,
                    "reasonCode": "temporal_projection_pending",
                }

        await self._write_run_digest_best_effort(record)

        return {
            "workflowId": record.workflow_id,
            "state": getattr(getattr(record, "state", None), "value", record.state),
            "closeStatus": getattr(
                getattr(record, "close_status", None),
                "value",
                record.close_status,
            ),
        }

    async def resilience_compile_policy(
        self,
        request: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compile a versioned ResiliencePolicy envelope for a workflow run (MM-880).

        Captures the resilience values that govern the run once, at run start,
        into a single deterministic contract: attempts/timeouts/no-progress come
        from the worker's :class:`SelfHealConfig`, outbound scanning and
        observability from settings, provider cooldown from the supplied profile
        snapshot, and cost attribution from the request. Unsupported or missing
        values fail fast (non-retryable) so the policy is never silently degraded.
        """

        from datetime import UTC, datetime

        from temporalio.exceptions import ApplicationError

        from moonmind.config.settings import settings as app_settings
        from moonmind.schemas.agent_runtime_models import ManagedAgentProviderProfile
        from moonmind.schemas.resilience_policy_models import (
            ResiliencePolicyError,
            compile_resilience_policy,
        )
        from moonmind.schemas.temporal_activity_models import (
            ResiliencePolicyCompileInput,
        )
        from moonmind.workflows.temporal.runtime.self_heal import SelfHealConfig

        try:
            model = ResiliencePolicyCompileInput.model_validate(request or {})
        except Exception as exc:  # pydantic validation -> fail fast
            raise ApplicationError(
                f"resilience.compile_policy received invalid input: {exc}",
                type="INVALID_INPUT",
                non_retryable=True,
            ) from exc

        self_heal = SelfHealConfig.from_env()

        compiled_at = datetime.now(UTC)
        if model.compiled_at:
            try:
                compiled_at = datetime.fromisoformat(
                    model.compiled_at.replace("Z", "+00:00")
                )
            except ValueError as exc:
                raise ApplicationError(
                    f"resilience.compile_policy received invalid compiledAt: {exc}",
                    type="INVALID_INPUT",
                    non_retryable=True,
                ) from exc

        high_security_mode = bool(app_settings.security.high_security_mode)
        cooldown_seconds = model.cooldown_after_429_seconds
        if cooldown_seconds is None:
            # Default to the provider-profile contract default rather than
            # inferring from provider-manager state after the fact.
            cooldown_seconds = ManagedAgentProviderProfile.model_fields[
                "cooldown_after_429_seconds"
            ].default

        try:
            envelope = compile_resilience_policy(
                compiled_at=compiled_at,
                policy_version=model.policy_version,
                workflow_id=model.workflow_id,
                run_id=model.run_id,
                attempts={
                    "stepMaxAttempts": self_heal.step_max_attempts,
                    "stepNoProgressLimit": self_heal.step_no_progress_limit,
                    "jobSelfHealMaxResets": self_heal.job_self_heal_max_resets,
                },
                timeouts={
                    "stepTimeoutSeconds": self_heal.step_timeout_seconds,
                    "stepIdleTimeoutSeconds": self_heal.step_idle_timeout_seconds,
                },
                provider_cooldown={
                    "cooldownAfter429Seconds": cooldown_seconds,
                    "providerProfileId": model.provider_profile_id,
                    "rateLimitPolicy": model.rate_limit_policy,
                    "rateLimitPolicyRef": model.rate_limit_policy_ref,
                },
                checkpoints={
                    "checkpointRequired": True,
                    "requiredBoundaries": [
                        "after_prepare",
                        "before_execution",
                        "after_execution",
                    ],
                },
                idempotency={
                    "sideEffectIdempotencyRequired": True,
                    "keyStrategy": "step_execution_operation",
                },
                outbound_scanning={
                    "highSecurityMode": high_security_mode,
                    "blockOnFinding": high_security_mode,
                },
                # Fixed values (see ResilienceObservabilityPolicy): they match
                # the former defaults, so policy digests stay unchanged.
                observability={
                    "liveLogsTimelineEnabled": False,
                    "structuredHistoryEnabled": True,
                },
                cost_attribution={
                    "runtimeId": model.runtime_id,
                    "model": model.model,
                    "effort": model.effort,
                    "costCenter": model.cost_center,
                    "budgetRef": model.budget_ref,
                },
            )
        except ResiliencePolicyError as exc:
            raise ApplicationError(
                f"resilience.compile_policy could not compile policy: {exc}",
                type="INVALID_INPUT",
                non_retryable=True,
            ) from exc

        return envelope.model_dump(by_alias=True, mode="json")

    async def _write_run_digest_best_effort(self, record: Any) -> str | None:
        """Persist a Plane B run digest as a bounded artifact.

        MoonLadderStudios/MoonMind#4109: authoritative ownership is split
        three ways and this step changes none of it.

        - Terminal outcome owner: ``TemporalExecutionService.record_terminal_state``
          (relational execution store), already persisted before this step.
        - Artifact-persistence owner: ``TemporalArtifactService`` (create +
          write_complete), used here with the generic ``output.summary`` link
          type and LONG retention (digests are small, high-value history).
        - Cleanup owner: the artifact lifecycle sweep activities; this step
          never triggers cleanup and never releases workspace/credential
          authority.

        The digest is a pure projection of the terminal record (identity,
        provenance, commits, source refs, checkpoint-linked artifact refs). No
        vector client is constructed, no embeddings are requested, no vectors
        are upserted, and no semantic recall is consulted. Failures are logged
        and swallowed so auxiliary summary persistence can never fail terminal
        recording, delay required artifact capture, or rerun completed
        agent/publication work. Writes are idempotent per
        (workflow_id, run_id): a COMPLETE digest artifact created by this
        finalization principal with the exact digest contract
        (recordKind/schemaVersion/idempotencyKey) is reused on retry, and a
        leftover PENDING_UPLOAD row from an interrupted attempt is completed
        with the deterministic payload instead of accumulating a duplicate.

        Returns the digest artifact_id, or None when persistence is skipped
        or fails open.
        """

        try:
            from moonmind.memory.run_digest import (
                RUN_DIGEST_ARTIFACT_SCHEMA_VERSION,
                RUN_DIGEST_RECORD_KIND,
                build_run_digest,
                run_digest_artifact_payload,
            )

            digest = build_run_digest(record)
            payload = run_digest_artifact_payload(digest)
            workflow_id = digest.evidence.workflow_id
            run_id = digest.evidence.run_id
            namespace = digest.namespace_id or self._service._default_namespace
            idempotency_key = f"run_digest:{workflow_id}:{run_id}"

            async def _persist() -> str:
                existing = await self._service.list_for_execution(
                    namespace=namespace,
                    workflow_id=workflow_id,
                    run_id=run_id,
                    access=ArtifactAccessContext.for_service(
                        _RUN_DIGEST_PERSIST_PRINCIPAL
                    ),
                    link_type=_RUN_DIGEST_ARTIFACT_LINK_TYPE,
                )
                pending_match = None
                for artifact in existing:
                    metadata = dict(artifact.metadata_json or {})
                    if (
                        metadata.get("name") == _RUN_DIGEST_ARTIFACT_NAME
                        and metadata.get("workflowId") == workflow_id
                        and metadata.get("runId") == run_id
                        and metadata.get("recordKind")
                        == RUN_DIGEST_RECORD_KIND
                        and metadata.get("schemaVersion")
                        == RUN_DIGEST_ARTIFACT_SCHEMA_VERSION
                        and metadata.get("idempotencyKey") == idempotency_key
                        and (
                            getattr(
                                artifact, "created_by_principal", ""
                            )
                            or ""
                        ).strip()
                        == _RUN_DIGEST_PERSIST_PRINCIPAL
                    ):
                        if (
                            artifact.status
                            is db_models.TemporalArtifactStatus.COMPLETE
                        ):
                            return artifact.artifact_id
                        if (
                            pending_match is None
                            and artifact.status
                            is db_models.TemporalArtifactStatus.PENDING_UPLOAD
                        ):
                            pending_match = artifact
                encoded = (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode(
                    "utf-8"
                )
                if pending_match is not None:
                    # A prior attempt created the artifact row but died
                    # before completing it: finish that row with the
                    # deterministic payload instead of accumulating a
                    # duplicate digest artifact on retry.
                    completed = await self._service.write_complete(
                        artifact_id=pending_match.artifact_id,
                        principal=_RUN_DIGEST_PERSIST_PRINCIPAL,
                        payload=encoded,
                        content_type="application/json",
                    )
                    return completed.artifact_id
                created, _upload = await self._service.create(
                    principal=_RUN_DIGEST_PERSIST_PRINCIPAL,
                    content_type="application/json",
                    size_bytes=len(encoded),
                    retention_class=db_models.TemporalArtifactRetentionClass.LONG,
                    link=ExecutionRef(
                        namespace=namespace,
                        workflow_id=workflow_id,
                        run_id=run_id,
                        link_type=_RUN_DIGEST_ARTIFACT_LINK_TYPE,
                    ),
                    metadata_json={
                        "name": _RUN_DIGEST_ARTIFACT_NAME,
                        "producer": "activity:execution.record_terminal_state",
                        "labels": ["run-digest", "terminal"],
                        "recordKind": RUN_DIGEST_RECORD_KIND,
                        "schemaVersion": RUN_DIGEST_ARTIFACT_SCHEMA_VERSION,
                        "workflowId": workflow_id,
                        "runId": run_id,
                        "idempotencyKey": idempotency_key,
                    },
                )
                completed = await self._service.write_complete(
                    artifact_id=created.artifact_id,
                    principal=_RUN_DIGEST_PERSIST_PRINCIPAL,
                    payload=encoded,
                    content_type="application/json",
                )
                return completed.artifact_id

            return await asyncio.wait_for(
                _persist(), timeout=_RUN_DIGEST_PERSIST_TIMEOUT_SECONDS
            )
        except Exception as exc:
            logger.warning(
                "Run digest persistence failed for %s: %s",
                getattr(record, "workflow_id", "unknown"),
                exc,
            )
            return None

    async def artifact_lifecycle_sweep(
        self,
        *,
        principal: str,
        run_id: str | None = None,
    ) -> LifecycleSweepSummary:
        from temporalio import activity

        from moonmind.workflows.temporal.activity_runtime import (
            _await_with_activity_heartbeats,
        )

        time_budget = LIFECYCLE_SWEEP_TIME_BUDGET
        if activity.in_activity():
            info = activity.info()
            elapsed = max(timedelta(), info.started_time - info.scheduled_time)
            time_budget = max(timedelta(), time_budget - elapsed)
        if not time_budget:
            # Earlier attempts committed their own pages. Leave remaining work
            # for the next scheduled pass without claiming it has drained.
            logger.info("Artifact lifecycle sweep window exhausted; work deferred")
            return LifecycleSweepSummary(
                run_id=run_id or str(uuid4()),
                expired_candidate_count=0,
                soft_deleted_count=0,
                hard_deleted_count=0,
                pages=0,
                drained=False,
            )

        heartbeat_payload = {"pages": 0}

        def heartbeat() -> None:
            if activity.in_activity():
                try:
                    activity.heartbeat(dict(heartbeat_payload))
                except asyncio.QueueFull:
                    # An earlier heartbeat is already pending in the SDK.
                    logger.debug("activity_heartbeat_coalesced_queue_full")

        def page_done(_page: LifecycleSweepSummary) -> None:
            heartbeat_payload["pages"] += 1
            heartbeat()

        # Keep per-candidate/page progress and also heartbeat while any single
        # database query, row lock, or object-store operation is still pending.
        with storage_io_scope("scheduled_cleanup") as io_scope:
            summary = await _await_with_activity_heartbeats(
                self._service.drain_lifecycle(
                    principal=principal,
                    run_id=run_id,
                    time_budget=time_budget,
                    on_page=page_done,
                    on_progress=heartbeat,
                ),
                heartbeat_payload=heartbeat_payload,
            )
        # Backlog: work left for the next pass, and the object-store and
        # block I/O this pass spent on it.
        logger.info(
            "artifact_lifecycle_sweep_storage_io drained=%s pages=%s "
            "expired=%s hard_delete_candidates=%s purge_candidates=%s io=%s",
            summary.drained,
            summary.pages,
            summary.expired_candidate_count,
            summary.hard_delete_candidate_count,
            summary.purge_candidate_count,
            json.dumps(io_scope.summary(), sort_keys=True),
        )
        return summary

    async def artifact_sweep_lifecycle(
        self,
        *,
        principal: str,
        run_id: str | None = None,
    ) -> LifecycleSweepSummary:
        """Backward-compatible alias for the canonical lifecycle sweep activity."""

        return await self.artifact_lifecycle_sweep(
            principal=principal,
            run_id=run_id,
        )

    async def artifact_link(
        self,
        *,
        artifact_id: str,
        principal: str,
        execution_ref: dict[str, Any] | ExecutionRef,
    ) -> str:
        access = ArtifactAccessContext.for_activity()
        execution = TemporalArtifactService._coerce_execution_ref(execution_ref)
        if execution.workflow_id != TemporalArtifactService._workflow_id_for_principal(
            access.execution_principal
        ):
            raise TemporalArtifactAuthorizationError(
                "artifact link target is outside the active execution"
            )
        from moonmind.workflows.temporal.schedule_mapping import scheduled_definition_id

        if execution.link_type == "input.attachment" and scheduled_definition_id(execution.workflow_id):
            await self._service.readmit_scheduled_inputs(artifact_ids=[artifact_id], execution=execution)
            principal = access.execution_principal
        try:
            await self._service.get_metadata(artifact_id=artifact_id, access=access)
        except TemporalArtifactAuthorizationError:
            await self._service.readmit_continuation_attachment(
                artifact_id=artifact_id,
                execution=execution,
                access=access,
            )
            principal = access.execution_principal
        link = await self._service.link_artifact(
            artifact_id=artifact_id,
            principal=principal,
            execution_ref=execution_ref,
        )
        return str(link.id)

    async def provider_profile_list(
        self,
        *,
        runtime_id: str,
    ) -> dict[str, Any]:
        """List provider profiles for a runtime family for a runtime family.

        Returns a dict with a ``profiles`` key containing a list of profile
        dicts suitable for the ProviderProfileManager workflow.

        Uses the existing DB session from the repository.  The caller
        (ProviderProfileManager workflow) expects the keys defined in
        ``ManagedAgentProviderProfile`` schema (DOC-REQ-010).
        """
        from sqlalchemy import select

        from api_service.db.base import get_async_session_context
        from api_service.db.models import (
            ManagedAgentProviderProfile,
            ProviderCapacityScope,
            ProviderProfileSlotLease,
        )
        from api_service.services.provider_profile_readiness import (
            provider_profile_launch_ready,
        )
        from api_service.services.provider_profile_service import (
            managed_secret_statuses_by_owner,
        )
        from moonmind.provider_profiles.model_tiers import (
            coerce_model_effort_tier_policy,
        )
        from moonmind.workflows.executions.model_resolver import (
            provider_profile_version,
        )

        requester_owner = await current_owner_id()
        async with get_async_session_context() as session:
            stmt = select(ManagedAgentProviderProfile).where(
                ManagedAgentProviderProfile.runtime_id == runtime_id,
            ).order_by(
                ManagedAgentProviderProfile.is_default.desc(),
                ManagedAgentProviderProfile.priority.desc(),
                ManagedAgentProviderProfile.profile_id.asc(),
            )
            result = await session.execute(stmt)
            rows = list(result.scalars().all())
            leased_profile_result = await session.execute(
                select(ProviderProfileSlotLease.profile_id).where(
                    ProviderProfileSlotLease.runtime_id == runtime_id
                )
            )
            leased_profile_ids = set(leased_profile_result.scalars().all())
            secret_statuses = await managed_secret_statuses_by_owner(
                session=session, rows=rows
            )
            try:
                scope_result = await session.execute(select(ProviderCapacityScope))
                scope_rows = list(scope_result.scalars().all())
            except Exception:
                # Migration 368 may not have run yet; fall back to
                # per-profile derived scopes so new workers stay up.
                scope_rows = []

        profiles = []
        profile_statuses = []
        scopes = []
        for scope in scope_rows:
            scopes.append(
                {
                    "scope_ref": scope.scope_ref,
                    "runtime_id": scope.runtime_id,
                    "provider_class": scope.provider_class,
                    "generation": scope.generation,
                    "configured_limit": scope.configured_limit,
                    "effective_limit": scope.effective_limit,
                    "cooldown_until": (
                        scope.cooldown_until.isoformat() if scope.cooldown_until else None
                    ),
                    "backpressure_state": scope.backpressure_state,
                    "recovery_policy_ref": scope.recovery_policy_ref,
                }
            )

        profiles = []
        profile_statuses = []
        for row in rows:
            launch_ready = provider_profile_launch_ready(
                row,
                managed_secret_statuses=secret_statuses[recorded_owner_id(row.owner_id)],
            )
            profile_statuses.append(
                {
                    "profile_id": row.profile_id,
                    "owner_id": recorded_owner_id(row.owner_id),
                    "runtime_id": row.runtime_id,
                    "enabled": row.enabled,
                    "launch_ready": launch_ready,
                    "auth_state": row.auth_state.value if row.auth_state else None,
                    "disabled_reason": (
                        row.disabled_reason.value if row.disabled_reason else None
                    ),
                }
            )
            if not launch_ready and row.profile_id not in leased_profile_ids:
                continue
            command_behavior = row.command_behavior or {}
            billing_metadata = (
                command_behavior.get("billing")
                if isinstance(command_behavior, dict)
                else None
            )
            pricing_metadata = (
                command_behavior.get("pricing")
                if isinstance(command_behavior, dict)
                else None
            )
            model_tiers, default_model_tier = coerce_model_effort_tier_policy(
                model_tiers=row.model_tiers,
                default_model_tier=row.default_model_tier,
                legacy_default_model=row.default_model,
                legacy_default_effort=row.default_effort,
                empty_as_missing=True,
            )
            profiles.append(
                {
                    "profile_id": row.profile_id,
                    "owner_id": recorded_owner_id(row.owner_id),
                    "profile_version": provider_profile_version(row),
                    "runtime_id": row.runtime_id,
                    # Capacity scope is the provider-side quota identity the
                    # manager reports as the limiting layer (#3878 AC11).
                    "capacity_scope_ref": row.capacity_scope_ref,
                    "is_default": row.is_default,
                    "provider_id": row.provider_id,
                    "provider_label": row.provider_label,
                    "tags": row.tags or [],
                    "priority": row.priority,
                    "credential_source": row.credential_source.value,
                    "runtime_materialization_mode": row.runtime_materialization_mode.value,
                    "volume_ref": row.volume_ref,
                    "volume_mount_path": row.volume_mount_path,
                    "account_label": row.account_label,
                    "secret_refs": row.secret_refs or {},
                    "clear_env_keys": row.clear_env_keys or [],
                    "env_template": row.env_template or {},
                    "file_templates": row.file_templates or [],
                    "home_path_overrides": row.home_path_overrides or {},
                    "command_behavior": command_behavior,
                    "billing": billing_metadata or pricing_metadata or {},
                    "default_model": row.default_model,
                    "default_effort": row.default_effort,
                    "model_tiers": model_tiers,
                    "default_model_tier": default_model_tier,
                    "model_overrides": row.model_overrides or {},
                    "max_parallel_runs": row.max_parallel_runs,
                    "cooldown_after_429_seconds": row.cooldown_after_429_seconds,
                    "rate_limit_policy": row.rate_limit_policy.value,
                    "max_lease_duration_seconds": row.max_lease_duration_seconds,
                    "enabled": row.enabled,
                    "launch_ready": launch_ready,
                    "auth_state": row.auth_state.value if row.auth_state else None,
                    "disabled_reason": (
                        row.disabled_reason.value if row.disabled_reason else None
                    ),
                    "first_authenticated_at": (
                        row.first_authenticated_at.isoformat()
                        if row.first_authenticated_at
                        else None
                    ),
                    "last_validated_at": (
                        row.last_validated_at.isoformat()
                        if row.last_validated_at
                        else None
                    ),
                    "last_auth_method": (
                        row.last_auth_method.value if row.last_auth_method else None
                    ),
                }
            )

        listing: dict[str, Any] = {
            "profiles": profiles,
            "profile_statuses": profile_statuses,
            "scopes": scopes,
        }
        if requester_owner != OPERATOR_OWNER_ID:
            listing[REQUESTER_OWNER_KEY] = requester_owner
        return listing

    async def provider_profile_ensure_manager(
        self,
        *,
        runtime_id: str,
    ) -> dict[str, Any]:
        """Ensure the ProviderProfileManager workflow is running for *runtime_id*.

        Starts the singleton ``provider-profile-manager:<runtime_id>`` workflow if
        it is not already running. Handles ``WorkflowAlreadyStartedError``
        gracefully so this activity is safe to call repeatedly.
        """
        from temporalio.exceptions import WorkflowAlreadyStartedError

        from moonmind.workflows.temporal.activity_catalog import get_workflow_task_queue
        from moonmind.workflows.temporal.client import TemporalClientAdapter
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            WORKFLOW_NAME as PROVIDER_PROFILE_MANAGER_WF,
        )
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            workflow_id_for_runtime,
        )

        workflow_id = workflow_id_for_runtime(runtime_id)
        adapter = TemporalClientAdapter()
        client = await adapter.get_client()

        try:
            await client.start_workflow(
                PROVIDER_PROFILE_MANAGER_WF,
                {"runtime_id": runtime_id},
                id=workflow_id,
                task_queue=get_workflow_task_queue(),
            )
            logger.info(
                "provider_profile.ensure_manager started manager for runtime=%s",
                runtime_id,
            )
            return {"started": True, "workflow_id": workflow_id}
        except WorkflowAlreadyStartedError:
            logger.debug(
                "provider_profile.ensure_manager manager already running for runtime=%s",
                runtime_id,
            )
            return {"started": False, "workflow_id": workflow_id}

    async def provider_profile_acquire_credential_maintenance_lease(
        self,
        *,
        runtime_id: str,
        profile_id: str,
        owner_id: str,
        purpose: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Acquire an acknowledged maintenance lease for a workflow owner."""

        from temporalio import activity

        from moonmind.provider_profiles.lease_client import (
            CredentialLeasePurpose,
            ProviderProfileLeaseClient,
        )
        from moonmind.workflows.temporal.client import TemporalClientAdapter

        lease_task = asyncio.create_task(
            ProviderProfileLeaseClient(
                TemporalClientAdapter()
            ).acquire_maintenance_lease(
                runtime_id=runtime_id,
                profile_id=profile_id,
                owner_id=owner_id,
                purpose=CredentialLeasePurpose(purpose),
                metadata=metadata,
                owner_is_workflow=True,
            )
        )
        try:
            while not lease_task.done():
                await asyncio.wait({lease_task}, timeout=10)
                if not lease_task.done():
                    activity.heartbeat({"phase": "waiting_for_maintenance_lease"})
            lease = await lease_task
        except BaseException:
            if not lease_task.done():
                lease_task.cancel()
                await asyncio.gather(lease_task, return_exceptions=True)
            raise
        return {
            "profile_id": lease.profile_id,
            "runtime_id": lease.runtime_id,
            "lease_id": lease.lease_id,
            "owner_id": lease.owner_id,
            "purpose": lease.purpose.value,
            "already_held": lease.already_held,
            "fencing_generation": lease.fencing_generation,
        }

    async def provider_profile_reset_manager(
        self,
        *,
        runtime_id: str,
    ) -> dict[str, Any]:
        """Replay-safe legacy recovery that never revokes lease authority.

        Older AgentRun histories may already contain this activity type, so it
        remains registered. Its destructive implementation is intentionally
        removed: ambiguous manager health cannot authorize termination while a
        credential consumer may still be active.
        """
        result = await self.provider_profile_ensure_manager(runtime_id=runtime_id)
        logger.info(
            "provider_profile.reset_manager performed non-destructive recovery for runtime=%s",
            runtime_id,
        )
        return {
            "reset": False,
            "started": bool(result.get("started")),
            "workflow_id": result["workflow_id"],
        }

    async def provider_profile_manager_state(
        self,
        *,
        runtime_id: str,
        requester_workflow_id: str | None = None,
        execution_profile_ref: str | None = None,
    ) -> dict[str, Any]:
        """Return a compact ProviderProfileManager health snapshot."""

        from temporalio.service import RPCError

        from moonmind.workflows.temporal.client import TemporalClientAdapter
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            workflow_id_for_runtime,
        )

        workflow_id = workflow_id_for_runtime(runtime_id)
        adapter = TemporalClientAdapter()
        client = await adapter.get_client()
        handle = client.get_workflow_handle(workflow_id)

        try:
            description = await handle.describe()
        except RPCError as exc:
            return {
                "running": False,
                "workflow_id": workflow_id,
                "runtime_id": runtime_id,
                "status": f"RPC_ERROR_{exc.status.name}",
                "inspection_succeeded": False,
                "error_type": type(exc).__name__,
                "error": str(exc),
            }

        status_name = description.status.name
        if status_name != "RUNNING":
            return {
                "running": False,
                "workflow_id": workflow_id,
                "runtime_id": runtime_id,
                "status": status_name,
                "inspection_succeeded": True,
            }

        # A manager that runs while every query fails is the replay-wedge
        # signature. MoonLadderStudios/MoonMind#4363: ordinary AgentRun
        # admission reaches the manager by *signal*, and Temporal appends a
        # signal to a still-RUNNING execution even when every workflow task
        # fails, so no Update RPC ever fails and the caller-side recovery in
        # ProviderProfileLeaseClient is never entered. Without a repair here,
        # a runtime whose only traffic is managed AgentRuns waits in
        # awaiting_provider_capacity forever. Attempt the same bounded,
        # ledger-gated replacement once, then re-inspect the successor.
        state: Any = None
        inspection: dict[str, Any] | None = None
        for attempt in range(2):
            inspection = None
            try:
                state = await asyncio.wait_for(
                    handle.query("get_state"),
                    timeout=_PROVIDER_PROFILE_MANAGER_QUERY_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                state = None
                inspection = {
                    "running": True,
                    "workflow_id": workflow_id,
                    "runtime_id": runtime_id,
                    "status": status_name,
                    "inspection_succeeded": False,
                    "inspection_status": "QUERY_TIMEOUT",
                }
            except RPCError as exc:
                state = None
                inspection = {
                    "running": True,
                    "workflow_id": workflow_id,
                    "runtime_id": runtime_id,
                    "status": status_name,
                    "inspection_succeeded": False,
                    "inspection_status": f"RPC_ERROR_{exc.status.name}",
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                }
            if inspection is None and not isinstance(state, dict):
                inspection = {
                    "running": True,
                    "workflow_id": workflow_id,
                    "runtime_id": runtime_id,
                    "status": status_name,
                    "inspection_succeeded": False,
                    "inspection_status": "INVALID_QUERY_PAYLOAD",
                    "error_type": "InvalidQueryPayload",
                }
            if inspection is None:
                break
            if attempt == 0:
                from moonmind.provider_profiles.manager_recovery import (
                    recover_manager_for_runtime,
                )

                recovery = await recover_manager_for_runtime(
                    adapter, runtime_id
                )
                if recovery is not None and recovery.recovered:
                    handle = client.get_workflow_handle(workflow_id)
                    continue
                if recovery is not None and recovery.nondeterminism_failures > 0:
                    # Only a confirmed wedge that recovery declined to repair
                    # tells a waiter something new. A busy or slow manager
                    # gets its ordinary snapshot, unchanged.
                    inspection["recovery_refusal"] = recovery.refusal
                    inspection["recovery_detail"] = recovery.detail
            break
        if inspection is not None:
            return inspection

        profiles = state.get("profiles")
        pending_requests = state.get("pending_requests")
        event_count = state.get("event_count")
        requester_pending = False
        requester_queue_position = None
        requester_request: dict[str, Any] | None = None
        pending_requests_ordered = state.get("pending_requests_ordered") is True
        if requester_workflow_id and isinstance(pending_requests, list):
            for index, pending_request in enumerate(pending_requests):
                if (
                    isinstance(pending_request, dict)
                    and pending_request.get("requester_workflow_id")
                    == requester_workflow_id
                ):
                    requester_pending = True
                    if pending_requests_ordered:
                        requester_queue_position = index + 1
                    requester_request = pending_request
                    break

        requested_profile_ref = str(execution_profile_ref or "").strip()
        explicit_profile_ref = requested_profile_ref
        if not requested_profile_ref and requester_request is not None:
            requested_profile_ref = str(
                requester_request.get("execution_profile_ref") or ""
            ).strip()
        # MoonLadderStudios/MoonMind#1130: an explicit profile selection is an
        # observation identity. A missing/deleted selection must never display
        # another account's capacity as its own.
        explicit_ref_requested = bool(explicit_profile_ref) or bool(
            requested_profile_ref
            and requester_request is not None
            and str(requester_request.get("execution_profile_ref") or "").strip()
        )
        requested_profile: dict[str, Any] | None = None
        requested_profile_missing = False
        requested_profile_via_selector = False
        if isinstance(profiles, dict):
            raw_profile = profiles.get(requested_profile_ref) if requested_profile_ref else None
            profile_selector = (
                requester_request.get("profile_selector")
                if requester_request is not None
                else None
            )
            # Selector-based diagnostic matching may report a unique match only
            # where the admitted request actually used that selector: no
            # explicit profile ref was admitted, and the pending request
            # carries a selector. An explicit ref never falls back to a
            # selector match, and display fallback is never execution
            # authority.
            if (
                not isinstance(raw_profile, dict)
                and not explicit_ref_requested
                and not requested_profile_ref
                and isinstance(profile_selector, dict)
            ):
                matching_profiles = [
                    profile
                    for profile in profiles.values()
                    if isinstance(profile, dict)
                    and (
                        not profile_selector.get("providerId")
                        or profile.get("provider_id")
                        == profile_selector.get("providerId")
                    )
                    and (
                        not profile_selector.get("runtimeMaterializationMode")
                        or profile.get("runtime_materialization_mode")
                        == profile_selector.get("runtimeMaterializationMode")
                    )
                    and (
                        not profile_selector.get("tagsAny")
                        or set(profile.get("tags") or {}).intersection(
                            profile_selector.get("tagsAny") or []
                        )
                    )
                    and (
                        not profile_selector.get("tagsAll")
                        or set(profile_selector.get("tagsAll") or []).issubset(
                            profile.get("tags") or []
                        )
                    )
                ]
                if len(matching_profiles) == 1:
                    raw_profile = matching_profiles[0]
                    requested_profile_via_selector = True
            # No sole-remaining-profile substitution: an explicit missing
            # profile returns missing/unavailable, never the other profile.
            if not isinstance(raw_profile, dict):
                if requested_profile_ref:
                    requested_profile_missing = True
            if isinstance(raw_profile, dict):
                current_leases = raw_profile.get("current_leases")
                # MoonLadderStudios/MoonMind#1130: absent observation is not
                # proof of idle capacity. A missing/malformed lease list
                # yields an unknown count (None), never a fabricated zero.
                leases_known = isinstance(current_leases, list)
                # Shared-scope projection: only the scope for this profile,
                # safe aggregate fields only, no other users' identities.
                scope_ref = str(raw_profile.get("capacity_scope_ref") or "").strip()
                if not scope_ref:
                    profile_id_hint = str(raw_profile.get("profile_id") or requested_profile_ref)
                    scope_ref = f"provider-profile:{profile_id_hint}" if profile_id_hint else ""
                scope_record: dict[str, Any] | None = None
                scope_known = False
                raw_scopes = state.get("scopes")
                if scope_ref and isinstance(raw_scopes, list):
                    for entry in raw_scopes:
                        if isinstance(entry, dict) and str(entry.get("scope_ref") or "") == scope_ref:
                            scope_record = {
                                "scope_ref": str(entry.get("scope_ref") or scope_ref),
                                "configured_limit": entry.get("configured_limit"),
                                "effective_limit": entry.get("effective_limit"),
                                "cooldown_until": entry.get("cooldown_until"),
                                "backpressure_state": entry.get("backpressure_state"),
                                "generation": entry.get("generation"),
                            }
                            scope_known = True
                            break
                # Maintenance wait: counts plus this requester's own position
                # only. Other owners' identities are never projected.
                maintenance_waiters = raw_profile.get("exclusive_maintenance_waiters")
                maintenance_waiters = (
                    maintenance_waiters if isinstance(maintenance_waiters, int) else None
                )
                maintenance_queue = raw_profile.get("exclusive_maintenance_queue")
                maintenance_waiter_position: int | None = None
                if requester_workflow_id and isinstance(maintenance_queue, list):
                    for index, entry in enumerate(maintenance_queue):
                        if isinstance(entry, dict) and entry.get("ownerId") == requester_workflow_id:
                            maintenance_waiter_position = index + 1
                            break
                maintenance_known = (
                    maintenance_waiters is not None or isinstance(maintenance_queue, list)
                )
                # Pending cleanup/release: bounded counts plus this
                # requester's own flags only. A cleanup request is not
                # cleanup success.
                unresolved_releases = state.get("unresolved_releases")
                cleanup_requested = state.get("cleanup_requested_leases")
                profile_leases = current_leases if isinstance(current_leases, list) else []
                if isinstance(unresolved_releases, dict):
                    profile_unresolved_count: int | None = sum(
                        1 for lease_id in profile_leases if lease_id in unresolved_releases
                    )
                else:
                    profile_unresolved_count = None
                if isinstance(cleanup_requested, list):
                    cleanup_set = set(cleanup_requested)
                    profile_cleanup_count: int | None = sum(
                        1 for lease_id in profile_leases if lease_id in cleanup_set
                    )
                else:
                    cleanup_set = set()
                    profile_cleanup_count = None
                requester_unresolved = (
                    bool(requester_workflow_id)
                    and isinstance(unresolved_releases, dict)
                    and requester_workflow_id in unresolved_releases
                )
                requester_cleanup = bool(requester_workflow_id) and requester_workflow_id in cleanup_set
                requested_profile = {
                    "profile_id": str(
                        raw_profile.get("profile_id") or requested_profile_ref
                    ),
                    "max_parallel_runs": raw_profile.get("max_parallel_runs"),
                    "current_leases_count": (
                        len(current_leases) if isinstance(current_leases, list) else None
                    ),
                    "leases_known": leases_known,
                    "cooldown_until": raw_profile.get("cooldown_until"),
                    "enabled": raw_profile.get("enabled"),
                    "launch_ready": raw_profile.get("launch_ready"),
                    # MoonLadderStudios/MoonMind#3878 AC11: distinguish the
                    # configured ceiling from the current effective limit and
                    # name the capacity scope, without provider identity.
                    "configured_capacity": raw_profile.get("configured_capacity"),
                    "effective_capacity": raw_profile.get("effective_capacity"),
                    "execution_lease_count": raw_profile.get(
                        "execution_lease_count"
                    ),
                    "capacity_scope_ref": raw_profile.get("capacity_scope_ref"),
                    # MoonLadderStudios/MoonMind#1130: safe limiting-condition
                    # fields derived from the owning queues/scopes.
                    "capacity_scope": scope_record,
                    "scope_known": scope_known,
                    "maintenance_waiters": maintenance_waiters,
                    "maintenance_waiter_position": maintenance_waiter_position,
                    "maintenance_known": maintenance_known,
                    "profile_unresolved_release_count": profile_unresolved_count,
                    "profile_cleanup_pending_count": profile_cleanup_count,
                    "requester_unresolved_release": requester_unresolved,
                    "requester_cleanup_requested": requester_cleanup,
                }
        elif requested_profile_ref:
            # Profiles collection itself is unknown/malformed: an explicit
            # ref cannot be resolved, so mark it missing rather than
            # substituting another profile.
            requested_profile_missing = True

        # Which profile, if any, this requester already holds a lease on. The
        # Omnigent pre-Activity admission path reads this to recognize a grant
        # that landed while its signal was in flight (#3878 invariant 6).
        requester_profile_id = None
        requester_fencing_generation: int | None = None
        if requester_workflow_id and isinstance(profiles, dict):
            for profile in profiles.values():
                if not isinstance(profile, dict):
                    continue
                leases = profile.get("current_leases")
                if isinstance(leases, list) and requester_workflow_id in leases:
                    requester_profile_id = str(profile.get("profile_id") or "")
                    lease_metadata = profile.get("lease_metadata") or {}
                    entry = (
                        lease_metadata.get(requester_workflow_id)
                        if isinstance(lease_metadata, dict)
                        else None
                    )
                    if isinstance(entry, dict):
                        try:
                            generation = int(entry.get("fencingGeneration") or 0)
                        except (TypeError, ValueError):
                            generation = 0
                        requester_fencing_generation = generation or None
                    break

        # MoonLadderStudios/MoonMind#1130: requester-level cleanup/release
        # flags without leaking other users' identities. An empty returned
        # collection after inspection failure is never reported here because
        # this path only runs after a successful get_state query.
        unresolved_state = state.get("unresolved_releases")
        cleanup_state = state.get("cleanup_requested_leases")
        cleanup_ids: set[str] = set(cleanup_state) if isinstance(cleanup_state, list) else set()
        top_requester_unresolved = bool(
            requester_workflow_id
            and isinstance(unresolved_state, dict)
            and requester_workflow_id in unresolved_state
        )
        top_requester_cleanup = bool(requester_workflow_id) and requester_workflow_id in cleanup_ids

        return {
            "running": True,
            "workflow_id": workflow_id,
            "status": status_name,
            "inspection_succeeded": True,
            # MoonLadderStudios/MoonMind#1130: observation identity and
            # freshness so callers can reject mismatched or stale results.
            # event_count is the monotonic manager revision.
            "runtime_id": runtime_id,
            "requested_profile_ref": requested_profile_ref,
            "requested_profile_missing": requested_profile_missing,
            "requested_profile_via_selector": requested_profile_via_selector,
            "profiles_known": isinstance(profiles, dict),
            "pending_requests_known": isinstance(pending_requests, list),
            "profile_count": len(profiles) if isinstance(profiles, dict) else None,
            "pending_requests_count": (
                len(pending_requests) if isinstance(pending_requests, list) else None
            ),
            "event_count": event_count if isinstance(event_count, int) else None,
            "requester_pending": requester_pending,
            "requester_queue_position": requester_queue_position,
            "requester_profile_id": requester_profile_id,
            "requester_fencing_generation": requester_fencing_generation,
            "requester_unresolved_release": top_requester_unresolved,
            "requester_cleanup_requested": top_requester_cleanup,
            "requested_profile": requested_profile,
            # MoonLadderStudios/MoonMind#1089: surface the manager's stable
            # per-slot cleanup claims (non-secret: lease/profile/fence,
            # claim ID, reason, consumer, admitted run/evidence identity,
            # attempt) so the existing AgentRun, runtime realizer, janitor,
            # or operator can consume them and complete each claim through
            # report_cleanup_verified.
            "cleanup_obligations": state.get("cleanup_obligations") or [],
        }

    async def provider_profile_verify_lease_holders(
        self,
        *,
        workflow_ids: list[str],
        run_ids: dict[str, str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Check whether each lease-holding workflow is still running.

        Uses the Temporal client to describe each workflow and determine if it
        is in a terminal state.

        MoonLadderStudios/MoonMind#1089: a liveness observation is never
        teardown evidence. A terminal status, a NOT_FOUND lookup, or an
        unknown consumer state (including a run-ID mismatch against the
        admitted run) only ever justifies a capacity-consuming cleanup
        request while the slot stays spent — neither a closed workflow nor
        a missing Temporal record proves that an external container, session,
        or copied credential is no longer in use. Where the caller supplies
        the admitted run ID for a workflow, the observation is bound to that
        exact run; a different live run under the same workflow ID is
        reported as ``RUN_ID_MISMATCH`` rather than as the admitted owner.

        Returns a dict mapping workflow_id -> {"running": bool, "status": str}.
        NOT_FOUND workflows are reported as not running so the manager
        requests cleanup for them; that flag authorizes a cleanup request,
        never a release.
        """
        from temporalio.client import RPCError

        from moonmind.workflows.temporal.client import TemporalClientAdapter

        adapter = TemporalClientAdapter()
        client = await adapter.get_client()
        expected_runs = dict(run_ids or {})

        results: dict[str, dict[str, Any]] = {}
        for wf_id in workflow_ids:
            try:
                handle = client.get_workflow_handle(wf_id)
                desc = await handle.describe()
                status_name = desc.status.name
                expected_run = str(expected_runs.get(wf_id) or "").strip()
                if expected_run:
                    observed_run = str(getattr(desc, "run_id", "") or "").strip()
                    if observed_run and observed_run != expected_run:
                        # A replacement run now owns this workflow ID. It is
                        # not the admitted consumer, so it cannot prove the
                        # admitted consumer stopped.
                        results[wf_id] = {
                            "running": False,
                            "status": "RUN_ID_MISMATCH",
                        }
                        continue
                results[wf_id] = {
                    "running": status_name == "RUNNING",
                    "status": status_name,
                }
            except RPCError as exc:
                # Workflow does not exist or is not reachable
                if exc.status.name == "NOT_FOUND":
                    results[wf_id] = {"running": False, "status": "NOT_FOUND"}
                else:
                    # Transient RPC errors (UNAVAILABLE, DEADLINE_EXCEEDED, etc.)
                    # should NOT cause slot release — assume still running.
                    results[wf_id] = {
                        "running": True,
                        "status": f"RPC_ERROR_{exc.status.name}",
                    }
            except Exception as exc:
                # Unknown errors should NOT cause slot release — assume
                # the workflow is still running to prevent incorrect
                # slot reassignment.
                logger.warning(
                    "provider_profile.verify_lease_holders failed to describe %s: %s",
                    wf_id,
                    exc,
                )
                results[wf_id] = {"running": True, "status": "ERROR"}

        return results

    async def provider_profile_pending_request_order(
        self,
        *,
        workflow_ids: list[str],
    ) -> dict[str, Any]:
        """Resolve scheduled queue ordering for pending provider-profile requests.

        Looks up the ``scheduled_for`` / ``created_at`` timestamps for a bounded
        list of workflow ids from the canonical execution projection so the
        ProviderProfileManager can use existing queue order as the tie-breaker
        for equal-priority slot requests (MM-869).

        Returns ``{"orders": {workflow_id: {"scheduled_for": ISO, "created_at":
        ISO}}}`` with compact UTC ISO-8601 timestamp strings. Only ordering
        timestamps are returned; no other execution data is exposed. Workflow
        ids without a matching execution record are simply omitted, and the
        manager applies a deterministic fallback for them. Safe to call
        repeatedly from the long-lived manager workflow.
        """
        from sqlalchemy import select

        from api_service.db.base import get_async_session_context
        from api_service.db.models import TemporalExecutionRecord

        unique_ids = list(
            dict.fromkeys(
                str(wf_id).strip()
                for wf_id in (workflow_ids or [])
                if str(wf_id or "").strip()
            )
        )
        orders: dict[str, dict[str, str]] = {}
        if not unique_ids:
            return {"orders": orders}

        def _iso_utc(value: datetime) -> str:
            if value.tzinfo is None:
                value = value.replace(tzinfo=UTC)
            return value.astimezone(UTC).isoformat()

        async with get_async_session_context() as session:
            stmt = select(
                TemporalExecutionRecord.workflow_id,
                TemporalExecutionRecord.scheduled_for,
                TemporalExecutionRecord.created_at,
            ).where(TemporalExecutionRecord.workflow_id.in_(unique_ids))
            result = await session.execute(stmt)
            for workflow_id, scheduled_for, created_at in result.all():
                entry: dict[str, str] = {}
                if scheduled_for is not None:
                    entry["scheduled_for"] = _iso_utc(scheduled_for)
                if created_at is not None:
                    entry["created_at"] = _iso_utc(created_at)
                orders[workflow_id] = entry

        return {"orders": orders}

    async def provider_profile_sync_slot_leases(
        self,
        *,
        runtime_id: str,
        leases: list[dict[str, Any]] | None = None,
        action: str = "load",
        writer_generation: int | None = None,
    ) -> dict[str, Any]:
        """Own every durable transition of the Provider Profile lease ledger.

        MoonLadderStudios/MoonMind#3883: this Activity is the single
        persistence owner for the typed lease contract. A row's ``lease_state``
        and ``fencing_generation`` — not an in-memory reservation, a log line
        or a swallowed exception — decide whether a slot is spent.

        **load**: return every row that still spends a slot (``held`` and
            ``cleanup_requested``), the runtime's fencing high-water mark, rows
            whose state the contract does not know (``unreconciled``), and
            identity disagreements between live rows (``conflicts``). Unknown
            state and index disagreement are reported, never silently dropped.

        **describe**: return the authoritative row for one lease ID. This is
            how an ambiguous write outcome (a timeout that may have committed)
            is reconciled without deleting a possibly live grant.

        **grant**: grant-or-get for one row. A retry that matches the complete
            immutable identity and the acquired admission generations returns
            the committed row; conflicting reuse of a live identity fails
            without creating another unit of authority.

        **bind_plan**: bind an unlaunched pool-selected execution grant to its
            compiled plan, preserving the acquired lease, scope and expiry.

        **release_one** / **request_cleanup** / **heartbeat**: fenced state
            transitions that return an explicit
            :class:`~moonmind.provider_profiles.lease_client.LeaseTransitionOutcome`.

        **save**: the pre-incremental runtime-wide snapshot rewrite, retained
            only for histories recorded before the incremental contract. It
            carries a writer generation so a retained old snapshot writer
            cannot delete leases a newer writer granted.

        **purge_released**: reap release tombstones past the redelivery
            horizon so the table stays bounded.
        """
        from datetime import datetime, timezone

        from sqlalchemy import delete, select

        from api_service.db.base import get_async_session_context
        from api_service.db.models import ProviderProfileSlotLease
        from moonmind.provider_profiles.lease_client import (
            ACTIVE_DURABLE_LEASE_STATES,
            KNOWN_DURABLE_LEASE_STATES,
            DurableLeaseState,
            LeaseTransitionOutcome,
        )

        def _parse_lease_time(value: Any) -> Any:
            if not value:
                return None
            try:
                return datetime.fromisoformat(str(value))
            except (ValueError, TypeError):
                return None

        def _int_or_zero(value: Any) -> int:
            try:
                return int(value or 0)
            except (TypeError, ValueError):
                return 0

        def _row_state(row: Any) -> str:
            # A pre-contract row has no state column value; it predates the
            # tombstone contract and is therefore still held.
            return str(getattr(row, "lease_state", None) or DurableLeaseState.HELD.value)

        def _row_identity(row: Any) -> dict[str, Any]:
            """The compact, non-secret identity one lease row asserts."""

            metadata = getattr(row, "safe_metadata_json", None)
            return {
                "lease_id": row.lease_id,
                "workflow_id": row.workflow_id,
                "profile_id": row.profile_id,
                "owner_id": row.owner_id,
                "owner_kind": getattr(row, "owner_kind", None),
                "purpose": row.purpose,
                "compatibility_class": getattr(row, "compatibility_class", None),
                "capacity_scope_ref": getattr(row, "capacity_scope_ref", None),
                "scope_generation": getattr(row, "scope_generation", None),
                "credential_generation": getattr(row, "credential_generation", None),
                "execution_plan_ref": getattr(row, "execution_plan_ref", None),
                "lease_state": _row_state(row),
                "fencing_generation": _int_or_zero(
                    getattr(row, "fencing_generation", None)
                ),
                "evidence_identity": (
                    str(metadata.get("evidenceIdentity") or "")
                    if isinstance(metadata, dict)
                    else ""
                ),
            }

        async def _lease_row(session: Any, lease_id: str, *, lock: bool = False) -> Any:
            """Resolve one lease row inside the runtime that issued it.

            MoonLadderStudios/MoonMind#3883: lease identity is runtime-scoped.
            A pre-contract row backfills ``lease_id`` from ``workflow_id``, so
            two runtime families can name the same lease; resolving without the
            runtime would hand one runtime's transition the other runtime's row
            and report a permanent identity conflict to its real holder.
            """

            statement = select(ProviderProfileSlotLease).where(
                ProviderProfileSlotLease.runtime_id == runtime_id,
                ProviderProfileSlotLease.lease_id == lease_id,
            )
            return (await session.execute(statement.with_for_update() if lock else statement)).scalars().first()

        def _admission_generation_conflict(
            row: Any, payload: dict[str, Any]
        ) -> bool:
            """Whether a retry names different admission authority than the row.

            The scope and credential generations, the capacity scope and the
            execution plan are the admission authority a grant was made
            against. A retry that quotes different ones is not the same grant,
            so it may not inherit the committed row.
            """

            for column, keys in (
                ("capacity_scope_ref", ("capacity_scope_ref", "capacityScopeRef")),
                ("execution_plan_ref", ("executionPlanRef", "execution_plan_ref")),
            ):
                incoming = ""
                for key in keys:
                    if payload.get(key):
                        incoming = str(payload[key])
                        break
                existing = str(getattr(row, column, "") or "")
                if incoming and existing and incoming != existing:
                    return True
            for column, keys in (
                ("scope_generation", ("scope_generation", "scopeGeneration")),
                (
                    "credential_generation",
                    ("credential_generation", "credentialGeneration"),
                ),
            ):
                incoming_raw = None
                for key in keys:
                    if payload.get(key) is not None:
                        incoming_raw = payload[key]
                        break
                existing_raw = getattr(row, column, None)
                if incoming_raw is None or existing_raw is None:
                    continue
                if _int_or_zero(incoming_raw) != _int_or_zero(existing_raw):
                    return True
            return False

        def _transition_identity_conflict(row: Any, payload: dict[str, Any]) -> bool:
            """Whether a transition names a different lease than the row."""

            for column, keys in (
                ("runtime_id", ("runtime_id",)),
                ("profile_id", ("profile_id", "profileId")),
                ("owner_id", ("owner_id", "ownerId")),
            ):
                incoming = ""
                for key in keys:
                    if payload.get(key):
                        incoming = str(payload[key])
                        break
                if not incoming:
                    continue
                existing = str(getattr(row, column, "") or "")
                if existing and existing != incoming:
                    return True
            return False

        async with get_async_session_context() as session:
            if action == "load":
                from sqlalchemy import func as _func
                from sqlalchemy import or_ as _or_

                # Indexed query on the runtime, narrowed to the states that
                # still spend a slot. A released row is never resurrected and
                # a pre-contract NULL state is still held.
                active_states = sorted(ACTIVE_DURABLE_LEASE_STATES)
                stmt = select(ProviderProfileSlotLease).where(
                    ProviderProfileSlotLease.runtime_id == runtime_id,
                    _or_(
                        ProviderProfileSlotLease.lease_state.in_(active_states),
                        ProviderProfileSlotLease.lease_state.is_(None),
                    ),
                )
                result = await session.execute(stmt)
                rows: list[Any] = list(result.scalars().all())
                # The fencing high-water mark survives released leases:
                # tombstoned rows keep their generation so a fresh manager
                # that finds no live rows still resumes above every number
                # it ever issued instead of reissuing generation 1.
                max_generation = (
                    await session.execute(
                        select(
                            _func.max(ProviderProfileSlotLease.fencing_generation)
                        ).where(ProviderProfileSlotLease.runtime_id == runtime_id)
                    )
                ).scalar() or 0

                # A state outside the contract is not free capacity and not a
                # row to drop: it is reconciliation work that blocks admission.
                unreconciled = [
                    _row_identity(row)
                    for row in (
                        await session.execute(
                            select(ProviderProfileSlotLease).where(
                                ProviderProfileSlotLease.runtime_id == runtime_id,
                                ProviderProfileSlotLease.lease_state.is_not(None),
                                ProviderProfileSlotLease.lease_state.not_in(
                                    sorted(KNOWN_DURABLE_LEASE_STATES)
                                ),
                            )
                        )
                    )
                    .scalars()
                    .all()
                ]

                # Index disagreement is detected, never silently merged: two
                # live rows that claim the same lease owner are two authorities
                # for one identity, and nothing in the schema forbids it.
                #
                # MoonLadderStudios/MoonMind#3883: uniqueness is checked on
                # lease and owner identity only. The owning workflow is an
                # identity for a workflow-owned lease — the partial unique index
                # enforces that — but an Activity-owned step legitimately binds
                # several Provider Profiles from one runtime, each with its own
                # owner ID and the same owning workflow recorded for liveness.
                # Treating that repeat as a durable conflict would refuse to
                # restart the manager on evidence of supported concurrency.
                conflicts: list[dict[str, Any]] = []
                seen: dict[str, Any] = {}
                for row in rows:
                    key = str(getattr(row, "owner_id", "") or "")
                    if not key:
                        continue
                    previous = seen.get(key)
                    if previous is None:
                        seen[key] = row
                        continue
                    if str(previous.lease_id or "") == str(row.lease_id or ""):
                        continue
                    conflicts.append(
                        {
                            "field": "owner_id",
                            "value": key,
                            "leases": [
                                _row_identity(previous),
                                _row_identity(row),
                            ],
                        }
                    )

                leases_data = [
                    {
                        "workflow_id": row.workflow_id,
                        "profile_id": row.profile_id,
                        "granted_at": row.granted_at.isoformat()
                        if row.granted_at
                        else None,
                        "leaseId": row.lease_id or row.workflow_id,
                        "ownerId": row.owner_id or row.workflow_id,
                        "ownerKind": getattr(row, "owner_kind", None),
                        "purpose": row.purpose,
                        "ownerIsWorkflow": row.owner_is_workflow,
                        "stepExecutionId": row.step_execution_id,
                        "oauthSessionId": row.oauth_session_id,
                        "idempotencyKey": row.idempotency_key,
                        # MoonLadderStudios/MoonMind#3880: the admitted-capacity
                        # fence must survive a manager restart, so the durable
                        # row returns it with the rest of the lease identity.
                        "executionPlanRef": row.execution_plan_ref,
                        "credentialGeneration": row.credential_generation,
                        # MoonLadderStudios/MoonMind#3883: the compatibility
                        # class and the acquired scope generation are part of
                        # the same identity. Restoring a narrower legacy-shaped
                        # view would rebuild authority the ledger never granted.
                        "compatibilityClass": getattr(row, "compatibility_class", None),
                        "capacityScopeRef": getattr(row, "capacity_scope_ref", None),
                        "scopeGeneration": getattr(row, "scope_generation", None),
                        "leaseState": _row_state(row),
                        "heartbeatAt": row.heartbeat_at.isoformat()
                        if getattr(row, "heartbeat_at", None)
                        else None,
                        # MoonLadderStudios/MoonMind#3879: the grant generation
                        # and the compact evidence identity are part of the
                        # lease contract, so a manager restart restores the
                        # authority it actually granted rather than a lease
                        # that any stale release could free.
                        "fencingGeneration": row.fencing_generation,
                        "safeMetadata": row.safe_metadata_json,
                        "expiresAt": row.expires_at.isoformat()
                        if row.expires_at
                        else None,
                    }
                    for row in rows
                ]
                return {
                    "leases": leases_data,
                    "max_fencing_generation": int(max_generation or 0),
                    "unreconciled": unreconciled,
                    "conflicts": conflicts,
                }

            elif action == "describe":
                payload = (leases or [{}])[0]
                lease_id = str(
                    payload.get("lease_id") or payload.get("leaseId") or ""
                ).strip()
                if not lease_id:
                    return {"error": "describe requires lease_id"}
                row = await _lease_row(session, lease_id)
                if row is None:
                    return {"found": False, "lease_id": lease_id}
                return {"found": True, "lease": _row_identity(row)}

            elif action == "save":
                # Snapshot semantics: delete the rows for this runtime, then
                # bulk-insert only the leases currently held in memory.
                # This prevents stale rows from accumulating when leases
                # disappear from memory (eviction, verify, release).
                #
                # MoonLadderStudios/MoonMind#3883: a retained pre-incremental
                # writer must not delete authority a newer writer granted. The
                # barrier is durable row state, not a patch marker in one
                # workflow history: rows fenced above the snapshot writer's own
                # high-water generation are preserved untouched.
                #
                # A payload recorded before this contract carries no generation
                # at all. That is a *zero* high-water mark, not permission to
                # delete the runtime: every positive-generation row belongs to a
                # writer this snapshot cannot fence, so only the rows the
                # snapshot itself re-states are replaced.
                from sqlalchemy import func as _save_func
                from sqlalchemy import or_ as _save_or_

                barrier = _int_or_zero(writer_generation)
                snapshot_lease_ids = set()
                snapshot_workflow_ids = set()
                for lease in leases or []:
                    snapshot_workflow_id = str(lease.get("workflow_id") or "")
                    if not snapshot_workflow_id or not lease.get("profile_id"):
                        continue
                    snapshot_workflow_ids.add(snapshot_workflow_id)
                    snapshot_lease_ids.add(
                        str(lease.get("leaseId") or snapshot_workflow_id)
                    )
                if barrier > 0:
                    fenced_out = ProviderProfileSlotLease.fencing_generation <= barrier
                else:
                    fenced_out = _save_or_(
                        ProviderProfileSlotLease.fencing_generation <= 0,
                        # A pre-contract row can still carry a NULL lease_id;
                        # coalescing keeps the predicate three-valued-logic
                        # free so "preserved" and "deleted" stay complements.
                        _save_func.coalesce(
                            ProviderProfileSlotLease.lease_id,
                            ProviderProfileSlotLease.workflow_id,
                        ).in_(snapshot_lease_ids),
                        ProviderProfileSlotLease.workflow_id.in_(
                            snapshot_workflow_ids
                        ),
                    )
                preserved = int(
                    (
                        await session.execute(
                            select(_save_func.count())
                            .select_from(ProviderProfileSlotLease)
                            .where(
                                ProviderProfileSlotLease.runtime_id == runtime_id,
                                ~fenced_out,
                            )
                        )
                    ).scalar()
                    or 0
                )
                delete_stmt = delete(ProviderProfileSlotLease).where(
                    ProviderProfileSlotLease.runtime_id == runtime_id,
                    fenced_out,
                )
                await session.execute(delete_stmt)
                saved_count = 0
                for lease in leases or []:
                    workflow_id = lease.get("workflow_id")
                    profile_id = lease.get("profile_id")
                    if not workflow_id or not profile_id:
                        continue
                    # Preserve the original grant timestamp when provided.
                    granted_at_str = lease.get("granted_at")
                    if granted_at_str:
                        try:
                            granted_at = datetime.fromisoformat(granted_at_str)
                        except (ValueError, TypeError):
                            granted_at = datetime.now(timezone.utc)
                    else:
                        granted_at = datetime.now(timezone.utc)
                    expires_at = None
                    expires_at_str = lease.get("expiresAt")
                    if expires_at_str:
                        try:
                            expires_at = datetime.fromisoformat(expires_at_str)
                        except (ValueError, TypeError):
                            expires_at = None
                    new_lease = ProviderProfileSlotLease(
                        runtime_id=runtime_id,
                        workflow_id=workflow_id,
                        profile_id=profile_id,
                        granted_at=granted_at,
                        lease_id=lease.get("leaseId") or workflow_id,
                        owner_id=lease.get("ownerId") or workflow_id,
                        purpose=lease.get("purpose") or "execution_direct",
                        owner_is_workflow=lease.get("ownerIsWorkflow", True) is not False,
                        step_execution_id=lease.get("stepExecutionId"),
                        oauth_session_id=lease.get("oauthSessionId"),
                        idempotency_key=lease.get("idempotencyKey"),
                        execution_plan_ref=lease.get("executionPlanRef"),
                        credential_generation=lease.get("credentialGeneration"),
                        # MoonLadderStudios/MoonMind#3879: the snapshot rewrite
                        # must carry the grant generation and the compact
                        # evidence identity forward. Rewriting a surviving lease
                        # without them would silently unfence it, and any stale
                        # release could then free its holder.
                        fencing_generation=int(
                            lease.get("fencingGeneration") or 1
                        ),
                        safe_metadata_json=(
                            {"evidenceIdentity": str(lease["evidenceIdentity"])}
                            if lease.get("evidenceIdentity")
                            else None
                        ),
                        expires_at=expires_at,
                    )
                    session.add(new_lease)
                    saved_count += 1
                await session.commit()
                return {"saved": saved_count, "preserved": preserved}

            elif action == "remove":
                workflow_id = leases[0].get("workflow_id") if leases else None
                if not workflow_id:
                    return {"removed": False}
                await session.execute(
                    delete(ProviderProfileSlotLease).where(
                        ProviderProfileSlotLease.runtime_id == runtime_id,
                        ProviderProfileSlotLease.workflow_id == workflow_id,
                    )
                )
                await session.commit()
                return {"removed": True}

            elif action == "prepare_pool_plan":
                from api_service.services.native_pool_execution_plan import prepare_selected_pool_plan

                return await prepare_selected_pool_plan(session, runtime_id=runtime_id, payload=(leases or [{}])[0])

            elif action == "bind_plan":
                from moonmind.provider_profiles.plan_handoff import bind_selected_pool_plan

                payload = (leases or [{}])[0]
                row = await _lease_row(session, str(payload.get("lease_id") or ""), lock=True)
                result = bind_selected_pool_plan(row, payload, runtime_id=runtime_id)
                if result.get("bound") and not result.get("duplicate"):
                    await session.commit()
                return result

            elif action == "grant":
                payload = (leases or [{}])[0]
                lease_id = str(payload.get("lease_id") or payload.get("leaseId") or "").strip()
                if not lease_id:
                    return {"error": "grant requires lease_id"}
                incoming_purpose = str(
                    payload.get("purpose") or "execution_direct"
                )
                incoming_compatibility = str(
                    payload.get("compatibility_class")
                    or payload.get("compatibilityClass")
                    or incoming_purpose
                )
                incoming_metadata = payload.get("safe_metadata")
                incoming_identity = (
                    str(incoming_metadata.get("evidenceIdentity") or "")
                    if isinstance(incoming_metadata, dict)
                    else ""
                )
                existing = await _lease_row(session, lease_id)
                if existing is not None:
                    if (
                        str(existing.runtime_id) != str(runtime_id)
                        or str(existing.profile_id) != str(payload.get("profile_id") or "")
                        or str(existing.owner_id or "") != str(payload.get("owner_id") or payload.get("ownerId") or "")
                    ):
                        return {"error": "lease identity conflict"}
                    incoming_fence = _int_or_zero(payload.get("fencing_generation"))
                    if incoming_fence <= 0:
                        # A grant without a generation predates fenced grants;
                        # keep the legacy duplicate acknowledgement.
                        return {"granted": True, "duplicate": True}
                    existing_state = _row_state(existing)
                    existing_live = existing_state in ACTIVE_DURABLE_LEASE_STATES
                    existing_metadata = existing.safe_metadata_json
                    existing_identity = (
                        str(existing_metadata.get("evidenceIdentity") or "")
                        if isinstance(existing_metadata, dict)
                        else ""
                    )
                    existing_fence = _int_or_zero(existing.fencing_generation)
                    existing_compatibility = str(
                        getattr(existing, "compatibility_class", None) or ""
                    )
                    if (
                        existing_live
                        and existing_fence == incoming_fence
                        and str(existing.purpose or "") == incoming_purpose
                        and existing_identity == incoming_identity
                        and (
                            not existing_compatibility
                            or existing_compatibility == incoming_compatibility
                        )
                        and not _admission_generation_conflict(existing, payload)
                    ):
                        # An idempotent retry of the same grant: the complete
                        # grant identity matches, so no new authority is made.
                        return {"granted": True, "duplicate": True}
                    if incoming_fence < existing_fence:
                        # The persisted row is newer than the request. Replacing
                        # it would downgrade the fence, so fail closed and let
                        # the caller roll its in-memory reservation back.
                        return {"error": "lease fencing regression"}
                    if existing_live and (
                        str(existing.purpose or "") != incoming_purpose
                        or (
                            existing_compatibility
                            and existing_compatibility != incoming_compatibility
                        )
                        or (existing_identity and existing_identity != incoming_identity)
                        or _admission_generation_conflict(existing, payload)
                    ):
                        # Conflicting reuse of an identity that is still live.
                        # Replacing it here would hand a second purpose, plan
                        # or admission generation the same authority, so this
                        # fails without creating another unit.
                        return {"error": "lease identity conflict"}
                    # The row is stale — a tombstoned release, or the same
                    # identity re-granted under a newer generation. Atomically
                    # replace it instead of reporting durable success for
                    # authority the row does not describe.
                    await session.delete(existing)
                    await session.flush()
                    replaced_stale_row = True
                else:
                    replaced_stale_row = False
                owner_is_workflow = payload.get("ownerIsWorkflow", True) is not False
                new_lease = ProviderProfileSlotLease(
                    runtime_id=runtime_id,
                    workflow_id=str(payload.get("workflow_id") or lease_id),
                    profile_id=str(payload.get("profile_id") or ""),
                    lease_id=lease_id,
                    owner_id=str(payload.get("owner_id") or payload.get("ownerId") or lease_id),
                    owner_kind=str(
                        payload.get("owner_kind")
                        or payload.get("ownerKind")
                        or ("workflow" if owner_is_workflow else "activity")
                    ),
                    purpose=incoming_purpose,
                    compatibility_class=incoming_compatibility,
                    owner_is_workflow=owner_is_workflow,
                    step_execution_id=payload.get("stepExecutionId"),
                    oauth_session_id=payload.get("oauthSessionId"),
                    idempotency_key=payload.get("idempotencyKey"),
                    execution_plan_ref=payload.get("executionPlanRef"),
                    capacity_scope_ref=payload.get("capacity_scope_ref"),
                    scope_generation=int(payload.get("scope_generation") or 1),
                    credential_generation=payload.get("credential_generation"),
                    lease_state=str(
                        payload.get("lease_state") or DurableLeaseState.HELD.value
                    ),
                    fencing_generation=int(payload.get("fencing_generation") or 1),
                    safe_metadata_json=payload.get("safe_metadata"),
                    expires_at=_parse_lease_time(payload.get("expiresAt")),
                    heartbeat_at=_parse_lease_time(payload.get("heartbeatAt")),
                )
                session.add(new_lease)
                await session.commit()
                if replaced_stale_row:
                    return {"granted": True, "duplicate": True, "replaced": True}
                return {"granted": True, "duplicate": False}

            elif action == "heartbeat":
                payload = (leases or [{}])[0]
                lease_id = str(payload.get("lease_id") or "").strip()
                if not lease_id:
                    return {"error": "heartbeat requires lease_id"}
                expected_fence = _int_or_zero(payload.get("fencing_generation"))
                row = await _lease_row(session, lease_id)
                if row is None:
                    return {"heartbeat": False, "stale": True}
                if _row_state(row) not in ACTIVE_DURABLE_LEASE_STATES:
                    return {"heartbeat": False, "stale": True}
                if expected_fence and int(row.fencing_generation) != expected_fence:
                    return {"heartbeat": False, "stale": True}
                row.heartbeat_at = _parse_lease_time(payload.get("heartbeatAt")) or datetime.now(timezone.utc)
                await session.commit()
                return {"heartbeat": True}

            elif action == "request_cleanup":
                # MoonLadderStudios/MoonMind#1089: expiry and terminal owner
                # state request resource cleanup. The slot stays spent, because
                # the credential consumer this lease authorized may still be
                # running; only proven-terminal ownership releases it.
                payload = (leases or [{}])[0]
                lease_id = str(payload.get("lease_id") or "").strip()
                if not lease_id:
                    return {"error": "request_cleanup requires lease_id"}
                expected_fence = _int_or_zero(payload.get("fencing_generation"))
                row = await _lease_row(session, lease_id)
                if row is None:
                    # No durable authority exists under this identity, so
                    # there is no spent slot to keep. This reconciles ledger
                    # state only — a missing row is never positive evidence
                    # that a physical consumer stopped.
                    return {
                        "outcome": LeaseTransitionOutcome.ALREADY_RELEASED.value,
                        "cleanup_requested": False,
                    }
                if _transition_identity_conflict(row, payload):
                    return {
                        "outcome": LeaseTransitionOutcome.CONFLICT.value,
                        "cleanup_requested": False,
                        "error": "lease identity conflict",
                    }
                if expected_fence and _int_or_zero(row.fencing_generation) != expected_fence:
                    return {
                        "outcome": LeaseTransitionOutcome.STALE.value,
                        "cleanup_requested": False,
                    }
                state = _row_state(row)
                if state == DurableLeaseState.RELEASED.value:
                    return {
                        "outcome": LeaseTransitionOutcome.ALREADY_RELEASED.value,
                        "cleanup_requested": False,
                    }
                if state != DurableLeaseState.CLEANUP_REQUESTED.value:
                    row.lease_state = DurableLeaseState.CLEANUP_REQUESTED.value
                metadata = dict(row.safe_metadata_json or {})
                reason = str(payload.get("reason") or "lease_expired")
                if metadata.get("cleanupReason") != reason:
                    metadata["cleanupReason"] = reason
                # Reassign rather than mutate in place: a JSON column only
                # records a change the ORM can see.
                row.safe_metadata_json = metadata
                await session.commit()
                return {
                    "outcome": LeaseTransitionOutcome.CLEANUP_REQUESTED.value,
                    "cleanup_requested": True,
                }

            elif action == "release_one":
                # MoonLadderStudios/MoonMind#1089: this transition serves the
                # owner's own release (the holder stopping itself). It must
                # not be used for terminal-owner reclamation: a terminal
                # workflow or NOT_FOUND lookup is never teardown evidence, so
                # the manager requests cleanup there and only completes the
                # release through "release_verified" below.
                payload = (leases or [{}])[0]
                lease_id = str(payload.get("lease_id") or "").strip()
                if not lease_id:
                    return {"error": "release_one requires lease_id"}
                expected_fence = _int_or_zero(payload.get("fencing_generation"))
                row = await _lease_row(session, lease_id)
                if row is None:
                    return {
                        "released": True,
                        "duplicate": True,
                        "outcome": LeaseTransitionOutcome.ALREADY_RELEASED.value,
                    }
                if _transition_identity_conflict(row, payload):
                    return {
                        "released": False,
                        "outcome": LeaseTransitionOutcome.CONFLICT.value,
                        "error": "lease identity conflict",
                    }
                if expected_fence and _int_or_zero(row.fencing_generation) != expected_fence:
                    return {
                        "released": False,
                        "stale": True,
                        "outcome": LeaseTransitionOutcome.STALE.value,
                    }
                if _row_state(row) == DurableLeaseState.RELEASED.value:
                    return {
                        "released": True,
                        "duplicate": True,
                        "outcome": LeaseTransitionOutcome.ALREADY_RELEASED.value,
                    }
                # Tombstone instead of deleting: the row's fencing generation
                # remains the runtime's high-water evidence, so a fresh
                # manager that finds no live rows still resumes above every
                # number it ever issued. Tombstones are excluded from "load"
                # and reaped by "purge_released" after the redelivery horizon.
                row.lease_state = DurableLeaseState.RELEASED.value
                row.released_at = datetime.now(timezone.utc)
                reason = str(payload.get("reason") or "").strip()
                if reason:
                    metadata = dict(row.safe_metadata_json or {})
                    metadata["releaseReason"] = reason
                    if payload.get("cleanup_requested"):
                        metadata["cleanupRequested"] = True
                    row.safe_metadata_json = metadata
                await session.commit()
                return {
                    "released": True,
                    "outcome": LeaseTransitionOutcome.RELEASED.value,
                }

            elif action == "release_verified":
                # MoonLadderStudios/MoonMind#1089: complete a durably
                # requested cleanup from positive teardown evidence. Only a
                # row already in the capacity-consuming ``cleanup_requested``
                # state may transition here, quoting the acquired fence, with
                # ``teardown_evidence.consumer_stopped`` asserted by the
                # designated cleanup owner (the existing AgentRun, runtime
                # realizer, or janitor — never a new cleanup engine). A
                # database tombstone, an accepted cancellation, a lease
                # timeout, a terminal workflow, or a cleared browser panel is
                # not teardown evidence and cannot satisfy this transition.
                payload = (leases or [{}])[0]
                lease_id = str(payload.get("lease_id") or "").strip()
                if not lease_id:
                    return {"error": "release_verified requires lease_id"}
                expected_fence = _int_or_zero(payload.get("fencing_generation"))
                row = await _lease_row(session, lease_id)
                if row is None:
                    # The tombstone already came back through a prior
                    # verified release. This reconciles ledger state, not
                    # physical teardown: a missing row is never proof that a
                    # consumer stopped.
                    return {
                        "released": True,
                        "duplicate": True,
                        "outcome": LeaseTransitionOutcome.ALREADY_RELEASED.value,
                    }
                if _transition_identity_conflict(row, payload):
                    return {
                        "released": False,
                        "outcome": LeaseTransitionOutcome.CONFLICT.value,
                        "error": "lease identity conflict",
                    }
                if expected_fence and _int_or_zero(row.fencing_generation) != expected_fence:
                    return {
                        "released": False,
                        "stale": True,
                        "outcome": LeaseTransitionOutcome.STALE.value,
                    }
                if _row_state(row) == DurableLeaseState.RELEASED.value:
                    return {
                        "released": True,
                        "duplicate": True,
                        "outcome": LeaseTransitionOutcome.ALREADY_RELEASED.value,
                    }
                if _row_state(row) != DurableLeaseState.CLEANUP_REQUESTED.value:
                    # Releasing here would skip the cleanup-request ordering
                    # and free a consumer that may still be running. The
                    # holder stopping itself releases through "release_one".
                    return {
                        "released": False,
                        "outcome": LeaseTransitionOutcome.CONFLICT.value,
                        "error": "cleanup not requested",
                    }
                evidence = payload.get("teardown_evidence")
                if (
                    not isinstance(evidence, dict)
                    or evidence.get("consumer_stopped") is not True
                ):
                    return {
                        "released": False,
                        "outcome": LeaseTransitionOutcome.CONFLICT.value,
                        "error": "teardown evidence required",
                    }
                # Tombstone instead of deleting: the row's fencing generation
                # remains the runtime's high-water evidence, so a fresh
                # manager that finds no live rows still resumes above every
                # number it ever issued. Tombstones are excluded from "load"
                # and reaped by "purge_released" after the redelivery horizon.
                row.lease_state = DurableLeaseState.RELEASED.value
                row.released_at = datetime.now(timezone.utc)
                metadata = dict(row.safe_metadata_json or {})
                reason = str(payload.get("reason") or "").strip()
                if reason:
                    metadata["releaseReason"] = reason
                # The verified-teardown marker is what lets "purge_released"
                # tell a completed cleanup obligation from one whose physical
                # teardown was never confirmed.
                metadata["cleanupVerified"] = True
                verified_by = (
                    evidence.get("verified_by")
                    if isinstance(evidence.get("verified_by"), str)
                    else ""
                )
                if verified_by.strip():
                    metadata["verifiedBy"] = verified_by.strip()
                row.safe_metadata_json = metadata
                await session.commit()
                return {
                    "released": True,
                    "outcome": LeaseTransitionOutcome.RELEASED.value,
                }

            elif action == "purge_released":
                payload = (leases or [{}])[0]
                try:
                    older_than_seconds = int(
                        payload.get("older_than_seconds") or 30 * 24 * 3600
                    )
                except (TypeError, ValueError):
                    older_than_seconds = 30 * 24 * 3600
                horizon = datetime.now(timezone.utc) - timedelta(
                    seconds=max(3600, older_than_seconds)
                )
                # MoonLadderStudios/MoonMind#1089: a release tombstone that
                # records an owed cleanup without a verified teardown is the
                # only remaining evidence of an unresolved physical-cleanup
                # obligation. Ordinary retention must not purge it — a missing
                # row is never proof that a consumer stopped. Only tombstones
                # whose cleanup was verified (or that never owed one) are
                # reaped; the retained count is reported for operator
                # diagnostics.
                candidates = (
                    await session.execute(
                        select(ProviderProfileSlotLease).where(
                            ProviderProfileSlotLease.runtime_id == runtime_id,
                            ProviderProfileSlotLease.lease_state
                            == DurableLeaseState.RELEASED.value,
                            ProviderProfileSlotLease.released_at.is_not(None),
                            ProviderProfileSlotLease.released_at < horizon,
                        )
                    )
                ).scalars().all()
                deletable_ids: list[Any] = []
                retained_unresolved = 0
                for candidate in candidates:
                    # Re-check the horizon predicates in Python: the SELECT
                    # already narrows to past-horizon tombstones, and the
                    # partition below must never widen that set back out.
                    if _row_state(candidate) != DurableLeaseState.RELEASED.value:
                        continue
                    candidate_released_at = getattr(
                        candidate, "released_at", None
                    )
                    if candidate_released_at is None:
                        continue
                    if candidate_released_at.tzinfo is None:
                        candidate_released_at = candidate_released_at.replace(
                            tzinfo=timezone.utc
                        )
                    if candidate_released_at >= horizon:
                        continue
                    candidate_metadata = getattr(
                        candidate, "safe_metadata_json", None
                    )
                    if (
                        isinstance(candidate_metadata, dict)
                        and candidate_metadata.get("cleanupRequested")
                        and not candidate_metadata.get("cleanupVerified")
                    ):
                        retained_unresolved += 1
                        continue
                    deletable_ids.append(candidate.id)
                purged = 0
                if deletable_ids:
                    purged = (
                        await session.execute(
                            delete(ProviderProfileSlotLease).where(
                                ProviderProfileSlotLease.runtime_id == runtime_id,
                                ProviderProfileSlotLease.id.in_(deletable_ids),
                            )
                        )
                    ).rowcount or 0
                    await session.commit()
                return {
                    "purged": int(purged),
                    "retained_unresolved_cleanup": int(retained_unresolved),
                }

            elif action == "list_active":
                scope_filter = None
                if leases:
                    scope_filter = str((leases[0] or {}).get("capacity_scope_ref") or "").strip() or None
                stmt = select(ProviderProfileSlotLease).where(
                    ProviderProfileSlotLease.runtime_id == runtime_id
                )
                if scope_filter:
                    stmt = stmt.where(ProviderProfileSlotLease.capacity_scope_ref == scope_filter)
                result = await session.execute(stmt)
                rows = result.scalars().all()
                return {
                    "leases": [
                        {
                            "lease_id": row.lease_id,
                            "workflow_id": row.workflow_id,
                            "profile_id": row.profile_id,
                            "owner_id": row.owner_id,
                            "lease_state": row.lease_state,
                            "fencing_generation": row.fencing_generation,
                            "capacity_scope_ref": row.capacity_scope_ref,
                        }
                        for row in rows
                    ]
                }

            else:
                return {"error": f"Unknown action: {action}"}

    async def oauth_session_ensure_volume(
        self,
        request: Any = None,
        /,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Delegate to standalone ``oauth_session.ensure_volume`` activity."""
        from moonmind.workflows.temporal.activities.oauth_session_activities import (
            oauth_session_ensure_volume as _ensure_volume,
        )

        payload = request if isinstance(request, dict) else dict(kwargs)
        return await _ensure_volume(payload)

    async def oauth_session_start_auth_runner(
        self,
        request: Any = None,
        /,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Delegate to standalone ``oauth_session.start_auth_runner`` activity."""
        from moonmind.workflows.temporal.activities.oauth_session_activities import (
            oauth_session_start_auth_runner as _start_auth_runner,
        )

        payload = request if isinstance(request, dict) else dict(kwargs)
        return await _start_auth_runner(payload)

    async def oauth_session_update_terminal_session(
        self,
        request: Any = None,
        /,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Delegate to standalone ``oauth_session.update_terminal_session`` activity."""
        from moonmind.workflows.temporal.activities.oauth_session_activities import (
            oauth_session_update_terminal_session as _update_terminal_session,
        )

        payload = request if isinstance(request, dict) else dict(kwargs)
        return await _update_terminal_session(payload)

    async def oauth_session_stop_auth_runner(
        self,
        request: Any = None,
        /,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Delegate to standalone ``oauth_session.stop_auth_runner`` activity."""
        from moonmind.workflows.temporal.activities.oauth_session_activities import (
            oauth_session_stop_auth_runner as _stop_auth_runner,
        )

        payload = request if isinstance(request, dict) else dict(kwargs)
        return await _stop_auth_runner(payload)

    async def oauth_session_update_status(
        self,
        request: Any = None,
        /,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Delegate to standalone ``oauth_session.update_status`` activity."""
        from moonmind.workflows.temporal.activities.oauth_session_activities import (
            oauth_session_update_status as _update_status,
        )

        payload = request if isinstance(request, dict) else dict(kwargs)
        return await _update_status(payload)

    async def oauth_session_mark_failed(
        self,
        request: Any = None,
        /,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Delegate to standalone ``oauth_session.mark_failed`` activity."""
        from moonmind.workflows.temporal.activities.oauth_session_activities import (
            oauth_session_mark_failed as _mark_failed,
        )

        payload = request if isinstance(request, dict) else dict(kwargs)
        return await _mark_failed(payload)

    async def oauth_session_verify_volume(
        self,
        request: Any = None,
        /,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Delegate to standalone ``oauth_session.verify_volume`` activity."""
        from moonmind.workflows.temporal.activities.oauth_session_activities import (
            oauth_session_verify_volume as _verify_volume,
        )

        payload = request if isinstance(request, dict) else dict(kwargs)
        return await _verify_volume(payload)

    async def oauth_session_verify_cli_fingerprint(
        self,
        request: Any = None,
        /,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Delegate to standalone ``oauth_session.verify_cli_fingerprint`` activity."""
        from moonmind.workflows.temporal.activities.oauth_session_activities import (
            oauth_session_verify_cli_fingerprint as _verify_cli_fingerprint,
        )

        payload = request if isinstance(request, dict) else dict(kwargs)
        return await _verify_cli_fingerprint(payload)

    async def oauth_session_register_profile(
        self,
        request: Any = None,
        /,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Delegate to standalone ``oauth_session.register_profile`` activity."""
        from moonmind.workflows.temporal.activities.oauth_session_activities import (
            oauth_session_register_profile as _register_profile,
        )

        payload = request if isinstance(request, dict) else dict(kwargs)
        return await _register_profile(payload)

    async def oauth_session_cleanup_stale(
        self,
        request: Any = None,
        /,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Delegate to standalone ``oauth_session.cleanup_stale`` activity."""
        from moonmind.workflows.temporal.activities.oauth_session_cleanup import (
            oauth_session_cleanup_stale as _cleanup_stale,
        )

        payload = request if isinstance(request, dict) else dict(kwargs)
        return await _cleanup_stale(payload)
