import enum
import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any


def temporal_artifact_id(ref: str) -> str | None:
    """Resolve known Temporal artifact wire forms without granting access."""

    value = str(ref or "").strip()
    if value.startswith("artifact:"):
        value = value.removeprefix("artifact:").removeprefix("//")
    return value if re.fullmatch(r"art_[A-Za-z0-9_-]+", value) else None


def canonical_artifact_ref(ref: str) -> str:
    """Adapt Temporal IDs to the durable URI contract; retain other refs."""

    artifact_id = temporal_artifact_id(ref)
    return f"artifact://{artifact_id}" if artifact_id else str(ref or "").strip()


def durable_artifact_ref(value: Any) -> str | None:
    """Bound workflow evidence to artifact URIs or retained artifact IDs."""
    ref = str(value or "").strip()
    if ref.startswith("artifact://"):
        return ref
    if ref.startswith("art_"):
        return f"artifact://{ref}"
    return None


SAVED_WORK_DEPENDENCY_CONTENT_KINDS = {
    "application/vnd.moonmind.saved-work-manifest+json;version=1": "saved_work_manifest",
    "application/vnd.moonmind.managed-workspace-checkpoint-manifest+json;version=1": "checkpoint_manifest",
    "application/vnd.moonmind.step-execution-checkpoint+json;version=1": "step_execution_checkpoint",
}
SAVED_WORK_DEPENDENCY_KINDS = frozenset(SAVED_WORK_DEPENDENCY_CONTENT_KINDS.values())


class TemporalArtifactStorageBackend(str, enum.Enum):
    """Supported backing stores for Temporal artifact bytes."""
    S3 = "s3"
    LOCAL_FS = "local_fs"

class TemporalArtifactEncryption(str, enum.Enum):
    """Encryption mode metadata recorded for each artifact."""
    SSE_KMS = "sse-kms"
    SSE_S3 = "sse-s3"
    NONE = "none"
    ENVELOPE = "envelope"

class TemporalArtifactStatus(str, enum.Enum):
    """Lifecycle status for immutable Temporal artifacts."""
    PENDING_UPLOAD = "pending_upload"
    COMPLETE = "complete"
    FAILED = "failed"
    DELETED = "deleted"

class TemporalArtifactRetentionClass(str, enum.Enum):
    """Retention policy classes for Temporal artifact lifecycle management."""
    EPHEMERAL = "ephemeral"
    STANDARD = "standard"
    LONG = "long"
    PINNED = "pinned"

class TemporalArtifactRedactionLevel(str, enum.Enum):
    """Sensitivity/redaction classification for artifact reads."""
    NONE = "none"
    PREVIEW_ONLY = "preview_only"
    RESTRICTED = "restricted"

class TemporalArtifactUploadMode(str, enum.Enum):
    """Upload mode selected when creating an artifact session."""
    SINGLE_PUT = "single_put"
    MULTIPART = "multipart"


_MODEL_PROVENANCE_KEY_TERMS = frozenset({"model", "provider"})


def assert_model_agnostic_metadata(
    metadata: Mapping[str, Any] | None,
    *,
    field_name: str = "metadata",
) -> None:
    """Reject model/provider identity keys in provenance-like metadata."""

    if not metadata:
        return
    for path, _value in _walk_metadata(metadata):
        key = path[-1]
        normalized = "".join(
            character
            for character in str(key).lower()
            if character.isalnum()
        )
        if any(term in normalized for term in _MODEL_PROVENANCE_KEY_TERMS):
            dotted_path = ".".join(str(part) for part in path)
            raise ValueError(
                f"{field_name} must be model-agnostic; "
                f"model/provider provenance key {dotted_path!r} is not allowed"
            )


def _walk_metadata(
    value: Any,
    *,
    prefix: tuple[str, ...] = (),
) -> Iterator[tuple[tuple[str, ...], Any]]:
    if isinstance(value, Mapping):
        for key, child in value.items():
            path = (*prefix, str(key))
            yield path, child
            yield from _walk_metadata(child, prefix=path)
    elif isinstance(value, Sequence) and not isinstance(
        value,
        (str, bytes, bytearray),
    ):
        for index, child in enumerate(value):
            path = (*prefix, str(index))
            yield path, child
            yield from _walk_metadata(child, prefix=path)
