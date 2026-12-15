"""Who may read, stop or drive a workflow run.

A run belongs to the owner recorded at launch, and so does everything below it:
its steps, live sessions, artifacts and container jobs. Its owner may do
anything with it. An administrator may read it, which is recorded, and cancel
it. Nobody else may learn that it exists, so callers answer a refusal exactly
as they answer a missing run.

With login off the single operator reaches every run without its owner being
read, whoever an older release recorded.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import cache
from typing import Any
from uuid import UUID

from moonmind.security.acting_owner import (
    CredentialOwnerUnavailableError,
    recorded_execution_owner,
    workflow_owner_id,
)
from moonmind.security.operator_admission import OperatorAdmission, login_mode_enabled
from moonmind.security.resource_owner import (
    OPERATOR_OWNER_ID,
    admitted_owner_id,
    recorded_owner_id,
)

logger = logging.getLogger(__name__)

ADMINISTRATOR_READ_EVENT = "workflow.administrator_read"
_CONTAINER_JOB = "container-job-workflow:"
#: Polling one page is one read, so a repeat inside this window adds no event.
_SAME_READ = timedelta(minutes=5)


class RunAccess(StrEnum):
    """What a caller wants to do with a run."""

    READ = "read"
    CANCEL = "cancel"
    CONTROL = "control"


def reaches_every_run(admission: OperatorAdmission) -> bool:
    """Whether this is the single operator of an installation without login."""

    return (
        admitted_owner_id(admission) == OPERATOR_OWNER_ID and not login_mode_enabled()
    )


def reads_every_run(admission: OperatorAdmission) -> bool:
    """Whether the caller may read every run, recorded unless it is theirs."""

    return _is_admin(admission) or reaches_every_run(admission)


def _is_admin(admission: OperatorAdmission) -> bool:
    return getattr(admission, "is_admin", False) is True


async def may_access_run(
    admission: OperatorAdmission,
    workflow_id: str | None,
    access: RunAccess,
    *,
    what: str = "",
) -> bool:
    """Decide one access, recording it first when an administrator reads.

    ``what`` names the part of the run being read, for that record.
    """

    if reaches_every_run(admission):
        return True
    owner_id = await run_owner_id(workflow_id)
    if owner_id == admitted_owner_id(admission):
        return True
    if not _is_admin(admission) or access is RunAccess.CONTROL:
        return False
    if access is RunAccess.READ:
        await record_administrator_read(
            admission, run_key(workflow_id), owner_id=owner_id, what=what
        )
    return True


async def owns_run(admission: OperatorAdmission, workflow_id: str | None) -> bool:
    """Whether the run is the caller's own."""

    return reaches_every_run(admission) or await run_owner_id(
        workflow_id
    ) == admitted_owner_id(admission)


def owner_search_attributes(source: Any) -> dict[str, str]:
    """Start a workflow that continues ``source`` as the owner ``source`` has.

    The owner travels where every run records it, never as a workflow input.
    """

    owner_type = getattr(source, "owner_type", None)
    owner_type = str(getattr(owner_type, "value", owner_type) or "").strip()
    owner_id = str(getattr(source, "owner_id", None) or "").strip()
    if not owner_type or not owner_id:
        return {}
    return {"mm_owner_type": owner_type, "mm_owner_id": owner_id}


def run_key(workflow_id: str | None) -> str:
    """The run's own id, without a retained alias prefix."""

    from api_service.db.models import TemporalExecutionRecord

    return TemporalExecutionRecord.canonicalize_identifier(str(workflow_id or ""))


async def run_owner_id(workflow_id: str | None) -> str | None:
    """Owner of a run or of the run it works for; None when nobody's."""

    run = run_key(workflow_id)
    if not run:
        return None
    if run.startswith(_CONTAINER_JOB):
        return await _container_job_owner_id(run.removeprefix(_CONTAINER_JOB))
    try:
        return await workflow_owner_id(
            await _recorded_run(run) or run,
            describe=lambda name: _temporal().describe_workflow(name),
        )
    except CredentialOwnerUnavailableError as exc:
        logger.info("No owner found for run %s: %s", run, exc)
        return None


async def _container_job_owner_id(job_id: str) -> str | None:
    """Owner of a container job: its submitter, or the run its step works for."""

    from api_service.db.base import async_session_maker
    from api_service.db.models import ContainerJobRecord

    async with async_session_maker() as session:
        job = await session.get(ContainerJobRecord, job_id)
        if job is None:
            return None
        if job.owner_type == "user":
            return await recorded_execution_owner(session, "user", job.owner_id)
    return await run_owner_id((job.source_json or {}).get("workflowId"))


async def principal_owner_id(principal: str) -> str:
    """Owner a stored person principal stands for; a retired account's is the operator."""

    from api_service.db.base import async_session_maker

    if recorded_owner_id(principal) == OPERATOR_OWNER_ID:
        return OPERATOR_OWNER_ID
    async with async_session_maker() as session:
        return await recorded_execution_owner(session, "user", principal)


async def _recorded_run(run: str) -> str | None:
    """The run itself if it is recorded, or the nearest one its id names.

    A child's id starts with its parent's, which still identifies the owner
    after Temporal has deleted the child's history.
    """

    from sqlalchemy import or_, select

    from api_service.db.base import async_session_maker
    from api_service.db.models import (
        TemporalExecutionCanonicalRecord,
        TemporalExecutionRecord,
        WorkflowCheckpointBranch,
        WorkflowCheckpointBranchTurn,
    )

    parts = run.removeprefix("merge-automation:").split(":")
    named = [run, *(":".join(parts[:end]) for end in range(1, len(parts) + 1))]
    async with async_session_maker() as session:
        recorded: list[str] = []
        for model in (TemporalExecutionCanonicalRecord, TemporalExecutionRecord):
            recorded += await session.scalars(
                select(model.workflow_id).where(
                    model.workflow_id.in_(named), model.owner_id.is_not(None)
                )
            )
        if recorded:
            return max(recorded, key=len)
        if not run.startswith("checkpoint-branch-"):
            return None
        # A branch turn is named after its branch, which names the source run.
        return await session.scalar(
            select(WorkflowCheckpointBranch.workflow_id)
            .outerjoin(WorkflowCheckpointBranchTurn)
            .where(
                or_(
                    WorkflowCheckpointBranch.branch_id.in_(parts[1:]),
                    WorkflowCheckpointBranchTurn.branch_turn_id.in_(parts[1:]),
                )
            )
            .limit(1)
        )


@cache
def _temporal() -> Any:
    from moonmind.workflows.temporal.client import TemporalClientAdapter

    return TemporalClientAdapter()


async def record_administrator_read(
    admission: OperatorAdmission,
    run: str,
    *,
    owner_id: str | None,
    what: str,
) -> None:
    """Record that an administrator read another person's run.

    The event belongs to the run's owner, who can see it. A failure to record
    propagates, so nothing is read unrecorded.
    """

    from sqlalchemy import select

    from api_service.db.base import async_session_maker
    from api_service.db.models import SettingsAuditEvent

    event = SettingsAuditEvent
    reader = UUID(admitted_owner_id(admission))
    key = run[: event.key.type.length]
    async with async_session_maker() as session:
        repeated = await session.scalar(
            select(event.id)
            .where(
                event.key == key,
                event.scope == "owner",
                event.event_type == ADMINISTRATOR_READ_EVENT,
                event.actor_user_id == reader,
                event.reason == what,
                event.created_at >= datetime.now(UTC) - _SAME_READ,
            )
            .limit(1)
        )
        if repeated is not None:
            return
        session.add(
            event(
                event_type=ADMINISTRATOR_READ_EVENT,
                key=key,
                scope="owner",
                user_id=UUID(owner_id or OPERATOR_OWNER_ID),
                actor_user_id=reader,
                reason=what,
                created_at=datetime.now(UTC),
            )
        )
        await session.commit()


__all__ = [
    "ADMINISTRATOR_READ_EVENT",
    "RunAccess",
    "may_access_run",
    "owner_search_attributes",
    "owns_run",
    "principal_owner_id",
    "reaches_every_run",
    "reads_every_run",
    "record_administrator_read",
    "run_key",
    "run_owner_id",
]
