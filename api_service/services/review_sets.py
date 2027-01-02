"""Persist an explicitly requested review set under its active native host lease."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api_service.db.models import (
    OmnigentBridgeSession,
    OmnigentHostBindingRecordV2,
    OmnigentHostLeaseRecordV2,
    TemporalArtifactStatus,
    TemporalExecutionCanonicalRecord,
)
from moonmind.security.mcp_tool_capabilities import (
    REVIEW_TOOLS_PURPOSE,
    McpToolCapability,
)
from moonmind.statuses.workflow import TERMINAL_WORKFLOW_STATES
from moonmind.workflows import get_temporal_artifact_service
from moonmind.workflows.review_sets import (
    MAX_REVIEW_SETS_PER_RUN,
    REVIEW_ITEM_LINK,
    REVIEW_SET_LINK,
    ReviewFile,
    ReviewSetInput,
    ReviewSubmissionError,
    prepare_review_set,
    review_requested,
    submission_digest,
)
from moonmind.workflows.temporal.artifacts import (
    ArtifactAccessContext,
    ArtifactTransactionOwnership,
    ExecutionRef,
)


class ReviewSubmissionDenied(PermissionError):
    pass


async def _workspace_reader(session_id: str, path: str, limit: int) -> bytes:
    from api_service.api.routers.omnigent_bridge import get_bridge_config
    from api_service.api.routers.omnigent_bridge_composition import (
        build_bridge_session_proxy,
    )
    from moonmind.workflows.adapters.omnigent_client import (
        OmnigentClientError,
        OmnigentResourceTooLargeError,
    )

    proxy = build_bridge_session_proxy(config=get_bridge_config(), forward_headers={})
    if proxy is None:
        raise ReviewSubmissionError(f"{path}: native workspace download unavailable")
    try:
        return await proxy.read_review_workspace_file(session_id, path, limit)
    except OmnigentResourceTooLargeError as exc:
        raise ReviewSubmissionError(
            f"{path}: file exceeds the {limit}-byte size limit"
        ) from exc
    except OmnigentClientError as exc:
        reason = (
            "file not found in the authorized workspace"
            if exc.status_code == 404
            else "workspace-confined download unavailable or denied"
        )
        raise ReviewSubmissionError(f"{path}: {reason}") from exc


async def submit_review_set(
    session: AsyncSession,
    caller: McpToolCapability,
    submitted: ReviewSetInput,
    *,
    read_workspace: Callable[[str, str, int], Awaitable[bytes]] = _workspace_reader,
) -> dict:
    if (
        caller.purpose != REVIEW_TOOLS_PURPOSE
        or caller.source_kind != "omnigent"
        or not caller.step_id
        or caller.agent_run_id != caller.step_id
    ):
        raise ReviewSubmissionDenied("a bound native review capability is required")

    try:
        # Serialize submissions for this run. Re-read rather than rely on the
        # identity-map snapshot obtained by the outer capability admission.
        record = (
            await session.scalars(
                select(TemporalExecutionCanonicalRecord)
                .where(
                    TemporalExecutionCanonicalRecord.workflow_id == caller.workflow_id
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if (
            record is None
            or record.state in TERMINAL_WORKFLOW_STATES
            or not review_requested(record.parameters or {})
        ):
            raise ReviewSubmissionDenied(
                "review output was not requested for an active workflow"
            )

        async def active_binding():
            # The bridge binding alone can outlive a revoked or expired host.
            # Check the authoritative lease and harness as well.
            return (
                await session.scalars(
                    select(OmnigentBridgeSession)
                    .join(
                        OmnigentHostLeaseRecordV2,
                        OmnigentHostLeaseRecordV2.lease_id
                        == OmnigentBridgeSession.host_lease_ref,
                    )
                    .join(
                        OmnigentHostBindingRecordV2,
                        OmnigentHostBindingRecordV2.binding_id
                        == OmnigentHostLeaseRecordV2.binding_id,
                    )
                    .where(
                        OmnigentBridgeSession.moonmind_workflow_id
                        == caller.workflow_id,
                        OmnigentBridgeSession.moonmind_run_id == record.run_id,
                        OmnigentBridgeSession.step_execution_id == caller.step_id,
                        OmnigentBridgeSession.host_lease_ref == caller.session_id,
                        OmnigentBridgeSession.status == "active",
                        OmnigentBridgeSession.omnigent_session_id.is_not(None),
                        OmnigentHostLeaseRecordV2.status == "ready",
                        OmnigentHostBindingRecordV2.harness_id == caller.runtime_id,
                        or_(
                            OmnigentHostLeaseRecordV2.expires_at.is_(None),
                            OmnigentHostLeaseRecordV2.expires_at > datetime.now(UTC),
                        ),
                    )
                    .execution_options(populate_existing=True)
                )
            ).all()

        bindings = await active_binding()
        if len(bindings) != 1:
            raise ReviewSubmissionDenied(
                "review capability has no unique active workspace binding"
            )

        bridge_id = bindings[0].bridge_session_id
        native_session_id = bindings[0].omnigent_session_id
        artifacts = get_temporal_artifact_service(
            session, transaction_ownership=ArtifactTransactionOwnership.CALLER
        )
        access = ArtifactAccessContext.for_execution(record.workflow_id)
        prior = await artifacts.list_for_execution(
            namespace=record.namespace,
            workflow_id=record.workflow_id,
            run_id=record.run_id,
            access=access,
            link_type=REVIEW_SET_LINK,
        )
        completed = [
            row for row in prior if row.status == TemporalArtifactStatus.COMPLETE
        ]
        digest = submission_digest(submitted)
        for row in completed:
            metadata = row.metadata_json or {}
            if (
                metadata.get("reviewStepId") == caller.step_id
                and metadata.get("reviewSubmissionId") == submitted.submission_id
            ):
                if metadata.get("reviewSubmissionDigest") != digest:
                    raise ReviewSubmissionError(
                        "submissionId was already used for different review metadata"
                    )
                result = {"reviewSetRef": row.artifact_id, "reused": True}
                await session.commit()
                return result
        if len(completed) >= MAX_REVIEW_SETS_PER_RUN:
            raise ReviewSubmissionError("maximum review sets per run reached")
        if submitted.previous_set_ref and submitted.previous_set_ref not in {
            row.artifact_id for row in completed
        }:
            raise ReviewSubmissionError(
                "previousSetRef is not a complete set in this run"
            )

        async def read(path: str, limit: int) -> bytes:
            return await read_workspace(native_session_id, path, limit)

        # No storage writes until every original and preview has been validated.
        prepared = await prepare_review_set(submitted, read)
        still_active = await active_binding()
        if (
            len(still_active) != 1
            or still_active[0].bridge_session_id != bridge_id
            or still_active[0].omnigent_session_id != native_session_id
        ):
            raise ReviewSubmissionDenied(
                "review workspace binding changed before publication"
            )
        principal = f"workflow:{record.workflow_id}"

        async def save(
            name: str, body: bytes, content_type: str, link_type: str, metadata: dict
        ) -> str:
            row, _ = await artifacts.create(
                principal=principal,
                content_type=content_type,
                size_bytes=len(body),
                sha256=hashlib.sha256(body).hexdigest(),
                link=ExecutionRef(
                    record.namespace, record.workflow_id, record.run_id, link_type, name
                ),
                metadata_json={"name": name, **metadata},
                trusted_review_submission=True,
            )
            write = (
                artifacts.write_review_image_complete
                if link_type == REVIEW_ITEM_LINK and content_type.startswith("image/")
                else artifacts.write_payload_complete
            )
            await write(
                artifact_id=row.artifact_id,
                principal=principal,
                payload=body,
                content_type=content_type,
            )
            return row.artifact_id

        async def save_file(file: ReviewFile) -> dict:
            ref = await save(
                file.name, file.body, file.content_type, REVIEW_ITEM_LINK, {}
            )
            return {
                "artifactRef": ref,
                "name": file.name,
                "contentType": file.content_type,
                "sizeBytes": len(file.body),
                "sha256": hashlib.sha256(file.body).hexdigest(),
            }

        items = []
        for item in prepared:
            items.append(
                {
                    "label": item.label,
                    "note": item.note,
                    "original": await save_file(item.original),
                    "preview": await save_file(item.preview) if item.preview else None,
                }
            )
        body = json.dumps(
            {
                "schemaVersion": 1,
                "title": submitted.title,
                "note": submitted.note,
                "kind": submitted.kind,
                "items": items,
                "previousSetRef": submitted.previous_set_ref,
            },
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
        ref = await save(
            "review-set.json",
            body,
            "application/json",
            REVIEW_SET_LINK,
            {
                "reviewSubmissionId": submitted.submission_id,
                "reviewSubmissionDigest": digest,
                "reviewStepId": caller.step_id,
            },
        )
        await session.commit()
        return {"reviewSetRef": ref, "reused": False}
    except BaseException:
        await session.rollback()
        raise
