"""Activity-owned, durable issue claim receipts; GitHub labels remain advisory.

One logical workflow owns one pinned issue. The database serializes retries of
that owner, while remote comments expose competing deployments. No timestamp
or caller-supplied attempt identifier grants ownership.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Mapping

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_object_session
from temporalio import activity

from api_service.db.models import GitHubIssueClaim
from moonmind.workflows.temporal.github_issue_attempts import (
    ATTEMPT_ACTIVITY_PREPARING,
    parse_attempt_comment,
)


class ActiveIssueClaimConflict(ValueError):
    """Another durable owner reserved this candidate before any local write."""

    def __init__(self, message: str, *, evidence: Mapping[str, Any] | None = None):
        super().__init__(message)
        self.evidence = dict(evidence or {})


def claim_owner(context: Mapping[str, Any] | None = None) -> str:
    """The owning Activity supplies identity, never a tool's authored inputs."""
    if activity.in_activity():
        info = activity.info()
        return f"{info.namespace}/{info.workflow_id}"
    # Direct trusted executors and isolated tests supply their durable owner.
    owner = str((context or {}).get("execution_owner") or "").strip()
    if not owner:
        raise ValueError("Issue mutation requires a durable execution owner")
    return owner


@dataclass(frozen=True)
class ClaimReceipt:
    owner: str
    repository: str
    issue_number: int
    attempt_id: str
    actor_id: str
    comment_body: str
    comment_id: str | None
    confirmed: bool
    pending_comment_body: str | None
    released: bool
    announcement_started: bool = False
    finalization_json: dict[str, Any] | None = None
    ownership_ended: bool = False
    ownership_ended_reason: str | None = None
    project_binding_json: dict[str, Any] | None = None

    @classmethod
    def from_row(cls, row):
        return cls(**{name: getattr(row, name) for name in cls.__dataclass_fields__})

    def handoff(self) -> dict[str, Any]:
        parsed = parse_attempt_comment(self.comment_body)
        return {
            **({"issueClaimLease": {
                "owner": self.owner, "attemptId": self.attempt_id,
                "repository": self.repository, "issueNumber": self.issue_number,
                "commentId": self.comment_id,
            }} if parsed.handoff and parsed.handoff.lease_expires_at else {}),
            "attemptId": self.attempt_id,
            "existingAttemptCommentId": self.comment_id,
            "admittedIdentity": {
                "repository": self.repository,
                "issueNumber": self.issue_number,
                "predecessorAttemptId": (
                    parsed.handoff.predecessor_attempt_id if parsed.handoff else ""
                ),
            },
        }


class IssueClaimStore:
    def __init__(self, session_factory=None):
        if session_factory is None:
            from api_service.db.base import async_session_maker

            session_factory = async_session_maker
        self.sessions = session_factory

    async def bind_project(self, owner: str, binding: Mapping[str, Any]) -> None:
        """Pin provider-derived project identity before announcing the attempt."""
        async with self.locked(owner) as row:
            if (str(binding.get("repository", "")).casefold(), binding.get("issueNumber")) != (row.repository, row.issue_number):
                raise ValueError("substitution_denied: project item targets another issue")
            if row.project_binding_json is not None:
                keys = ("projectId", "itemId", "fieldId", "repository", "issueNumber")
                if any(row.project_binding_json.get(key) != binding.get(key) for key in keys):
                    raise ValueError("substitution_denied: execution already selected another project item")
                return
            row.project_binding_json = dict(binding)

    async def get(self, owner: str) -> ClaimReceipt | None:
        async with self.sessions() as session:
            row = await session.get(GitHubIssueClaim, owner)
            return ClaimReceipt.from_row(row) if row else None

    async def active_for_issue(
        self, repository: str, issue_number: int
    ) -> ClaimReceipt | None:
        async with self.sessions() as session:
            row = (
                await session.execute(
                    select(GitHubIssueClaim).where(
                        GitHubIssueClaim.repository == repository.casefold(),
                        GitHubIssueClaim.issue_number == issue_number,
                        GitHubIssueClaim.released.is_(False),
                        GitHubIssueClaim.ownership_ended.is_(False),
                    )
                )
            ).scalar_one_or_none()
            return ClaimReceipt.from_row(row) if row else None

    async def released_verification_for_issue(self, repository: str, issue_number: int) -> list[ClaimReceipt]:
        """Find local, positively released verification subjects (never infer remote stop)."""
        async with self.sessions() as session:
            rows = (await session.execute(select(GitHubIssueClaim).where(
                GitHubIssueClaim.repository == repository.casefold(),
                GitHubIssueClaim.issue_number == issue_number,
                GitHubIssueClaim.released.is_(True),
            ).order_by(GitHubIssueClaim.created_at.desc(), GitHubIssueClaim.owner.desc()).limit(32))).scalars().all()
        return [ClaimReceipt.from_row(row) for row in rows
                if (row.finalization_json or {}).get("merged_verification_subject")]

    async def pending_publication_for_issue(self, repository: str, issue_number: int) -> ClaimReceipt | None:
        """A saved review handoff remains pending even when its lease expires."""
        async with self.sessions() as session:
            rows = (await session.execute(
                select(GitHubIssueClaim).where(
                    GitHubIssueClaim.repository == repository.casefold(),
                    GitHubIssueClaim.issue_number == issue_number,
                    GitHubIssueClaim.released.is_(False),
                )
            )).scalars().all()
            for row in rows:
                records = row.finalization_json or {}
                if records.get("publication") and not records.get("publication_review"):
                    return ClaimReceipt.from_row(row)
        return None

    async def for_execution(self, owner: str) -> ClaimReceipt | None:
        """Resolve a controlling parent only from Temporal's recorded ancestry."""
        own = await self.get(owner)
        if own is not None or not activity.in_activity():
            return own
        from temporalio.api.common.v1 import WorkflowExecution
        from temporalio.api.workflowservice.v1 import (
            DescribeNamespaceRequest,
            DescribeWorkflowExecutionRequest,
        )

        from moonmind.config.settings import settings
        from moonmind.workflows.temporal.client import get_temporal_client

        info = activity.info()
        client = await get_temporal_client(settings.temporal.address, info.namespace)
        execution = WorkflowExecution(
            workflow_id=info.workflow_id, run_id=info.workflow_run_id
        )
        namespace_id = None
        for _ in range(16):
            described = await client.workflow_service.describe_workflow_execution(
                DescribeWorkflowExecutionRequest(
                    namespace=info.namespace, execution=execution
                )
            )
            parent = described.workflow_execution_info
            if not parent.HasField("parent_execution"):
                return None
            if parent.parent_namespace_id:
                if namespace_id is None:
                    namespace_id = (
                        await client.workflow_service.describe_namespace(
                            DescribeNamespaceRequest(namespace=info.namespace)
                        )
                    ).namespace_info.id
                if parent.parent_namespace_id != namespace_id:
                    raise ValueError(
                        "claim_namespace_changed: cross-namespace child requires explicit ownership transfer"
                    )
            execution = parent.parent_execution
            receipt = await self.get(f"{info.namespace}/{execution.workflow_id}")
            if receipt is not None:
                return receipt
        raise ValueError(
            "claim_lineage_limit: controlling workflow ancestry exceeds the bounded lookup"
        )

    async def prepare_comment_update(self, owner: str, body: str) -> None:
        async with self.locked(owner) as row:
            if row.pending_comment_body and row.pending_comment_body != body:
                raise ValueError(
                    "claim_update_pending: reconcile the previous comment update first"
                )
            row.pending_comment_body = body

    async def start_announcement(self, row: GitHubIssueClaim) -> None:
        """Commit validated POST intent without releasing claim serialization."""
        session = async_object_session(row)
        if session is None or session.info.get("locked_claim_owner") != row.owner:
            raise ValueError("claim_lock_required: announcement must own the claim lock")
        row.announcement_started = True
        await session.commit()

    async def abandon_unannounced(self, owner: str, attempt_id: str) -> bool:
        """Release a reservation only while no external mutation was authorized."""
        async with self.sessions() as session:
            async with session.begin():
                row = (
                    await session.execute(
                        select(GitHubIssueClaim)
                        .where(GitHubIssueClaim.owner == owner)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if row is None:
                    return True
                if (
                    row.attempt_id != attempt_id
                    or row.announcement_started
                    or row.comment_id
                    or row.confirmed
                    or row.pending_comment_body
                ):
                    return False
                await session.delete(row)
                return True

    async def end_ownership(self, owner: str, attempt_id: str, *, reason: str) -> bool:
        """Retire this attempt's reservation without waiting for bookkeeping.

        Ownership and cleanup are separate facts: a failed label write or an
        unconfirmed terminal comment must not keep an issue reserved. The
        receipt, its pending comment intent, and its finalization evidence are
        all retained so the remaining bookkeeping can be retried.
        """
        async with self.sessions() as session:
            async with session.begin():
                row = (
                    await session.execute(
                        select(GitHubIssueClaim)
                        .where(GitHubIssueClaim.owner == owner)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if row is None or row.attempt_id != attempt_id:
                    return False
                if not row.ownership_ended:
                    row.ownership_ended = True
                    row.ownership_ended_reason = reason[:200]
                return True

    async def record_finalization(
        self, owner: str, phase: str, value: dict[str, Any], *,
        publication_review_eligible: bool = False,
        publication_gap: dict[str, Any] | None = None,
        publication_retained_proof: dict[str, Any] | None = None,
    ) -> None:
        """Pin terminal intent, plan, confirmed observation, and released result."""
        if phase not in {"intent", "plan", "observation", "result", "publication", "publication_gate", "publication_review", "publication_label_intent", "merged_verification_subject"}:
            raise ValueError("Unknown claim finalization phase")
        async with self.locked(owner) as row:
            receipts = dict(row.finalization_json or {})
            if phase in receipts and receipts[phase] != value:
                raise ValueError(
                    "claim_finalization_conflict: release evidence is immutable"
                )
            if phase == "publication" and phase not in receipts:
                if (
                    not row.confirmed or row.released or row.ownership_ended
                    or value.get("attemptId") != row.attempt_id
                    or value.get("repository") != row.repository
                    or value.get("issueNumber") != row.issue_number
                ):
                    raise ValueError("claim_publication_conflict: candidate has no controlling reservation")
            if phase in {"publication_gate", "publication_review", "publication_label_intent"} and value != receipts.get("publication"):
                raise ValueError("claim_publication_conflict: review does not match the recorded candidate")
            receipts[phase] = value
            if phase == "publication" and publication_review_eligible:
                # Store the positive review gate atomically with accepted
                # identity. A previously unavailable gate may be confirmed
                # later, but an accepted identity never changes.
                receipts["publication_gate"] = value
            if publication_retained_proof:
                if (
                    phase != "publication" or not receipts.get("verification_input")
                    or publication_retained_proof.get("publication") != value
                ):
                    raise ValueError("claim_publication_conflict: proof requires the exact verification repair")
                receipts["retained_verification_repair_proof"] = publication_retained_proof
            if publication_gap:
                if phase != "publication" or (
                    publication_gap.get("prUrl"), publication_gap.get("headSha")
                ) != (value.get("prUrl"), value.get("headSha")):
                    raise ValueError("claim_publication_conflict: verification gap targets another candidate")
                previous_gap = receipts.get("publication_gap") or {}
                # Same-revision sparse retries cannot erase previously learned
                # obligations. Authoritative disclosure may later clear them.
                from moonmind.workflows.skills.acceptance_contract import retained_verification_bindings

                requirements = list(dict.fromkeys([
                    *(previous_gap.get("remainingRequirements") or ()),
                    *publication_gap["remainingRequirements"],
                ]))
                bindings = retained_verification_bindings(
                    requirements, [
                        *(previous_gap.get("retainedObligations") or ()),
                        *(publication_gap.get("retainedObligations") or ()),
                    ],
                )
                bindings["unboundRequirements"] = list(dict.fromkeys([
                    *previous_gap.get("unboundRequirements", ()),
                    *publication_gap.get("unboundRequirements", ()),
                    *bindings["unboundRequirements"],
                ]))
                receipts["publication_gap"] = {
                    **publication_gap, **bindings,
                    "remainingRequirements": requirements[:20],
                }
            row.finalization_json = receipts

    async def confirm_comment_update(self, owner: str, body: str) -> None:
        async with self.locked(owner) as row:
            if row.pending_comment_body == body:
                row.comment_body = body
                row.pending_comment_body = None
                parsed = parse_attempt_comment(body)
                if parsed.handoff and parsed.handoff.activity == "released":
                    row.released = True
                    row.ownership_ended = True
                    row.ownership_ended_reason = (
                        row.ownership_ended_reason or "released"
                    )

    async def prepare(
        self,
        *,
        owner: str,
        repository: str,
        issue_number: int,
        attempt_id: str,
        actor_id: str,
        comment_body: str,
        verification_subject: Mapping[str, Any] | None = None,
    ) -> ClaimReceipt:
        async with self.sessions() as session:
            row = GitHubIssueClaim(
                owner=owner,
                repository=repository.casefold(),
                issue_number=issue_number,
                attempt_id=attempt_id,
                actor_id=actor_id,
                comment_body=comment_body,
                confirmed=False,
                **({"finalization_json": {"verification_input": dict(verification_subject)}} if verification_subject else {}),
            )
            session.add(row)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
            row = await session.get(GitHubIssueClaim, owner)
            if row is None:
                active = await self.active_for_issue(repository, issue_number)
                raise ActiveIssueClaimConflict(
                    "active_attempt_conflict: another durable owner selected this issue",
                    evidence={
                        "source": "local_claim",
                        **(
                            {"owner": active.owner, "attemptId": active.attempt_id}
                            if active is not None
                            else {}
                        ),
                    },
                )
            if (row.repository, row.issue_number) != (
                repository.casefold(),
                issue_number,
            ):
                raise ValueError(
                    "substitution_denied: execution already selected a different issue"
                )
            return ClaimReceipt.from_row(row)

    @asynccontextmanager
    async def locked(self, owner: str):
        # The connection-scoped lock survives the intent commit. A transaction
        # row lock alone would let another retry POST between that commit and
        # readback. Pin the connection so the pool never receives a locked one.
        async with self.sessions() as binding:
            async with binding.bind.connect() as connection:
                postgres = connection.dialect.name == "postgresql"
                parameters = {"owner": f"moonmind:issue-claim:{owner}"}
                try:
                    if postgres:
                        await connection.execute(text(
                            "SELECT pg_advisory_lock(hashtextextended(:owner, 0))"
                        ), parameters)
                        await connection.commit()
                    async with self.sessions(bind=connection) as session:
                        session.info["locked_claim_owner"] = owner
                        row = (
                            await session.execute(
                                select(GitHubIssueClaim)
                                .where(GitHubIssueClaim.owner == owner)
                                .with_for_update()
                            )
                        ).scalar_one()
                        yield row
                        await session.commit()
                finally:
                    if postgres and not connection.invalidated:
                        try:
                            await connection.rollback()
                            await connection.execute(text(
                                "SELECT pg_advisory_unlock(hashtextextended(:owner, 0))"
                            ), parameters)
                            await connection.commit()
                        except BaseException:
                            # Closing the physical connection releases its lock
                            # even if cancellation interrupts explicit unlock.
                            await connection.invalidate()
                            raise


def inspect_claim_comments(
    receipt: ClaimReceipt,
    comments: list[dict[str, Any]],
    *,
    block_on_contenders: bool = True,
) -> str | None:
    """Validate own provenance and locate this attempt's own comment.

    Two decisions live here and must stay separate. Permission to *continue
    shared work* requires current ownership and no winning competing claim, so
    the default rejects live contenders. Permission to *retire your own
    reservation* requires only authentic ownership of this attempt record:
    callers pass ``block_on_contenders=False`` so the operation that resolves
    contention can never be blocked by contention. Withdrawing never clears a
    successor's labels, overwrites their PR, or reports stopped writers.
    """
    from moonmind.workflows.temporal.github_issue_claim_lease import (
        RESERVATION_LIVE,
        blocks_new_work,
        reservation_status,
    )

    own = []
    contenders = []
    observed_release = receipt.released
    for comment in comments:
        body = str(comment.get("body") or "")
        parsed = parse_attempt_comment(body)
        if parsed.attempt_id == receipt.attempt_id:
            if str(
                (comment.get("user") or {}).get("id") or ""
            ) != receipt.actor_id or body not in {
                receipt.comment_body,
                receipt.pending_comment_body,
            }:
                raise ValueError(
                    "claim_evidence_conflict: own comment provenance/content changed"
                )
            own.append(str(comment.get("id") or ""))
            observed_release = bool(
                parsed.handoff and parsed.handoff.activity == "released"
            )
            continue
        status = reservation_status(parsed, comment)
        if status is None or not blocks_new_work(status):
            # Released, expired, stale-unleased, and stale-unreadable comments
            # are history. They never create permanent ownership.
            continue
        contender = {
            "commentId": str(comment.get("id") or ""),
            "parseStatus": parsed.status,
            "attemptId": parsed.attempt_id,
            "reservationStatus": status,
        }
        if parsed.handoff is not None:
            contender.update(
                {
                    "deploymentId": parsed.handoff.deployment_id,
                    "workflowId": parsed.handoff.workflow_id,
                    "runId": parsed.handoff.run_id,
                    "activity": parsed.handoff.activity,
                    "leaseExpiresAt": parsed.handoff.lease_expires_at,
                }
            )
        contenders.append(contender)
    own = list(dict.fromkeys(own))
    if len(own) > 1:
        from moonmind.observability.metrics import increment_counter

        increment_counter(
            "moonmind_duplicate_effect_observations", labels={"component": "worker"}
        )
    if len(own) > 1 or (receipt.comment_id and own != [receipt.comment_id]):
        raise ValueError(
            "claim_evidence_conflict: own receipt is missing or duplicated"
        )
    if own and own[0].isdigit():
        # GitHub comment IDs totally order simultaneous announcements. The
        # earliest claim continues and a later one still preparing yields, so
        # deployments racing for one issue cannot all stand down. A contender
        # that has started work still stops this attempt.
        contenders = [
            item
            for item in contenders
            if not (
                item["reservationStatus"] == RESERVATION_LIVE
                and item.get("activity") == ATTEMPT_ACTIVITY_PREPARING
                and item["commentId"].isdigit()
                and int(item["commentId"]) > int(own[0])
            )
        ]
    if block_on_contenders and contenders and not observed_release:
        raise ActiveIssueClaimConflict(
            "active_attempt_conflict: another unresolved attempt is present",
            evidence={
                "source": "github_comments",
                "unresolvedAttemptCount": len(contenders),
                "reasonCode": _contender_reason_code(contenders),
                "attempts": contenders[:10],
                "attemptsTruncated": len(contenders) > 10,
            },
        )
    return own[0] if own else None


def _contender_reason_code(contenders: list[dict[str, Any]]) -> str:
    """Report the most actionable distinction, not one undifferentiated veto."""
    from moonmind.workflows.temporal.github_issue_claim_lease import (
        RESERVATION_LIVE,
        RESERVATION_OPERATOR_HOLD,
        RESERVATION_UNLEASED,
    )

    observed = {item.get("reservationStatus") for item in contenders}
    for status in (RESERVATION_OPERATOR_HOLD, RESERVATION_LIVE, RESERVATION_UNLEASED):
        if status in observed:
            return status
    return "active_attempt_conflict"


async def read_claim_comments(
    service, repository: str, issue_number: int
) -> list[dict[str, Any]]:
    """Only complete comment history can prove ownership. Retry reads only."""
    for attempt in range(3):
        listed = await service.list_issue_comments(
            repo=repository, issue_number=issue_number
        )
        if listed.get("ok") and isinstance(listed.get("comments"), list):
            return listed["comments"]
        code = listed.get("reasonCode")
        status = listed.get("httpStatus")
        retry_after = listed.get("retryAfterSeconds")
        transient = code == "outcome_unknown" or status in (408, 500, 502, 503, 504)
        if not transient or retry_after is not None or attempt == 2:
            break
        await asyncio.sleep(attempt + 1)

    # Provider summaries can contain private text. Retain the adapter's
    # classification and cooldown without copying the response body.
    if code not in (
        "auth_unavailable", "denied", "incomplete_evidence",
        "list_failed", "outcome_unknown", "rate_limited",
    ):
        code = "invalid_response"
    details = [code]
    if type(status) is int:
        details.append(f"HTTP {status}")
    if type(retry_after) is int:
        details.append(f"retry after {retry_after} seconds")
    raise ValueError(
        f"read_failure: complete claim comment evidence is unavailable for "
        f"{repository}#{issue_number} ({', '.join(details)})"
    )


async def verify_claim(receipt: ClaimReceipt, service) -> bool:
    """Confirm this attempt may still perform shared work on the issue."""
    from moonmind.workflows.temporal.github_issue_claim_lease import (
        RESERVATION_EXPIRED,
        RESERVATION_UNLEASED_STALE,
        reservation_status,
    )

    if receipt.ownership_ended:
        raise ValueError(
            "claim_lease_expired: this attempt already retired its reservation"
        )
    status = reservation_status(parse_attempt_comment(receipt.comment_body))
    if status == RESERVATION_EXPIRED:
        raise ValueError("claim_lease_expired: the old attempt cannot resume shared writes")
    comments = await read_claim_comments(service, receipt.repository, receipt.issue_number)
    comment_id = inspect_claim_comments(receipt, comments)
    # Judge our own comment by GitHub's timestamps, as admission does, so an
    # owner never keeps write authority another deployment may have reclaimed.
    own = next(
        (item for item in comments if str(item.get("id")) == comment_id),
        None,
    )
    if own is not None and reservation_status(
        parse_attempt_comment(own.get("body")), own
    ) in {RESERVATION_EXPIRED, RESERVATION_UNLEASED_STALE}:
        raise ValueError("claim_lease_expired: the old attempt cannot resume shared writes")
    return bool(comment_id)


def is_withdrawal(body: str) -> bool:
    """A body that retires this attempt rather than continuing shared work."""
    parsed = parse_attempt_comment(body)
    return bool(parsed.handoff and parsed.handoff.activity == "released")


async def reconcile_claim_comment(
    store: IssueClaimStore, receipt: ClaimReceipt, service
) -> ClaimReceipt:
    """Read back a pending write without issuing another external effect.

    Confirming what GitHub already stores for *our own* comment grants no new
    shared-write authority, so a contender must not block it. Blocking here
    deadlocked release: the finalizer reconciles before it can withdraw.
    """
    comments = await read_claim_comments(
        service, receipt.repository, receipt.issue_number
    )
    comment_id = inspect_claim_comments(
        receipt, comments, block_on_contenders=False
    )
    if not comment_id:
        raise ValueError("claim_evidence_conflict: announced comment disappeared")
    observed = next(
        item for item in comments if str(item.get("id")) == comment_id
    )
    await store.confirm_comment_update(receipt.owner, str(observed.get("body") or ""))
    return await store.get(receipt.owner)


async def publish_claim_comment(
    store: IssueClaimStore, receipt: ClaimReceipt, service, body: str
) -> str:
    """Persist an update intent, reconcile its response, then commit its receipt.

    Retiring this attempt's own reservation stays available under contention;
    every other lifecycle update still requires uncontested ownership.
    """
    # Ordinary lifecycle updates must retain the admitted lease contract.
    from dataclasses import replace
    from moonmind.workflows.temporal.github_issue_attempts import render_attempt_comment
    admitted = parse_attempt_comment(receipt.comment_body).handoff
    proposed = parse_attempt_comment(body).handoff
    if admitted and proposed and admitted.lease_expires_at and not proposed.lease_expires_at:
        body = render_attempt_comment(replace(proposed,
            lease_renewed_at=admitted.lease_renewed_at, lease_expires_at=admitted.lease_expires_at))
    block = not is_withdrawal(body)
    # Finish any acknowledged-by-GitHub update before accepting a new intent.
    comments = await read_claim_comments(
        service, receipt.repository, receipt.issue_number
    )
    comment_id = inspect_claim_comments(
        receipt, comments, block_on_contenders=block
    )
    if not comment_id:
        raise ValueError("claim_evidence_conflict: announced comment disappeared")
    observed = next(
        item for item in comments if str(item.get("id")) == comment_id
    )
    await store.confirm_comment_update(receipt.owner, str(observed.get("body") or ""))
    await store.prepare_comment_update(receipt.owner, body)
    first_update_failure = ""

    async def readback() -> str:
        current = await store.get(receipt.owner)
        try:
            comments = await read_claim_comments(
                service, receipt.repository, receipt.issue_number
            )
        except ValueError as exc:
            raise ValueError(
                f"{exc}; claim comment update is unconfirmed"
                + (
                    f"; first update outcome: {first_update_failure}"
                    if first_update_failure
                    else ""
                )
            ) from exc
        inspect_claim_comments(current, comments, block_on_contenders=block)
        return next(
            str(item.get("body") or "")
            for item in comments
            if str(item.get("id")) == comment_id
        )

    observed_body = str(observed.get("body") or "")
    acknowledged = False
    outcome_unknown = False
    for attempt in range(3):
        if attempt:
            await asyncio.sleep(attempt)
            # Reconcile uncertain effects and recheck ownership before repeating
            # the same idempotent PATCH. A confirmed PATCH only needs readback.
            observed_body = await readback()
        if observed_body == body:
            await store.confirm_comment_update(receipt.owner, body)
            return comment_id
        if not acknowledged:
            result = await service.update_issue_comment(
                repo=receipt.repository, comment_id=int(comment_id), body=body
            )
            acknowledged = bool(result.get("ok"))
            if not acknowledged:
                detail = f"{result.get('reasonCode') or 'update_failed'}: {result.get('summary') or 'GitHub rejected the owned comment update'}"
                status = result.get("httpStatus")
                if result.get("reasonCode") == "rate_limited":
                    # GitHub applied nothing, and a repeat within seconds only
                    # spends the exhausted budget: the intent stays pending
                    # for the next update after the reported reset.
                    raise ValueError(
                        f"claim_update_pending: {detail}"
                        + (
                            f"; first update outcome: {first_update_failure}"
                            if first_update_failure
                            else ""
                        )
                    )
                # A later rejection cannot disprove an earlier uncertain write.
                outcome_unknown = (
                    outcome_unknown or result.get("reasonCode") == "outcome_unknown"
                )
                retryable = result.get("reasonCode") == "outcome_unknown" or (
                    isinstance(status, int) and 500 <= status < 600
                )
                if not retryable:
                    if outcome_unknown:
                        raise ValueError(
                            f"claim_update_pending: {detail}; "
                            f"first update outcome: {first_update_failure}"
                        )
                    raise ValueError(f"claim_update_failed: {detail}")
                first_update_failure = first_update_failure or detail
        observed_body = await readback()
        if observed_body == body:
            await store.confirm_comment_update(receipt.owner, body)
            return comment_id
    reason = (
        "claim_update_pending"
        if acknowledged or outcome_unknown
        else "claim_update_failed"
    )
    raise ValueError(
        f"{reason}: GitHub has not confirmed the intended comment after bounded retries"
        + (
            f"; first update outcome: {first_update_failure}"
            if first_update_failure
            else ""
        )
    )
