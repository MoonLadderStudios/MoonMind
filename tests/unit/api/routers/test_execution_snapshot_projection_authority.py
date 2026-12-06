"""Execution routes surface projection-authority rejections (#5496).

When the shared projection mutator rejects a snapshot or plan lineage write,
the route fails instead of writing the same fields directly, so a response
never reports lineage that was not persisted. These tests drive the routes
against real SQLite rows, so the mutator sees the stored identity it guards.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.api.routers import executions as executions_module
from api_service.api.routers.executions import (
    _get_service,
    get_temporal_client,
    router,
)
from api_service.core import sync as execution_sync
from api_service.db.base import get_async_session
from api_service.db.models import (
    Base,
    MoonMindWorkflowState,
    TemporalArtifactLink,
    TemporalExecutionCanonicalRecord,
    TemporalExecutionOwnerType,
    TemporalExecutionProjectionSyncState,
    TemporalExecutionRecord,
    TemporalWorkflowType,
)
from moonmind.config.settings import settings
from moonmind.workflows.temporal.service import TemporalExecutionService
from tests.helpers.execution_api import _override_user_dependencies

_SOURCE_ID = "mm:rerun-source"
_DESTINATION_ID = "mm:rerun-destination"
_SOURCE_SNAPSHOT = "art_source_snapshot"
_SOURCE_PLAN_MEMO = {
    "omnigent_execution_plan_ref": "omnigent-execution-plan:sha256:" + "a" * 64,
    "omnigent_execution_plan_digest": "sha256:" + "a" * 64,
    "omnigent_execution_plan_artifact_ref": "art_source_plan",
}
_SOURCE_PARAMETERS = {
    "targetRuntime": "omnigent",
    "workflow": {"instructions": "Retry the original task."},
    "omnigentExecutionPlan": {
        "planRef": _SOURCE_PLAN_MEMO["omnigent_execution_plan_ref"],
        "planDigest": _SOURCE_PLAN_MEMO["omnigent_execution_plan_digest"],
        "planArtifactRef": "art_source_plan",
        "taskInputSnapshotRef": _SOURCE_SNAPSHOT,
        "taskInputSnapshotDigest": "sha256:" + "b" * 64,
    },
}
_STORED_AT = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _execution_rows(
    workflow_id: str,
    *,
    memo: dict[str, Any],
    artifact_refs: list[str],
    parameters: dict[str, Any] | None = None,
    state: MoonMindWorkflowState = MoonMindWorkflowState.EXECUTING,
) -> tuple[TemporalExecutionCanonicalRecord, TemporalExecutionRecord]:
    fields: dict[str, Any] = {
        "workflow_id": workflow_id,
        "run_id": f"run-{workflow_id}",
        "namespace": "moonmind",
        "workflow_type": TemporalWorkflowType.USER_WORKFLOW,
        "owner_id": "owner-1",
        "owner_type": TemporalExecutionOwnerType.USER,
        "state": state,
        "close_status": None,
        "entry": "run",
        "search_attributes": {},
        "memo": dict(memo),
        "artifact_refs": list(artifact_refs),
        "parameters": dict(parameters or {"targetRuntime": "omnigent"}),
        "started_at": _STORED_AT,
        "updated_at": _STORED_AT,
        "closed_at": None,
    }
    canonical = TemporalExecutionCanonicalRecord(**fields)
    projection = TemporalExecutionRecord(
        **fields,
        projection_version=1,
        last_synced_at=_STORED_AT,
        sync_state=TemporalExecutionProjectionSyncState.FRESH,
        sync_error=None,
    )
    return canonical, projection


@pytest_asyncio.fixture
async def session_factory(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/projection-authority.db", future=True
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _seed_source(session: AsyncSession) -> TemporalExecutionCanonicalRecord:
    canonical, projection = _execution_rows(
        _SOURCE_ID,
        memo={
            "title": "Original task",
            "task_input_snapshot_ref": _SOURCE_SNAPSHOT,
            "task_input_snapshot_version": 1,
            "task_input_snapshot_source_kind": "create",
            **_SOURCE_PLAN_MEMO,
        },
        artifact_refs=[_SOURCE_SNAPSHOT, "art_source_plan"],
        parameters=_SOURCE_PARAMETERS,
        state=MoonMindWorkflowState.FAILED,
    )
    session.add_all([canonical, projection])
    await session.commit()
    return canonical


def _recording_mutator_errors(monkeypatch: pytest.MonkeyPatch) -> list[Exception]:
    """Record what the shared mutator raises, then let it propagate unchanged."""
    errors: list[Exception] = []
    mutate = execution_sync.mutate_execution_projection

    async def _recording(*args: Any, **kwargs: Any) -> Any:
        try:
            return await mutate(*args, **kwargs)
        except Exception as exc:
            errors.append(exc)
            raise

    monkeypatch.setattr(execution_sync, "mutate_execution_projection", _recording)
    return errors


def _route_app(
    monkeypatch: pytest.MonkeyPatch, session: AsyncSession, service: AsyncMock
) -> FastAPI:
    """The executions router on a real session; Temporal is the only double."""
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[_get_service] = lambda: service
    temporal_client = AsyncMock()
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client
    app.dependency_overrides[get_async_session] = lambda: session
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(
        settings.temporal_dashboard, "temporal_workflow_editing_enabled", True
    )
    return app


async def _rerun(
    monkeypatch: pytest.MonkeyPatch,
    session: AsyncSession,
    *,
    route: str,
    source: TemporalExecutionCanonicalRecord,
    destination: TemporalExecutionRecord,
    raise_app_exceptions: bool = False,
) -> httpx.Response:
    """Rerun the source through POST /rerun or an exact RequestRerun update."""
    service = AsyncMock()
    if route == "rerun":
        service.describe_execution.return_value = source
        service._full_rerun_parameters = Mock(
            side_effect=TemporalExecutionService._full_rerun_parameters
        )
        service.create_execution.return_value = destination
        path, body = f"/api/executions/{_SOURCE_ID}/rerun", None
    else:
        # The route reuses the source snapshot for the execution the update
        # reports: a fresh one for a terminal source, else the same workflow.
        service.describe_execution.side_effect = [source, destination]
        service.update_execution.return_value = {
            "accepted": True,
            "applied": "continue_as_new",
            "message": "Rerun requested.",
            "workflow_id": destination.workflow_id,
        }
        # The snapshot artifact body is not under test here.
        monkeypatch.setattr(
            executions_module,
            "_exact_rerun_parameters_from_snapshot",
            AsyncMock(return_value=None),
        )
        path = f"/api/executions/{_SOURCE_ID}/update"
        body = {"updateName": "RequestRerun"}
    app = _route_app(monkeypatch, session, service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=app, raise_app_exceptions=raise_app_exceptions
        ),
        base_url="http://test",
    ) as client:
        return await client.post(path, json=body)


async def _stored_destination(
    session_factory,
) -> tuple[list[TemporalExecutionCanonicalRecord | TemporalExecutionRecord], list[Any]]:
    async with session_factory() as fresh:
        rows = [
            row
            for row in (
                await fresh.get(TemporalExecutionCanonicalRecord, _DESTINATION_ID),
                await fresh.get(TemporalExecutionRecord, _DESTINATION_ID),
            )
            if row is not None
        ]
        links = (
            await fresh.execute(
                select(TemporalArtifactLink).where(
                    TemporalArtifactLink.workflow_id == _DESTINATION_ID
                )
            )
        ).scalars().all()
    return rows, list(links)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["rerun", "update"])
async def test_rerun_persists_snapshot_lineage_through_the_mutator(
    monkeypatch: pytest.MonkeyPatch, session_factory, route: str
) -> None:
    """The supported journey: the mutator persists what the response reports."""
    async with session_factory() as session:
        source = await _seed_source(session)
        destination_canonical, destination = _execution_rows(
            _DESTINATION_ID, memo={"title": "Rerun"}, artifact_refs=[]
        )
        session.add_all([destination_canonical, destination])
        await session.commit()

        response = await _rerun(
            monkeypatch, session, route=route, source=source, destination=destination
        )

    assert response.status_code == (201 if route == "rerun" else 200)
    body = response.json()
    execution = body if route == "rerun" else body["execution"]
    assert execution["workflowId"] == _DESTINATION_ID
    assert execution["taskInputSnapshot"]["artifactRef"] == _SOURCE_SNAPSHOT
    assert execution["taskInputSnapshot"]["sourceKind"] == "rerun"
    rows, links = await _stored_destination(session_factory)
    assert len(rows) == 2
    for row in rows:
        assert row.memo["task_input_snapshot_ref"] == _SOURCE_SNAPSHOT
        assert row.memo["task_input_snapshot_source_kind"] == "rerun"
        assert _SOURCE_SNAPSHOT in row.artifact_refs
        if route == "rerun":
            # POST /rerun also binds the source plan through the canonical owner.
            for key, value in _SOURCE_PLAN_MEMO.items():
                assert row.memo[key] == value
    assert [(link.artifact_id, link.link_type) for link in links] == [
        (_SOURCE_SNAPSHOT, "input.original_snapshot")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["rerun", "update"])
async def test_rerun_fails_on_conflicting_snapshot_identity_without_writing_lineage(
    monkeypatch: pytest.MonkeyPatch, session_factory, route: str
) -> None:
    """A destination that already stores another snapshot rejects the rerun.

    The mutator's rejection is the failure the caller sees; neither the
    rejected snapshot nor the source plan reaches the destination rows.
    """
    stored_memo = {
        "title": "Rerun",
        "task_input_snapshot_ref": "art_other_snapshot",
        "task_input_snapshot_version": 1,
        "task_input_snapshot_source_kind": "create",
    }
    async with session_factory() as session:
        source = await _seed_source(session)
        destination_canonical, destination = _execution_rows(
            _DESTINATION_ID, memo=stored_memo, artifact_refs=["art_other_snapshot"]
        )
        session.add_all([destination_canonical, destination])
        await session.commit()

        with pytest.raises(
            ValueError, match="^execution snapshot identity is immutable$"
        ):
            await _rerun(
                monkeypatch,
                session,
                route=route,
                source=source,
                destination=destination,
                raise_app_exceptions=True,
            )

    rows, links = await _stored_destination(session_factory)
    assert len(rows) == 2
    for row in rows:
        assert row.memo == stored_memo
        assert row.artifact_refs == ["art_other_snapshot"]
    assert links == []


@pytest.mark.asyncio
async def test_rerun_without_destination_rows_does_not_report_unpersisted_lineage(
    monkeypatch: pytest.MonkeyPatch, session_factory
) -> None:
    """No durable destination row: the response carries no snapshot/plan lineage."""
    async with session_factory() as session:
        source = await _seed_source(session)
        # Created by the service but never persisted: no execution owner row.
        _canonical, destination = _execution_rows(
            _DESTINATION_ID, memo={"title": "Rerun"}, artifact_refs=[]
        )
        errors = _recording_mutator_errors(monkeypatch)

        response = await _rerun(
            monkeypatch, session, route="rerun", source=source, destination=destination
        )

    assert response.status_code == 500
    assert [str(error) for error in errors] == [
        "projection mutation has no execution owner"
    ]
    for lineage in (
        _SOURCE_SNAPSHOT,
        "art_source_plan",
        _SOURCE_PLAN_MEMO["omnigent_execution_plan_ref"],
    ):
        assert lineage not in response.text
    assert destination.memo == {"title": "Rerun"}
    assert destination.artifact_refs == []
    rows, links = await _stored_destination(session_factory)
    assert rows == []
    assert links == []


@pytest.mark.asyncio
async def test_in_place_exact_rerun_relabels_its_stored_snapshot(
    monkeypatch: pytest.MonkeyPatch, session_factory
) -> None:
    """RequestRerun on a running workflow re-admits the snapshot it already stores.

    Only the snapshot's source kind changes, which the mutator would reject as
    an identity change, so the route takes its explicit relabel branch.
    """
    async with session_factory() as session:
        canonical, projection = _execution_rows(
            _SOURCE_ID,
            memo={
                "title": "Running task",
                "task_input_snapshot_ref": _SOURCE_SNAPSHOT,
                "task_input_snapshot_version": 1,
                "task_input_snapshot_source_kind": "create",
            },
            artifact_refs=[_SOURCE_SNAPSHOT],
            parameters=_SOURCE_PARAMETERS,
        )
        session.add_all([canonical, projection])
        await session.commit()

        response = await _rerun(
            monkeypatch, session, route="update", source=canonical, destination=projection
        )

    assert response.status_code == 200
    snapshot = response.json()["execution"]["taskInputSnapshot"]
    assert snapshot["artifactRef"] == _SOURCE_SNAPSHOT
    assert snapshot["sourceKind"] == "rerun"
    async with session_factory() as fresh:
        for model in (TemporalExecutionCanonicalRecord, TemporalExecutionRecord):
            row = await fresh.get(model, _SOURCE_ID)
            assert row.memo["task_input_snapshot_ref"] == _SOURCE_SNAPSHOT
            assert row.memo["task_input_snapshot_source_kind"] == "rerun"
            assert row.artifact_refs == [_SOURCE_SNAPSHOT]
        links = (
            await fresh.execute(
                select(TemporalArtifactLink).where(
                    TemporalArtifactLink.workflow_id == _SOURCE_ID
                )
            )
        ).scalars().all()
    assert [(link.artifact_id, link.link_type) for link in links] == [
        (_SOURCE_SNAPSHOT, "input.original_snapshot")
    ]
