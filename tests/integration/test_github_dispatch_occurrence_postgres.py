"""Prove that the occurrence claim survives separate sessions and races."""
import asyncio
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from api_service.db import models
from api_service.services.github_dispatch_occurrence import GitHubDispatchOccurrenceStore
from tests.support.isolated_postgres import isolated_postgres

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]


def _tables():
    tables = {models.RecurringWorkflowRun.__table__}
    while True:
        closure = tables | {fk.column.table for table in tables for fk in table.foreign_keys}
        if closure == tables:
            return list(tables)
        tables = closure


async def test_dispatch_effect_claim_is_exclusive_and_durable(monkeypatch, control_plane_postgres_url):
    monkeypatch.setenv('MOONMIND_TEST_POSTGRES_URL', control_plane_postgres_url)
    scheduled = datetime(2027, 1, 1, 20, tzinfo=timezone.utc)
    definition_id = uuid4()
    occurrence_id = uuid4()
    workflow_id = f'mm:{definition_id}-2027-01-01T20:00:00Z'
    async with isolated_postgres(_tables()) as sessions:
        async with sessions() as session:
            session.add(models.RecurringWorkflowDefinition(id=definition_id,
                name='Dispatch fixture', cron='0 20 * * *', timezone='UTC', target={}, policy={}))
            session.add(models.RecurringWorkflowRun(id=occurrence_id,
                definition_id=definition_id, scheduled_for=scheduled,
                temporal_workflow_id=workflow_id))
            await session.commit()
        def store():
            return GitHubDispatchOccurrenceStore(sessions, occurrence_id=occurrence_id,
                workflow_id=workflow_id, scheduled_for=scheduled)
        claims = await asyncio.gather(*(store().claim('fixture') for _ in range(5)))
        assert claims.count((True, None)) == 1
        assert claims.count((False, None)) == 4
        await store().record_run('fixture', 42)
        assert await store().claim('fixture') == (False, 42)
        with pytest.raises(ValueError, match='Conflicting run ID'):
            await store().record_run('fixture', 43)
        assert await store().claim('fixture') == (False, 42)
