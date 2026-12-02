"""Seed integration monitoring state on an existing execution.

No API creates integration monitoring state any more, but callbacks,
``ExternalEvent`` signals and lifecycle transitions still act on executions
that already carry it. Tests seed that stored shape through the service's own
state helpers so they exercise the same records a configured execution has.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from moonmind.workflows.temporal.service import (
    MoonMindWorkflowState,
    TemporalExecutionService,
)


async def seed_integration_monitoring(
    service: TemporalExecutionService,
    *,
    workflow_id: str,
    integration_name: str,
    external_operation_id: str,
    normalized_status: str = "running",
    provider_status: str | None = None,
    callback_correlation_key: str | None = None,
    correlation_id: str | None = None,
    external_url: str | None = None,
) -> Any:
    """Store active monitoring state and its callback correlation row."""

    record = await service._require_source_execution(workflow_id)
    now = datetime.now(UTC)
    state: dict[str, Any] = {
        "integration_name": service._normalize_integration_name(integration_name),
        "correlation_id": correlation_id or uuid4().hex,
        "external_operation_id": external_operation_id,
        "normalized_status": service._parse_integration_status(normalized_status),
        "provider_status": provider_status,
        "started_at": now.isoformat(),
        "last_observed_at": now.isoformat(),
        "monitor_attempt_count": 0,
        "callback_supported": callback_correlation_key is not None,
        "result_refs": [],
        "callback_correlation_key": callback_correlation_key,
        "provider_event_ids_seen": [],
        "next_poll_at": None,
        "poll_interval_seconds": None,
        "external_url": external_url,
        "provider_summary": {"task_queue": service._integration_task_queue},
    }
    service._set_poll_schedule(
        state,
        observed_at=now,
        recommended_poll_seconds=None,
        status_changed=True,
    )
    record.integration_state = state
    service._set_waiting_metadata(
        record,
        waiting_reason=service._integration_waiting_reason(state),
        attention_required=False,
    )
    service._set_state(record, MoonMindWorkflowState.AWAITING_EXTERNAL)
    await service._sync_integration_correlation_record(record)
    await service._session.commit()
    await service._session.refresh(record)
    return await service._sync_projection_best_effort(record)
