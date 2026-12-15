from __future__ import annotations

from moonmind.schemas.workflow_control_models import WorkflowControlTarget

from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api_service.db.models import Base, SettingsAuditEvent
from api_service.services.system_operations import (
    SystemOperationValidationError,
    SystemOperationsService,
    WorkerOperationCommand,
)


def _idempotency_key(value: str) -> str:
    return f"unit-{value}"


@pytest.fixture
def system_operations_session_maker(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/system-ops.db")

    async def _setup():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio_run = __import__("asyncio").run
    asyncio_run(_setup())
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    yield session_maker
    asyncio_run(engine.dispose())


class FakeTemporalService:
    def __init__(self) -> None:
        self.pause_calls = 0
        self.resume_calls = 0

    async def send_quiesce_pause_signal(self, *, request_id, batch, on_progress):
        self.pause_calls += 1
        batch.enumerated = True
        batch.targets = [WorkflowControlTarget(workflowId="fixture-workflow", runId="fixture-run", updateId=request_id, state="safe_point")]
        await on_progress(batch)
        return batch

    async def send_quiesce_resume_signal(self, *, request_id, batch, on_progress):
        self.resume_calls += 1
        batch.enumerated = True
        batch.targets = [WorkflowControlTarget(workflowId="fixture-workflow", runId="fixture-run", updateId=request_id, state="resumed")]
        await on_progress(batch)
        return batch


@pytest.mark.asyncio
async def test_worker_snapshot_defaults_and_projects_sanitized_audit(
    system_operations_session_maker,
) -> None:
    async with system_operations_session_maker() as session:
        actor_id = uuid4()
        session.add(
            SettingsAuditEvent(
                event_type="operation_invoked",
                key="operations.workers",
                scope="system",
                actor_user_id=actor_id,
                new_value_json={
                    "action": "pause",
                    "mode": "drain",
                    "status": "succeeded",
                    "token": "should-not-render",
                },
                reason="Maintenance",
            )
        )
        await session.commit()

        snapshot = await SystemOperationsService(
            session, temporal_service=FakeTemporalService()
        ).snapshot()

    assert snapshot.system.workers_paused is False
    assert snapshot.audit.latest[0].action == "pause"
    assert snapshot.audit.latest[0].actor_user_id == actor_id
    dumped = snapshot.model_dump(by_alias=True)
    assert "should-not-render" not in snapshot.model_dump_json()
    # Pause is the only worker operation: no drain mode, drain metrics or
    # command catalog is reported.
    assert set(dumped) == {"system", "audit", "signalStatus", "control"}
    assert "mode" not in dumped["system"]
    assert "mode" not in dumped["audit"]["latest"][0]


@pytest.mark.asyncio
async def test_pause_requires_reason_confirmation_and_has_idempotency_key(
    system_operations_session_maker,
) -> None:
    async with system_operations_session_maker() as session:
        service = SystemOperationsService(session, temporal_service=FakeTemporalService())

        with pytest.raises(SystemOperationValidationError, match="confirmation"):
            await service.submit(
                WorkerOperationCommand(
                    action="pause",
                    reason="Maint",
                    idempotencyKey=_idempotency_key("missing-confirmation"),
                ),
                actor_user_id=uuid4(),
            )
        with pytest.raises(SystemOperationValidationError, match="reason"):
            await service.submit(
                WorkerOperationCommand(
                    action="pause",
                    confirmation="Pause workers confirmed",
                    idempotencyKey=_idempotency_key("missing-reason"),
                ),
                actor_user_id=uuid4(),
            )

        snapshot = await service.submit(
            WorkerOperationCommand(
                action="pause",
                reason="Maint",
                confirmation="Pause workers confirmed",
                idempotencyKey=_idempotency_key("pause"),
            ),
            actor_user_id=uuid4(),
        )

    assert snapshot.system.workers_paused is True
    assert snapshot.signal_status == "succeeded"


@pytest.mark.parametrize(
    "retired", [{"mode": "drain"}, {"mode": "quiesce"}, {"forceResume": True}]
)
def test_retired_drain_inputs_are_rejected(retired) -> None:
    """A stale client cannot ask for an admission-only drain or a forced resume."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        WorkerOperationCommand(
            action="pause",
            reason="Maint",
            confirmation="confirmed",
            idempotencyKey=_idempotency_key("retired"),
            **retired,
        )


@pytest.mark.asyncio
async def test_pause_and_resume_delegate_to_temporal_signal_methods(
    system_operations_session_maker,
) -> None:
    temporal = FakeTemporalService()
    async with system_operations_session_maker() as session:
        service = SystemOperationsService(session, temporal_service=temporal)

        await service.submit(
            WorkerOperationCommand(
                action="pause",
                reason="Stop claims",
                confirmation="Pause workers confirmed",
                idempotencyKey=_idempotency_key("quiesce"),
            ),
            actor_user_id=uuid4(),
        )
        await service.submit(
            WorkerOperationCommand(
                action="resume",
                reason="Done",
                idempotencyKey=_idempotency_key("resume"),
            ),
            actor_user_id=uuid4(),
        )

    assert temporal.pause_calls == 1
    assert temporal.resume_calls == 1


@pytest.mark.asyncio
async def test_submit_returns_actual_subsystem_signal_status(
    system_operations_session_maker,
) -> None:
    async with system_operations_session_maker() as session:
        service = SystemOperationsService(session, temporal_service=FakeTemporalService())

        snapshot = await service.submit(
            WorkerOperationCommand(
                action="pause",
                reason="Stop claims",
                confirmation="Pause workers confirmed",
                idempotencyKey=_idempotency_key("signal-status"),
            ),
            actor_user_id=uuid4(),
        )

    assert snapshot.signal_status == "succeeded"


@pytest.mark.asyncio
async def test_pause_and_resume_retain_requested_state_when_signal_handler_is_missing(
    system_operations_session_maker,
) -> None:
    async with system_operations_session_maker() as session:
        service = SystemOperationsService(session, temporal_service=object())

        snapshot = await service.submit(
            WorkerOperationCommand(
                action="pause",
                reason="Stop claims",
                confirmation="Pause workers confirmed",
                idempotencyKey=_idempotency_key("missing-pause-handler"),
            ),
            actor_user_id=uuid4(),
        )
        assert snapshot.signal_status == "requested"
        assert snapshot.control is not None
        assert snapshot.control.enumerated is False

        snapshot = await service.submit(
            WorkerOperationCommand(
                action="resume",
                reason="Done",
                idempotencyKey=_idempotency_key("missing-resume-handler"),
            ),
            actor_user_id=uuid4(),
        )
        assert snapshot.signal_status == "requested"
        assert snapshot.control is not None
        assert snapshot.control.enumerated is False

@pytest.mark.asyncio
async def test_duplicate_idempotency_key_reuses_existing_operation_without_side_effects(
    system_operations_session_maker,
) -> None:
    actor_id = uuid4()
    temporal = FakeTemporalService()
    async with system_operations_session_maker() as session:
        service = SystemOperationsService(session, temporal_service=temporal)
        command = WorkerOperationCommand(
            action="pause",
            reason="Stop claims",
            confirmation="Pause workers confirmed",
            idempotencyKey=_idempotency_key("explicit-duplicate"),
        )

        first = await service.submit(command, actor_user_id=actor_id)
        second = await service.submit(command, actor_user_id=actor_id)
        result = await session.execute(select(SettingsAuditEvent))
        audit_events = result.scalars().all()

    assert first.signal_status == "succeeded"
    assert second.signal_status == "succeeded"
    assert temporal.pause_calls == 1
    assert len(audit_events) == 1


@pytest.mark.asyncio
async def test_reusing_idempotency_key_for_different_command_is_rejected(
    system_operations_session_maker,
) -> None:
    async with system_operations_session_maker() as session:
        service = SystemOperationsService(session, temporal_service=FakeTemporalService())
        await service.submit(
            WorkerOperationCommand(
                action="pause",
                reason="Maint",
                confirmation="Pause workers confirmed",
                idempotencyKey=_idempotency_key("conflict"),
            ),
            actor_user_id=uuid4(),
        )

        with pytest.raises(SystemOperationValidationError, match="idempotency"):
            await service.submit(
                WorkerOperationCommand(
                    action="resume",
                    reason="Done",
                    idempotencyKey=_idempotency_key("conflict"),
                ),
                actor_user_id=uuid4(),
            )


@pytest.mark.asyncio
async def test_pause_recorded_by_the_retired_drain_mode_stays_paused_until_resumed(
    system_operations_session_maker,
) -> None:
    """An admission pause from before drain mode was removed survives the upgrade."""
    from api_service.db.models import SettingsOverride
    from moonmind.workflows.temporal.service import TemporalExecutionService

    temporal = FakeTemporalService()
    async with system_operations_session_maker() as session:
        session.add(
            SettingsOverride(
                key="operations.workers.pause_state",
                schema_version=1,
                value_version=4,
                value_json={
                    "workersPaused": True,
                    "controlRequestId": "legacy-drain",
                    "mode": "drain",
                    "reason": "Host maintenance",
                    "version": 4,
                    "updatedAt": "2026-12-01T00:00:00+00:00",
                },
            )
        )
        session.add(
            SettingsAuditEvent(
                event_type="operation_invoked",
                key="operations.workers",
                scope="system",
                reason="Host maintenance",
                new_value_json={
                    "action": "pause",
                    "target": "workers",
                    "mode": "drain",
                    "status": "succeeded",
                    "resultStatus": "succeeded",
                    "signalStatus": "succeeded",
                    "requestedState": "paused",
                    "idempotencyKey": "legacy-drain",
                    "commandFingerprint": "workers|pause|drain",
                    "control": None,
                },
            )
        )
        await session.commit()
        service = SystemOperationsService(session, temporal_service=temporal)

        paused = await service.snapshot()
        assert paused.system.workers_paused is True
        assert paused.system.reason == "Host maintenance"
        assert paused.control is None
        assert paused.audit.latest[0].result_status == "succeeded"
        assert await TemporalExecutionService(session).check_system_paused() is True
        assert temporal.pause_calls == 0

        # The recorded request is still an idempotent pause.
        replay = await service.submit(
            WorkerOperationCommand(
                action="pause",
                reason="Host maintenance",
                confirmation="confirmed",
                idempotencyKey="legacy-drain",
            ),
            actor_user_id=None,
        )
        assert replay.system.version == 4

        resumed = await service.submit(
            WorkerOperationCommand(
                action="resume",
                reason="Maintenance complete",
                idempotencyKey="after-upgrade",
            ),
            actor_user_id=None,
        )
        assert resumed.system.workers_paused is False
        assert resumed.system.version == 5
        assert await TemporalExecutionService(session).check_system_paused() is False
    assert temporal.resume_calls == 1


@pytest.mark.asyncio
async def test_operation_audit_persists_non_secret_command_metadata(
    system_operations_session_maker,
) -> None:
    actor_id = uuid4()
    async with system_operations_session_maker() as session:
        service = SystemOperationsService(session, temporal_service=FakeTemporalService())
        await service.submit(
            WorkerOperationCommand(
                action="pause",
                reason="Maint",
                confirmation="Pause workers confirmed",
                idempotencyKey=_idempotency_key("audit"),
            ),
            actor_user_id=actor_id,
        )
        result = await session.execute(select(SettingsAuditEvent))
        audit = result.scalar_one()

    assert audit.event_type == "operation_invoked"
    assert audit.key == "operations.workers"
    assert audit.scope == "system"
    assert audit.actor_user_id == actor_id
    assert audit.reason == "Maint"
    assert audit.new_value_json["action"] == "pause"
    assert audit.new_value_json["target"] == "workers"
    assert "mode" not in audit.new_value_json
    assert audit.new_value_json["status"] == "succeeded"
    assert audit.new_value_json["resultStatus"] == "succeeded"
    assert audit.new_value_json["idempotencyKey"] == _idempotency_key("audit")
    assert "confirmation" not in audit.new_value_json


@pytest.mark.asyncio
async def test_snapshot_projects_audit_target_result_and_idempotency_key(
    system_operations_session_maker,
) -> None:
    actor_id = uuid4()
    async with system_operations_session_maker() as session:
        service = SystemOperationsService(session, temporal_service=FakeTemporalService())
        snapshot = await service.submit(
            WorkerOperationCommand(
                action="pause",
                reason="Maint",
                confirmation="Pause workers confirmed",
                idempotencyKey=_idempotency_key("projected-audit"),
            ),
            actor_user_id=actor_id,
        )

    latest = snapshot.audit.latest[0]
    assert latest.actor_user_id == actor_id
    assert latest.target == "workers"
    assert latest.result_status == "succeeded"
    assert latest.signal_status == "succeeded"
    assert latest.idempotency_key == _idempotency_key("projected-audit")


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_state", [False, True])
@pytest.mark.parametrize("conflicting", [False, True])
async def test_concurrent_command_identity_has_one_durable_owner(
    system_operations_session_maker, existing_state, conflicting,
):
    import asyncio
    from sqlalchemy import func

    if existing_state:
        async with system_operations_session_maker() as session:
            await SystemOperationsService(session).submit(WorkerOperationCommand(
                action="pause", reason="Existing state",
                confirmation="pause", idempotencyKey="seed-state",
            ), actor_user_id=None)

    # Hold the interleaving at a real transaction boundary. Without the authority
    # lock, both sessions pass the lookup and allocate the same next generation.
    class InterleavedService(SystemOperationsService):
        async def _persist_audit(self, *args, **kwargs):
            await asyncio.sleep(0.02)
            return await super()._persist_audit(*args, **kwargs)

    async def submit(action):
        async with system_operations_session_maker() as session:
            return await InterleavedService(session).submit(WorkerOperationCommand(
                action=action,
                reason="Concurrent command", confirmation="confirmed",
                idempotencyKey="concurrent-identity",
            ), actor_user_id=None)

    results = await asyncio.gather(
        submit("pause"), submit("resume" if conflicting else "pause"),
        return_exceptions=True,
    )

    successes = [result for result in results if not isinstance(result, Exception)]
    errors = [result for result in results if isinstance(result, Exception)]
    assert len(successes) == (1 if conflicting else 2), results
    if conflicting:
        assert len(errors) == 1
        assert isinstance(errors[0], SystemOperationValidationError)
        assert errors[0].code == "worker_operation_idempotency_conflict"
    else:
        assert not errors
    assert all(result.system.version == 1 + int(existing_state) for result in successes)
    async with system_operations_session_maker() as session:
        count = await session.scalar(select(func.count()).select_from(SettingsAuditEvent))
        assert count == 1 + int(existing_state)
        snapshot = await SystemOperationsService(session).snapshot()
        assert snapshot.system.version == 1 + int(existing_state)
        assert any(event.idempotency_key == "concurrent-identity" for event in snapshot.audit.latest)


@pytest.mark.asyncio
@pytest.mark.parametrize("states", [None, ["failed"], ["unknown"], ["pending"], ["resumed", "failed"], ["resumed"]])
async def test_resume_command_remains_actionable_until_every_target_confirms(
    system_operations_session_maker, states,
):
    from moonmind.schemas.workflow_control_models import WorkflowControlBatch

    async with system_operations_session_maker() as session:
        service = SystemOperationsService(session)
        command = WorkerOperationCommand(
            action="resume", reason="Resume workflows", idempotencyKey="resume-evidence",
        )
        snapshot = await service.submit(command, actor_user_id=None)
        assert snapshot.system.workers_paused is False
        if states is not None:
            audit = await service._audit_event_by_idempotency_key("resume-evidence")
            batch = WorkflowControlBatch.model_validate(audit.new_value_json["control"])
            batch.enumerated = True
            batch.targets = [WorkflowControlTarget(
                workflowId=f"workflow-{i}", runId=f"run-{i}", updateId=f"update-{i}", state=state,
            ) for i, state in enumerate(states)]
            await service._persist_control_progress(audit.id, batch)
        snapshot = await service.snapshot()
        if states != ["resumed"]:
            retried = await service.submit(command.model_copy(update={
                "idempotency_key": "resume-evidence-retry",
            }), actor_user_id=None)
            assert retried.control.generation == snapshot.control.generation + 1
            assert retried.control.request_id == "resume-evidence-retry"


@pytest.mark.asyncio
async def test_command_refreshes_state_loaded_before_another_session_commits(
    system_operations_session_maker,
):
    async with system_operations_session_maker() as session:
        service = SystemOperationsService(session)
        pause = WorkerOperationCommand(
            action="pause", reason="Maintain admission", confirmation="pause",
            idempotencyKey="initial-state",
        )
        await service.submit(pause, actor_user_id=None)
        stale_row = await service._state_row()
        assert stale_row.value_json["version"] == 1
        async with system_operations_session_maker() as other_session:
            await SystemOperationsService(other_session).submit(WorkerOperationCommand(
                action="resume", reason="Another operator resumed", idempotencyKey="other-session",
            ), actor_user_id=None)
        # The existing ORM identity must be refreshed after the authority lock.
        result = await service.submit(pause.model_copy(update={
            "idempotency_key": "latest-state",
        }), actor_user_id=None)
        assert result.system.version == 3
        assert stale_row.value_json["version"] == 3
        assert result.system.workers_paused is True


# ---- Bounded pause/resume reconciliation (MoonMind#3953) ----

class EmptyEnumerationTemporalService(FakeTemporalService):
    """Visibility finds no eligible UserWorkflow runs for the request."""

    async def send_quiesce_pause_signal(self, *, request_id, batch, on_progress):
        self.pause_calls += 1
        batch.enumerated = True
        batch.targets = []
        batch.enumeration_policy = "test-policy"
        await on_progress(batch)
        return batch


@pytest.mark.asyncio
async def test_empty_enumeration_is_terminal_without_fanout(
    system_operations_session_maker,
) -> None:
    """No eligible runs must not read as quiesced and must not re-enumerate."""
    temporal = EmptyEnumerationTemporalService()
    async with system_operations_session_maker() as session:
        service = SystemOperationsService(session, temporal_service=temporal)
        snapshot = await service.submit(
            WorkerOperationCommand(
                action="pause",
                reason="Stop claims",
                confirmation="Pause workers confirmed",
                idempotencyKey=_idempotency_key("empty-enumeration"),
            ),
            actor_user_id=uuid4(),
        )

        assert snapshot.control is not None
        assert snapshot.control.targets == []
        assert snapshot.control.status == "empty"
        assert snapshot.signal_status == "empty"

        reread = await service.snapshot()

    assert temporal.pause_calls == 1
    assert reread.control is not None
    assert reread.control.status == "empty"
    assert reread.signal_status == "empty"


@pytest.mark.asyncio
async def test_new_terminal_dispositions_survive_stale_observers(
    system_operations_session_maker,
) -> None:
    """already_terminal/unsupported/superseded are never overwritten by stale reads."""
    from moonmind.schemas.workflow_control_models import (
        WorkflowControlBatch,
        WorkflowControlTarget,
    )

    async with system_operations_session_maker() as session:
        service = SystemOperationsService(session, temporal_service=object())
        await service.submit(
            WorkerOperationCommand(
                action="pause",
                reason="Stop claims",
                confirmation="Pause workers confirmed",
                idempotencyKey=_idempotency_key("terminal-evidence"),
            ),
            actor_user_id=uuid4(),
        )
        audit = await service._audit_event_by_idempotency_key(
            _idempotency_key("terminal-evidence")
        )
        assert audit is not None
        stored = WorkflowControlBatch.model_validate(
            audit.new_value_json["control"]
        )
        assert stored.enumerated is False
        confirmed = stored.model_copy(deep=True)
        confirmed.enumerated = True
        confirmed.targets = [
            WorkflowControlTarget(
                workflowId="closed-workflow", runId="run-closed",
                updateId="update-closed", state="already_terminal",
                reason="workflow_already_terminal",
            ),
            WorkflowControlTarget(
                workflowId="foreign-workflow", runId="run-foreign",
                updateId="update-foreign", state="unsupported",
                reason="control_protocol_unsupported",
            ),
            WorkflowControlTarget(
                workflowId="replaced-workflow", runId="run-old",
                updateId="update-replaced", state="superseded",
                reason="control_generation_superseded",
            ),
        ]
        await service._persist_control_progress(audit.id, confirmed)

        stale = confirmed.model_copy(deep=True)
        for target in stale.targets:
            target.state, target.reason = "pending", "safe_point_pending"
        merged = await service._persist_control_progress(audit.id, stale)

        assert [target.state for target in merged.targets] == [
            "already_terminal", "unsupported", "superseded",
        ]
        # One satisfied target plus two attention targets stays partial.
        assert merged.status == "partial"


@pytest.mark.asyncio
async def test_replayed_progress_cannot_change_request_authority(
    system_operations_session_maker,
) -> None:
    """Reads reconcile only the stored authorized command, never a new scope."""
    from moonmind.schemas.workflow_control_models import WorkflowControlBatch

    async with system_operations_session_maker() as session:
        service = SystemOperationsService(session, temporal_service=FakeTemporalService())
        await service.submit(
            WorkerOperationCommand(
                action="pause",
                reason="Stop claims",
                confirmation="Pause workers confirmed",
                idempotencyKey=_idempotency_key("authority-scope"),
            ),
            actor_user_id=uuid4(),
        )
        audit = await service._audit_event_by_idempotency_key(
            _idempotency_key("authority-scope")
        )
        assert audit is not None
        stored = WorkflowControlBatch.model_validate(
            audit.new_value_json["control"]
        )

        tampered_action = stored.model_copy(deep=True)
        tampered_action.action = "Resume"
        with pytest.raises(ValueError, match="request authority"):
            await service._persist_control_progress(audit.id, tampered_action)

        tampered_generation = stored.model_copy(deep=True)
        tampered_generation.generation += 1
        with pytest.raises(ValueError, match="request authority"):
            await service._persist_control_progress(audit.id, tampered_generation)

        tampered_request = stored.model_copy(deep=True)
        tampered_request.request_id = "another-request"
        with pytest.raises(ValueError, match="request authority"):
            await service._persist_control_progress(audit.id, tampered_request)

        await session.rollback()
        reread = await service.snapshot()
        assert reread.control is not None
        assert reread.control.request_id == _idempotency_key("authority-scope")
        assert reread.control.action == "Pause"


@pytest.mark.asyncio
async def test_historical_operation_results_stay_separate_from_current(
    system_operations_session_maker,
) -> None:
    """A newer command keeps its own audit row; older evidence is untouched."""
    from moonmind.schemas.workflow_control_models import WorkflowControlBatch

    temporal = FakeTemporalService()
    async with system_operations_session_maker() as session:
        service = SystemOperationsService(session, temporal_service=temporal)
        await service.submit(
            WorkerOperationCommand(
                action="pause",
                reason="Stop claims",
                confirmation="Pause workers confirmed",
                idempotencyKey=_idempotency_key("history-pause"),
            ),
            actor_user_id=uuid4(),
        )
        await service.submit(
            WorkerOperationCommand(
                action="resume",
                reason="Done",
                idempotencyKey=_idempotency_key("history-resume"),
            ),
            actor_user_id=uuid4(),
        )

        pause_audit = await service._audit_event_by_idempotency_key(
            _idempotency_key("history-pause")
        )
        resume_audit = await service._audit_event_by_idempotency_key(
            _idempotency_key("history-resume")
        )
        assert pause_audit is not None and resume_audit is not None
        assert pause_audit.id != resume_audit.id
        pause_batch = WorkflowControlBatch.model_validate(
            pause_audit.new_value_json["control"]
        )
        resume_batch = WorkflowControlBatch.model_validate(
            resume_audit.new_value_json["control"]
        )
        assert pause_batch.action == "Pause"
        assert pause_batch.generation == 1
        assert [target.state for target in pause_batch.targets] == ["safe_point"]
        assert resume_batch.action == "Resume"
        assert resume_batch.generation == 2

        current = await service.snapshot()
        assert current.control is not None
        assert current.control.request_id == _idempotency_key("history-resume")
