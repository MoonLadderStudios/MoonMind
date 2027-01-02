"""Exclusive provider-effect state on the existing recurring occurrence row.

Construction requires the server-resolved occurrence ID and workflow ID.
No Activity/session attempt identifier is part of a dispatch effect key.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import select, update

from api_service.db.models import RecurringWorkflowRun


class GitHubDispatchOccurrenceStore:
    def __init__(self, session_factory: Callable[..., Any], *, occurrence_id: UUID,
                 workflow_id: str, scheduled_for: datetime):
        if scheduled_for.tzinfo is None:
            raise ValueError('Verified occurrence timestamp must be timezone-aware')
        self._session_factory = session_factory
        self._occurrence_id = occurrence_id
        self._workflow_id = workflow_id
        self._expected_at = scheduled_for.astimezone(timezone.utc)

    async def _record(self, session):
        result = await session.execute(select(RecurringWorkflowRun).where(
            RecurringWorkflowRun.id == self._occurrence_id,
            RecurringWorkflowRun.temporal_workflow_id == self._workflow_id,
        ))
        row = result.scalar_one_or_none()
        if row is None:
            raise ValueError('Verified recurring occurrence is not recorded')
        stored_for = row.scheduled_for
        if stored_for.tzinfo is None:
            # SQLite stores UTC timestamps without their tzinfo; PostgreSQL
            # uses timezone-aware timestamp columns.
            stored_for = stored_for.replace(tzinfo=timezone.utc)
        if stored_for.astimezone(timezone.utc) != self._expected_at:
            raise ValueError('Recurring occurrence time no longer matches admission')
        return row.github_dispatch_effects

    async def _compare_and_swap(self, session, previous, replacement):
        field = RecurringWorkflowRun.github_dispatch_effects
        result = await session.execute(update(RecurringWorkflowRun).where(
            RecurringWorkflowRun.id == self._occurrence_id,
            RecurringWorkflowRun.temporal_workflow_id == self._workflow_id,
            field.is_(None) if previous is None else field == previous,
        ).values(github_dispatch_effects=replacement).execution_options(synchronize_session=False))
        if result.rowcount == 1:
            await session.commit()
            return True
        await session.rollback()
        return False

    async def known_run_id(self, key: str) -> int | None:
        async with self._session_factory() as session:
            effects = await self._record(session)
            return (effects or {}).get(key, {}).get('run_id')

    async def claim(self, key: str) -> tuple[bool, int | None]:
        for _ in range(5):
            async with self._session_factory() as session:
                prior = await self._record(session)
                effects = dict(prior or {})
                if key in effects:
                    return False, effects[key]['run_id']
                effects[key] = {'run_id': None}
                if await self._compare_and_swap(session, prior, effects):
                    return True, None
        raise RuntimeError('Unable to commit an exclusive occurrence dispatch claim')

    async def record_run(self, key: str, run_id: int) -> None:
        if type(run_id) is not int or run_id <= 0:
            raise ValueError('Positive run ID required')
        for _ in range(5):
            async with self._session_factory() as session:
                prior = await self._record(session)
                effects = dict(prior or {})
                if key not in effects:
                    raise ValueError('Dispatch has no committed occurrence intent')
                old = effects[key]['run_id']
                if old is not None:
                    if old != run_id:
                        raise ValueError('Conflicting run ID for a retained occurrence')
                    return
                effects[key] = {'run_id': run_id}
                if await self._compare_and_swap(session, prior, effects):
                    return
        raise RuntimeError('Unable to record accepted occurrence dispatch evidence')


async def resolve_dispatch_occurrence(session_factory, *, definition_id: UUID,
        workflow_id: str, run_id: str, expected_at: datetime, plan_only: bool,
        original_owner: str | None) -> GitHubDispatchOccurrenceStore:
    """Register or adopt the scheduler's occurrence after original-start proof.

    Run-now requests have a record before their Temporal trigger; ordinary
    native cron starts register the same definition/time uniqueness owner.
    The caller has verified the original server-created scheduled start.
    """
    from api_service.db.models import (RecurringWorkflowDefinition,
        RecurringWorkflowRunOutcome, RecurringWorkflowRunTrigger)
    from moonmind.security.resource_owner import OPERATOR_OWNER_ID
    from moonmind.workflows.temporal.schedule_mapping import scheduled_definition_id

    if scheduled_definition_id(workflow_id) != definition_id or expected_at.tzinfo is None:
        raise ValueError('Dispatch must refer to a verified recurring occurrence')
    async with session_factory() as session:
        definition = (await session.execute(select(RecurringWorkflowDefinition).where(
            RecurringWorkflowDefinition.id == definition_id).with_for_update())).scalar_one_or_none()
        if definition is None:
            raise ValueError('Recurring dispatch definition no longer exists')
        owner = definition.owner_id if definition.owner_id != OPERATOR_OWNER_ID else definition.owner_user_id
        if str(owner or '') != str(original_owner or ''):
            raise ValueError('Recurring dispatch owner changed')
        result = await session.execute(select(RecurringWorkflowRun).where(
            RecurringWorkflowRun.definition_id == definition_id,
            RecurringWorkflowRun.scheduled_for == expected_at,
        ).with_for_update())
        record = result.scalar_one_or_none()
        if record is not None:
            if record.temporal_workflow_id not in (None, workflow_id):
                raise ValueError('Occurrence belongs to another Temporal workflow')
            if record.trigger is RecurringWorkflowRunTrigger.MANUAL and not plan_only:
                raise ValueError('Run now is limited to non-publishing plan-only dispatch')
            if record.outcome is RecurringWorkflowRunOutcome.SKIPPED:
                raise ValueError('Skipped recurring occurrence cannot dispatch')
            if record.temporal_workflow_id is None:
                record.temporal_workflow_id = workflow_id
                record.temporal_run_id = run_id
        else:
            record = RecurringWorkflowRun(definition_id=definition_id, scheduled_for=expected_at,
                trigger=RecurringWorkflowRunTrigger.SCHEDULE,
                outcome=RecurringWorkflowRunOutcome.ENQUEUED,
                temporal_workflow_id=workflow_id, temporal_run_id=run_id,
                dispatch_attempts=1, message='Native scheduled occurrence started.')
            session.add(record)
        await session.flush()
        occurrence_id = record.id
        await session.commit()
    return GitHubDispatchOccurrenceStore(session_factory, occurrence_id=occurrence_id,
        workflow_id=workflow_id, scheduled_for=expected_at)
