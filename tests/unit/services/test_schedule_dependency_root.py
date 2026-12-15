"""Schedule producers persist one verified dependency root."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from api_service.services.recurring_workflows_service import RecurringWorkflowsService
from moonmind.config.settings import settings
from moonmind.security.operator_admission import OperatorAdmission
from tests.artifact_access import access_for_test
from tests.unit.workflows.temporal.test_saved_work_retention_4017 import (
    _complete_artifact,
    _service,
    temporal_db,
)

pytestmark = pytest.mark.asyncio


async def test_create_disabled_schedule_records_verified_input_root(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(settings.workflow, "default_runtime", "codex_cli")
    async with temporal_db(tmp_path) as maker, maker() as session:
        artifacts = _service(session, tmp_path)
        source = await _complete_artifact(
            artifacts,
            principal="system",
            payload=b'{"instructions":"saved input"}',
            content_type="application/json",
        )
        adapter = SimpleNamespace(
            create_schedule=AsyncMock(),
            resolve_workflow_task_queue=MagicMock(return_value="mm.workflow.user.v2"),
        )
        schedules = RecurringWorkflowsService(
            session, temporal_client_adapter=adapter, artifact_service=artifacts
        )
        definition = await schedules.create_definition(
            name="Frozen input",
            description=None,
            enabled=False,
            schedule_type="cron",
            cron="0 6 * * *",
            timezone="UTC",
            scope_type="personal",
            scope_ref=None,
            owner_user_id=None,
            target={
                "workflowType": "MoonMind.UserWorkflow",
                "inputArtifactRef": source.artifact_id,
                "initialParameters": {
                    "targetRuntime": "codex",
                    "instructions": "Use saved input",
                },
            },
            policy={},
            actor=OperatorAdmission(via="loopback"),
        )
        assert definition.input_artifact_root_id is not None
        closure = await artifacts.verified_dependencies(
            root_artifact_id=definition.input_artifact_root_id,
            access=access_for_test("operator"),
        )
        assert closure is not None
        assert {entry.artifact_id for entry in closure.dependencies} == {
            source.artifact_id
        }
        assert all(entry.required for entry in closure.dependencies)
        await artifacts.sweep_lifecycle(
            principal="service:sweeper", now=datetime.now(UTC) + timedelta(days=400)
        )
        assert (
            await artifacts.read(
                artifact_id=source.artifact_id, access=access_for_test("system")
            )
        )[1] == b'{"instructions":"saved input"}'


async def test_backfill_commits_completed_page_before_next_page_failure(
    tmp_path, monkeypatch
):
    from uuid import UUID

    from api_service.db.models import (
        RecurringWorkflowDefinition,
        RecurringWorkflowScheduleType,
        RecurringWorkflowScopeType,
    )

    monkeypatch.setattr(settings.workflow, "default_runtime", "codex_cli")
    async with temporal_db(tmp_path) as maker:
        async with maker() as session:
            artifacts = _service(session, tmp_path)
            source = await _complete_artifact(
                artifacts,
                principal="system",
                payload=b'{"instructions":"original"}',
                content_type="application/json",
            )
            ids = [UUID(int=1), UUID(int=2)]
            for ident in ids:
                session.add(
                    RecurringWorkflowDefinition(
                        id=ident,
                        name="legacy",
                        enabled=False,
                        schedule_type=RecurringWorkflowScheduleType.CRON,
                        cron="0 6 * * *",
                        timezone="UTC",
                        scope_type=RecurringWorkflowScopeType.PERSONAL,
                        target={
                            "workflowType": "MoonMind.UserWorkflow",
                            "inputArtifactRef": source.artifact_id,
                            "initialParameters": {"targetRuntime": "codex"},
                        },
                        policy={},
                        temporal_schedule_id=f"mm-schedule:{ident}",
                        version=1,
                    )
                )
            await session.commit()
            for ident in ids:
                await artifacts.link_artifact(
                    artifact_id=source.artifact_id,
                    principal="system",
                    execution_ref={
                        "namespace": "default",
                        "workflow_id": f"mm-schedule:{ident}",
                        "run_id": "original",
                        "link_type": "input.instructions",
                    },
                )
            schedules = RecurringWorkflowsService(session, artifact_service=artifacts)
            monkeypatch.setattr(
                schedules,
                "_refresh_managed_bootstrap_target",
                AsyncMock(return_value=False),
            )
            real_execute = session.execute
            pages = 0

            async def interrupted(statement, *args, **kwargs):
                nonlocal pages
                if str(statement).startswith(
                    "SELECT recurring_workflow_definitions.id "
                ):
                    pages += 1
                    if pages == 2:
                        raise RuntimeError("synthetic next-page interruption")
                return await real_execute(statement, *args, **kwargs)

            monkeypatch.setattr(session, "execute", interrupted)
            with pytest.raises(RuntimeError, match="next-page"):
                await schedules.refresh_managed_bootstrap_schedules(limit=1)
            await session.rollback()
        async with maker() as observer:
            first = await observer.get(RecurringWorkflowDefinition, ids[0])
            second = await observer.get(RecurringWorkflowDefinition, ids[1])
            assert first.input_artifact_root_id is not None
            assert first.version == second.version == 1
            assert second.input_artifact_root_id is None


async def test_legacy_nonplan_cannot_adopt_unlinked_system_artifact(tmp_path):
    from uuid import uuid4

    from api_service.services.recurring_workflows_service import (
        RecurringWorkflowValidationError,
    )

    async with temporal_db(tmp_path) as maker, maker() as session:
        artifacts = _service(session, tmp_path)
        source = await _complete_artifact(
            artifacts, principal="system", payload=b"unrelated"
        )
        schedules = RecurringWorkflowsService(session, artifact_service=artifacts)
        with pytest.raises(
            RecurringWorkflowValidationError, match="cannot read artifact"
        ):
            await schedules._retain_target_artifacts(
                {"inputArtifactRef": source.artifact_id}, definition_id=uuid4()
            )


async def test_injected_standalone_service_does_not_commit_schedule_owner(tmp_path):
    from uuid import uuid4

    from api_service.db.models import TemporalArtifact
    from moonmind.security.operator_admission import OperatorAdmission
    from moonmind.workflows.temporal.artifacts import ArtifactAccessContext

    async with temporal_db(tmp_path) as maker:
        async with maker() as session:
            artifacts = _service(session, tmp_path)
            source = await _complete_artifact(
                artifacts, principal="system", payload=b"original"
            )
            source_id = source.artifact_id
            original_type = source.content_type
            source.content_type = "application/x-pending-owner-change"
            schedules = RecurringWorkflowsService(session, artifact_service=artifacts)
            root_id = await schedules._retain_target_artifacts(
                {"inputArtifactRef": source_id},
                definition_id=uuid4(),
                access=ArtifactAccessContext.for_operator(
                    OperatorAdmission(via="loopback")
                ),
            )
            await session.rollback()
        async with maker() as observer:
            assert await observer.get(TemporalArtifact, root_id) is None
            assert (
                await observer.get(TemporalArtifact, source_id)
            ).content_type == original_type


_AUTHORED = b'{"instructions":"saved input"}'


async def _saved_schedule(session, tmp_path, monkeypatch, *, payload=_AUTHORED):
    """Save a schedule the way the console does, through the real producers."""
    monkeypatch.setattr(settings.workflow, "default_runtime", "codex_cli")
    artifacts = _service(session, tmp_path)
    source = await _complete_artifact(
        artifacts,
        principal="system",
        payload=payload,
        content_type="application/json",
    )
    adapter = SimpleNamespace(
        create_schedule=AsyncMock(),
        update_schedule=AsyncMock(),
        pause_schedule=AsyncMock(),
        resolve_workflow_task_queue=MagicMock(return_value="mm.workflow.user.v2"),
    )
    schedules = RecurringWorkflowsService(
        session, temporal_client_adapter=adapter, artifact_service=artifacts
    )
    definition = await schedules.create_definition(
        name="Saved input",
        description=None,
        enabled=False,
        schedule_type="cron",
        cron="0 6 * * *",
        timezone="UTC",
        scope_type="personal",
        scope_ref=None,
        owner_user_id=None,
        target=_target(source.artifact_id),
        policy={},
        actor=OperatorAdmission(via="loopback"),
    )
    return artifacts, schedules, definition, source


def _target(input_artifact_id):
    return {
        "workflowType": "MoonMind.UserWorkflow",
        "inputArtifactRef": input_artifact_id,
        "initialParameters": {
            "targetRuntime": "codex",
            "instructions": "Use saved input",
        },
    }


def _empty_artifact_storage(tmp_path):
    """Lose every stored object while the database keeps its artifact rows."""
    import shutil

    shutil.rmtree(tmp_path / "artifacts")


async def _refresh(schedules, monkeypatch):
    # Launch authority is not under test; the pass still visits each schedule.
    monkeypatch.setattr(
        schedules, "_refresh_managed_bootstrap_target", AsyncMock(return_value=False)
    )
    return await schedules.refresh_managed_bootstrap_schedules()


async def _read(artifacts, artifact_id):
    return (
        await artifacts.read(artifact_id=artifact_id, access=access_for_test("system"))
    )[1]


async def test_refresh_puts_back_saved_inputs_that_storage_lost(tmp_path, monkeypatch):
    from moonmind.workflows.temporal.artifacts import TemporalArtifactBytesMissingError

    async with temporal_db(tmp_path) as maker, maker() as session:
        artifacts, schedules, definition, source = await _saved_schedule(
            session, tmp_path, monkeypatch
        )
        _empty_artifact_storage(tmp_path)
        with pytest.raises(TemporalArtifactBytesMissingError):
            await _read(artifacts, source.artifact_id)

        refreshed = await _refresh(schedules, monkeypatch)

        assert refreshed.failures == ()
        assert await _read(artifacts, source.artifact_id) == _AUTHORED
        # The whole saved revision is usable again, not only the authored input.
        closure = await artifacts.verified_dependencies(
            root_artifact_id=definition.input_artifact_root_id,
            access=access_for_test("operator"),
        )
        assert {entry.artifact_id for entry in closure.dependencies} == {
            source.artifact_id
        }


async def test_occurrence_starts_from_saved_inputs_that_storage_lost(
    tmp_path, monkeypatch
):
    """The run that finds the loss must not be the one that pays for it."""
    from temporalio import activity

    from moonmind.workflows.temporal import client as temporal_client
    from moonmind.workflows.temporal.artifacts import (
        ArtifactAccessContext,
        ExecutionRef,
    )

    async with temporal_db(tmp_path) as maker, maker() as session:
        artifacts, schedules, definition, source = await _saved_schedule(
            session, tmp_path, monkeypatch
        )
        # What Temporal starts every occurrence of this schedule with.
        _workflow_type, start_input = schedules._workflow_bundle_for_definition(
            definition
        )
        workflow_id = f"mm:{definition.id}-2026-12-14T22:00:00Z"
        monkeypatch.setattr(
            activity,
            "info",
            lambda: SimpleNamespace(
                namespace="default", workflow_id=workflow_id, workflow_run_id="run-1"
            ),
        )

        class _Temporal:
            async def get_client(self):
                return SimpleNamespace(namespace="default")

            async def read_scheduled_workflow_start_input(self, _workflow_id, *, run_id):
                return start_input

        monkeypatch.setattr(temporal_client, "TemporalClientAdapter", _Temporal)
        _empty_artifact_storage(tmp_path)

        admitted = await artifacts.readmit_scheduled_inputs(
            artifact_ids=None,
            execution=ExecutionRef(
                namespace="default",
                workflow_id=workflow_id,
                run_id="run-1",
                link_type="input.execution_plan",
            ),
        )

        assert (
            admitted["scheduled_input_artifact_ref"]
            == definition.input_artifact_root_id
        )
        _artifact, body = await artifacts.read(
            artifact_id=source.artifact_id,
            access=ArtifactAccessContext.for_execution(workflow_id),
        )
        assert body == _AUTHORED


async def test_replaced_input_is_no_longer_kept(tmp_path, monkeypatch):
    """Copies follow the saved revision, so edits do not accumulate them."""
    from moonmind.workflows.temporal.artifacts import TemporalArtifactBytesMissingError

    async with temporal_db(tmp_path) as maker, maker() as session:
        artifacts, schedules, definition, first = await _saved_schedule(
            session, tmp_path, monkeypatch
        )
        second = await _complete_artifact(
            artifacts,
            principal="system",
            payload=b'{"instructions":"edited input"}',
            content_type="application/json",
        )
        await schedules.update_definition(
            definition,
            target=_target(second.artifact_id),
            actor=OperatorAdmission(via="loopback"),
        )
        _empty_artifact_storage(tmp_path)

        await _refresh(schedules, monkeypatch)

        assert await _read(artifacts, second.artifact_id) == (
            b'{"instructions":"edited input"}'
        )
        with pytest.raises(TemporalArtifactBytesMissingError):
            await _read(artifacts, first.artifact_id)


async def test_revision_published_by_a_refresh_pass_is_kept_too(tmp_path, monkeypatch):
    """Deployment refreshes republish a schedule far more often than edits do."""
    from moonmind.workflows.temporal.artifacts import ArtifactAccessContext

    replanned = b'{"instructions":"replanned input"}'
    async with temporal_db(tmp_path) as maker, maker() as session:
        artifacts, schedules, _definition, _first = await _saved_schedule(
            session, tmp_path, monkeypatch
        )
        second = await _complete_artifact(
            artifacts,
            principal="system",
            payload=replanned,
            content_type="application/json",
        )
        await session.commit()

        async def publish_revision(saved):
            target = _target(second.artifact_id)
            saved.input_artifact_root_id = await schedules._retain_target_artifacts(
                target,
                definition_id=saved.id,
                access=ArtifactAccessContext.for_operator(
                    OperatorAdmission(via="loopback")
                ),
            )
            saved.target = target
            saved.version += 1
            return True

        monkeypatch.setattr(
            schedules, "_refresh_managed_bootstrap_target", publish_revision
        )
        monkeypatch.setattr(schedules, "_ensure_schedule_action_current", AsyncMock())
        published = await schedules.refresh_managed_bootstrap_schedules()
        assert (published.refreshed, published.failures) == (1, ())
        _empty_artifact_storage(tmp_path)

        await _refresh(schedules, monkeypatch)

        assert await _read(artifacts, second.artifact_id) == replanned


async def test_copy_of_an_existing_schedule_survives_a_refresh_that_fails(
    tmp_path, monkeypatch
):
    """A schedule that cannot be re-planned today must still keep its inputs."""
    from sqlalchemy import delete

    from api_service.db.models import RecurringWorkflowInputCopy

    async with temporal_db(tmp_path) as maker, maker() as session:
        artifacts, schedules, _definition, source = await _saved_schedule(
            session, tmp_path, monkeypatch
        )
        # As saved before schedules kept copies.
        await session.execute(delete(RecurringWorkflowInputCopy))
        await session.commit()
        monkeypatch.setattr(
            schedules,
            "_refresh_managed_bootstrap_target",
            AsyncMock(side_effect=RuntimeError("launch authority is not ready")),
        )
        failed = await schedules.refresh_managed_bootstrap_schedules()
        assert "launch authority is not ready" in failed.failures[0]
        _empty_artifact_storage(tmp_path)

        await _refresh(schedules, monkeypatch)

        assert await _read(artifacts, source.artifact_id) == _AUTHORED


async def test_copy_that_differs_from_the_recorded_digest_is_not_put_back(
    tmp_path, monkeypatch
):
    from sqlalchemy import update

    from api_service.db.models import RecurringWorkflowInputCopy
    from moonmind.workflows.temporal.artifacts import TemporalArtifactBytesMissingError

    async with temporal_db(tmp_path) as maker, maker() as session:
        artifacts, schedules, _definition, source = await _saved_schedule(
            session, tmp_path, monkeypatch
        )
        await session.execute(
            update(RecurringWorkflowInputCopy)
            .where(RecurringWorkflowInputCopy.artifact_id == source.artifact_id)
            .values(body=b'{"instructions":"something else"}')
        )
        await session.commit()
        _empty_artifact_storage(tmp_path)

        await _refresh(schedules, monkeypatch)

        with pytest.raises(TemporalArtifactBytesMissingError, match=source.artifact_id):
            await _read(artifacts, source.artifact_id)


async def test_input_too_large_to_copy_is_still_reported_by_name(tmp_path, monkeypatch):
    from moonmind.workflows.temporal import artifacts as artifact_module

    monkeypatch.setattr(artifact_module, "SCHEDULE_INPUT_COPY_MAX_BYTES", 8)
    async with temporal_db(tmp_path) as maker, maker() as session:
        artifacts, schedules, _definition, source = await _saved_schedule(
            session, tmp_path, monkeypatch
        )
        _empty_artifact_storage(tmp_path)

        await _refresh(schedules, monkeypatch)

        with pytest.raises(
            artifact_module.TemporalArtifactBytesMissingError, match=source.artifact_id
        ):
            await _read(artifacts, source.artifact_id)
