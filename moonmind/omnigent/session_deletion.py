"""Delete an Omnigent session only when MoonMind can prove what it saved.

Omnigent keeps the only other copy of a session's transcript, files and child
sessions, and deleting the session removes all of them. Operator cancellation,
the bridge's delete route and the janitor therefore share one path: a capture
commits a receipt to the bridge row, and the session is deleted only while that
receipt is complete, its artifacts are readable, and the session has not moved
on since. The request to delete is recorded first, so a lost acknowledgement is
settled by looking for the session instead of by trusting the error.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from moonmind.omnigent.bridge_artifacts import last_session_item_id
from moonmind.workflows.adapters.omnigent_client import OmnigentClientError

if TYPE_CHECKING:
    from moonmind.omnigent.bridge_artifacts import (
        OmnigentArtifactGateway,
        OmnigentCaptureBundle,
    )
    from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore
    from moonmind.workflows.adapters.omnigent_client import OmnigentHttpClient


class CaptureReceipt(BaseModel):
    """What one capture durably saved for one provider session."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid", frozen=True)

    schema_version: Literal["moonmind.omnigent.capture-receipt.v1"] = Field(
        "moonmind.omnigent.capture-receipt.v1", alias="schemaVersion"
    )
    session_id: str = Field(alias="omnigentSessionId", min_length=1)
    missing_evidence: tuple[str, ...] = Field(alias="missingEvidence")
    capture_manifest_ref: str = Field("", alias="captureManifestRef")
    final_snapshot_ref: str = Field("", alias="finalSnapshotRef")
    last_item_id: str | None = Field(None, alias="lastItemId")
    captured_at: datetime = Field(alias="capturedAt")
    deletion_requested_at: datetime | None = Field(None, alias="deletionRequestedAt")

    @property
    def complete(self) -> bool:
        return bool(
            not self.missing_evidence
            and self.capture_manifest_ref
            and self.final_snapshot_ref
        )


class SessionDeletionRefused(RuntimeError):
    """The provider copy was kept because its replacement is unproven."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(
            f"Provider session was kept: {reason}" + (f" ({detail})" if detail else "")
        )
        self.reason = reason


def build_capture_receipt(
    session_id: str, bundle: OmnigentCaptureBundle | None
) -> CaptureReceipt:
    """Describe a capture; ``None`` is one that failed before it finished."""

    captured_at = datetime.now(tz=UTC)
    if bundle is None:
        return CaptureReceipt(
            session_id=session_id,
            missing_evidence=("capture_failed",),
            captured_at=captured_at,
        )
    missing = bundle.missing_evidence
    return CaptureReceipt(
        session_id=session_id,
        missing_evidence=("evidence_not_checked",) if missing is None else missing,
        capture_manifest_ref=bundle.capture_manifest_ref,
        final_snapshot_ref=bundle.metadata_refs.get("finalSnapshotRef", ""),
        last_item_id=bundle.last_item_id,
        captured_at=captured_at,
    )


async def delete_captured_session(
    *,
    store: OmnigentBridgeSessionStore,
    client: OmnigentHttpClient,
    artifact_gateway: OmnigentArtifactGateway,
    session_id: str,
) -> dict[str, Any]:
    """Delete one provider session, or raise and leave its copy in place.

    Safe to repeat: a session already gone after a recorded request is
    confirmed without a second delete.
    """

    recorded = await store.get_capture_receipt(session_id)
    if recorded is None:
        raise SessionDeletionRefused("capture_receipt_missing")
    workflow_ids, receipt = recorded
    if not receipt.complete:
        raise SessionDeletionRefused(
            "capture_incomplete", ", ".join(receipt.missing_evidence)
        )
    try:
        snapshot = await client.get_session(session_id)
    except OmnigentClientError as exc:
        # Omnigent also answers 404 to a caller without access, so a missing
        # session is our own deletion only after we asked for one.
        if exc.status_code != 404 or receipt.deletion_requested_at is None:
            raise
        await store.record_provider_session_deleted(
            session_id,
            final_snapshot_ref=receipt.final_snapshot_ref,
            capture_manifest_ref=receipt.capture_manifest_ref,
        )
        return {"ok": True}
    for workflow_id in sorted(workflow_ids):
        await _require_saved_copy(artifact_gateway, receipt, workflow_id=workflow_id)
    if last_session_item_id(snapshot) != receipt.last_item_id:
        raise SessionDeletionRefused("session_changed_after_capture")
    if not await store.request_provider_session_deletion(receipt):
        raise SessionDeletionRefused("capture_receipt_superseded")
    try:
        response = await client.delete_session(session_id)
    except OmnigentClientError as exc:
        if exc.status_code != 404 and not await _is_gone(client, session_id):
            raise
        response = {"ok": True}
    await store.record_provider_session_deleted(
        session_id,
        final_snapshot_ref=receipt.final_snapshot_ref,
        capture_manifest_ref=receipt.capture_manifest_ref,
    )
    return response


async def _require_saved_copy(
    artifact_gateway: OmnigentArtifactGateway,
    receipt: CaptureReceipt,
    *,
    workflow_id: str,
) -> None:
    """Read back what would replace the provider's copy.

    It may have expired, or been saved without the link to its workflow that
    chat history needs.
    """

    try:
        manifest, transcript = [
            json.loads(
                await artifact_gateway.read_as_workflow(ref, workflow_id=workflow_id)
            )
            for ref in (receipt.capture_manifest_ref, receipt.final_snapshot_ref)
        ]
    except Exception as exc:
        raise SessionDeletionRefused("saved_copy_unreadable") from exc
    if (
        manifest.get("omnigentSessionId") != receipt.session_id
        or last_session_item_id(transcript) != receipt.last_item_id
    ):
        raise SessionDeletionRefused("saved_copy_mismatched")


async def _is_gone(client: OmnigentHttpClient, session_id: str) -> bool:
    """Settle an unacknowledged delete with one look at the session."""

    try:
        await client.get_session(session_id)
    except OmnigentClientError as exc:
        return exc.status_code == 404
    return False


__all__ = [
    "CaptureReceipt",
    "SessionDeletionRefused",
    "build_capture_receipt",
    "delete_captured_session",
]
