"""Concurrent recurring Create retries on PostgreSQL keep one definition.

MoonLadderStudios/MoonMind#5664: the request-key unique index and the
definition row lock decide which retry saves; every other retry resumes it.
"""

import asyncio

import pytest
from sqlalchemy import select

from api_service.db import models
from moonmind.config.settings import settings
from tests.support.isolated_postgres import isolated_postgres
from tests.unit.services.test_recurring_workflows_service import (
    _ControlledScheduleAdapter,
    _create_keyed_definition,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]


def _tables():
    tables = {models.RecurringWorkflowDefinition.__table__}
    while True:
        closure = tables | {
            fk.column.table for table in tables for fk in table.foreign_keys
        }
        if closure == tables:
            return list(tables)
        tables = closure


@pytest.mark.parametrize("failure", [None, "after_accept"])
async def test_concurrent_same_key_creates_keep_one_definition(
    monkeypatch, control_plane_postgres_url, failure
):
    from api_service.services.recurring_workflows_service import (
        RecurringScheduleSyncPendingError,
    )

    monkeypatch.setenv("MOONMIND_TEST_POSTGRES_URL", control_plane_postgres_url)
    monkeypatch.setattr(settings.workflow, "default_runtime", "codex_cli")
    adapter = _ControlledScheduleAdapter(*([failure] if failure else []))
    async with isolated_postgres(_tables()) as sessions:
        attempts = [sessions() for _ in range(4)]
        try:
            results = await asyncio.gather(
                *(_create_keyed_definition(session, adapter) for session in attempts),
                return_exceptions=True,
            )
        finally:
            for session in attempts:
                await session.close()
        async with sessions() as session:
            stored = list(
                (
                    await session.execute(select(models.RecurringWorkflowDefinition))
                ).scalars()
            )

    assert len(stored) == 1
    saved_id = stored[0].id
    for result in results:
        if isinstance(result, RecurringScheduleSyncPendingError):
            # Only the attempt whose acknowledgment was lost reports pending.
            assert failure == "after_accept"
            assert result.definition_id == saved_id
        else:
            assert not isinstance(result, BaseException), result
            assert result.id == saved_id
    assert list(adapter.schedules) == [f"mm-schedule:{saved_id}"]
