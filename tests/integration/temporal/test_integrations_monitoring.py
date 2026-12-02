"""Integration coverage for Temporal-side integrations monitoring flows."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.db.models import Base, MoonMindWorkflowState
from moonmind.workflows.temporal.service import (
    TemporalExecutionNotFoundError,
    TemporalExecutionService,
)
from tests.helpers.integration_monitoring import seed_integration_monitoring

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]


@asynccontextmanager
async def _db(tmp_path: Path):
    url = f"sqlite+aiosqlite:///{tmp_path}/integrations_monitoring.db"
    engine = create_async_engine(url, future=True)
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield maker
    finally:
        await engine.dispose()


async def test_callback_first_completion_uses_single_terminal_path(
    tmp_path: Path,
) -> None:
    async with _db(tmp_path) as maker:
        async with maker() as session:
            service = TemporalExecutionService(
                session,
                integration_poll_initial_seconds=5,
                integration_poll_max_seconds=30,
                integration_poll_jitter_ratio=0.0,
                client_adapter=AsyncMock(
                    start_workflow=AsyncMock(
                        side_effect=lambda *_args, **_kwargs: SimpleNamespace(
                            run_id=str(uuid4())
                        )
                    ),
                    namespace_retention_seconds=AsyncMock(return_value=86400),
                    describe_workflow=AsyncMock(return_value=None),
                ),
            )
            created = await service.create_execution(
                workflow_type="MoonMind.UserWorkflow",
                owner_id=uuid4(),
                title="Callback path",
                input_artifact_ref=None,
                plan_artifact_ref="artifact://plan/1",
                manifest_artifact_ref=None,
                failure_policy=None,
                initial_parameters={},
                idempotency_key=None,
            )
            configured = await seed_integration_monitoring(
                service,
                workflow_id=created.workflow_id,
                integration_name="openclaw",
                correlation_id="corr-callback",
                external_operation_id="task-callback",
                provider_status="in_progress",
                callback_correlation_key="cb-callback",
                external_url="https://openclaw.example.test/tasks/task-callback",
            )
            assert configured.state is MoonMindWorkflowState.AWAITING_EXTERNAL

            completed = await service.ingest_integration_callback(
                integration_name="openclaw",
                callback_correlation_key="cb-callback",
                payload={
                    "event_type": "completed",
                    "provider_event_id": "evt-terminal",
                    "normalized_status": "completed",
                    "provider_status": "completed",
                },
                payload_artifact_ref="art_callback",
            )

            assert completed.state is MoonMindWorkflowState.EXECUTING
            assert completed.awaiting_external is False
            assert completed.integration_state["normalized_status"] == "completed"
            assert "art_callback" in completed.artifact_refs


async def test_duplicate_reordered_and_invalid_callbacks_are_safe(
    tmp_path: Path,
) -> None:
    async with _db(tmp_path) as maker:
        async with maker() as session:
            service = TemporalExecutionService(
                session,
                client_adapter=AsyncMock(
                    start_workflow=AsyncMock(
                        side_effect=lambda *_args, **_kwargs: SimpleNamespace(
                            run_id=str(uuid4())
                        )
                    ),
                    namespace_retention_seconds=AsyncMock(return_value=86400),
                    describe_workflow=AsyncMock(return_value=None),
                ),
            )
            created = await service.create_execution(
                workflow_type="MoonMind.UserWorkflow",
                owner_id=uuid4(),
                title="Callback safety",
                input_artifact_ref=None,
                plan_artifact_ref="artifact://plan/3",
                manifest_artifact_ref=None,
                failure_policy=None,
                initial_parameters={},
                idempotency_key=None,
            )
            await seed_integration_monitoring(
                service,
                workflow_id=created.workflow_id,
                integration_name="openclaw",
                correlation_id="corr-safe",
                external_operation_id="task-safe",
                provider_status="running",
                callback_correlation_key="cb-safe",
            )

            first = await service.ingest_integration_callback(
                integration_name="openclaw",
                callback_correlation_key="cb-safe",
                payload={
                    "event_type": "status_changed",
                    "provider_event_id": "evt-dup",
                    "normalized_status": "running",
                    "provider_status": "running",
                },
                payload_artifact_ref=None,
            )
            assert first.integration_state["provider_event_ids_seen"] == ["evt-dup"]

            duplicate = await service.ingest_integration_callback(
                integration_name="openclaw",
                callback_correlation_key="cb-safe",
                payload={
                    "event_type": "status_changed",
                    "provider_event_id": "evt-dup",
                    "normalized_status": "running",
                    "provider_status": "running",
                },
                payload_artifact_ref=None,
            )
            assert "Ignored duplicate external event" in duplicate.memo["summary"]

            terminal = await service.ingest_integration_callback(
                integration_name="openclaw",
                callback_correlation_key="cb-safe",
                payload={
                    "event_type": "completed",
                    "provider_event_id": "evt-terminal",
                    "normalized_status": "completed",
                    "provider_status": "completed",
                },
                payload_artifact_ref=None,
            )
            assert terminal.integration_state["normalized_status"] == "completed"

            reordered = await service.ingest_integration_callback(
                integration_name="openclaw",
                callback_correlation_key="cb-safe",
                payload={
                    "event_type": "late-progress",
                    "provider_event_id": "evt-late",
                    "normalized_status": "running",
                    "provider_status": "running",
                },
                payload_artifact_ref=None,
            )
            assert reordered.integration_state["normalized_status"] == "completed"
            with pytest.raises(TemporalExecutionNotFoundError):
                await service.ingest_integration_callback(
                    integration_name="openclaw",
                    callback_correlation_key="missing-key",
                    payload={"event_type": "completed"},
                    payload_artifact_ref=None,
                )


async def test_failure_and_cancel_paths_keep_integration_status_compact(
    tmp_path: Path,
) -> None:
    async with _db(tmp_path) as maker:
        async with maker() as session:
            service = TemporalExecutionService(
                session,
                client_adapter=AsyncMock(
                    start_workflow=AsyncMock(
                        side_effect=lambda *_args, **_kwargs: SimpleNamespace(
                            run_id=str(uuid4())
                        )
                    ),
                    namespace_retention_seconds=AsyncMock(return_value=86400),
                    describe_workflow=AsyncMock(return_value=None),
                ),
            )
            created = await service.create_execution(
                workflow_type="MoonMind.UserWorkflow",
                owner_id=uuid4(),
                title="Failure path",
                input_artifact_ref=None,
                plan_artifact_ref="artifact://plan/4",
                manifest_artifact_ref=None,
                failure_policy=None,
                initial_parameters={},
                idempotency_key=None,
            )
            await seed_integration_monitoring(
                service,
                workflow_id=created.workflow_id,
                integration_name="openclaw",
                correlation_id="corr-failure",
                external_operation_id="task-failure",
                provider_status="in_progress",
                callback_correlation_key="cb-failure",
            )
            failed = await service.ingest_integration_callback(
                integration_name="openclaw",
                callback_correlation_key="cb-failure",
                payload={
                    "event_type": "failed",
                    "provider_event_id": "evt-failed",
                    "normalized_status": "failed",
                    "provider_status": "failed",
                    "provider_summary": {"reason": "provider_500"},
                },
                payload_artifact_ref=None,
            )

            assert failed.memo["error_category"] == "integration_error"
            assert failed.integration_state["normalized_status"] == "failed"

            pending_cancel = await service.cancel_execution(
                workflow_id=created.workflow_id,
                reason="operator stop",
                graceful=True,
            )

            assert pending_cancel.state is MoonMindWorkflowState.EXECUTING
            assert pending_cancel.close_status is None
            assert pending_cancel.integration_state["normalized_status"] == "failed"

            canceled = await service.record_terminal_state(
                workflow_id=created.workflow_id,
                state="canceled",
                close_status="canceled",
                summary="Execution canceled.",
            )
            assert canceled.state is MoonMindWorkflowState.CANCELED
            assert canceled.integration_state["normalized_status"] == "failed"
