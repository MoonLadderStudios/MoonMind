"""Retired ``MoonMind.ManifestIngest`` intent is never admitted.

The native Manifest product is gone, so every entry point that could start
or restart Manifest work rejects it before any artifact read, provider
resolution, Temporal call, or persisted effect. Ordinary work and ordinary
files that happen to be called "manifest" keep working.
"""

from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from moonmind.security.operator_admission import OperatorAdmission
from tests.artifact_access import access_for_test


@asynccontextmanager
async def _temporal_db(tmp_path: Path):
    from api_service.db.models import Base
    from moonmind.config.settings import settings

    original_backend = settings.workflow.temporal_artifact_backend
    original_root = settings.workflow.temporal_artifact_root
    settings.workflow.temporal_artifact_backend = "local_fs"
    settings.workflow.temporal_artifact_root = str(tmp_path / "artifacts")
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/retired_manifest_admission.db", future=True
    )
    factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()
        settings.workflow.temporal_artifact_backend = original_backend
        settings.workflow.temporal_artifact_root = original_root


async def _insert_historical_manifest_record(session, *, state=None):
    from api_service.db.models import (
        MoonMindWorkflowState,
        TemporalExecutionCanonicalRecord,
        TemporalExecutionOwnerType,
        TemporalWorkflowType,
    )

    record = TemporalExecutionCanonicalRecord(
        workflow_id=f"mm:historical-manifest:{uuid4().hex[:8]}",
        run_id=uuid4().hex,
        namespace="default",
        workflow_type=TemporalWorkflowType.MANIFEST_INGEST,
        owner_id=str(uuid4()),
        owner_type=TemporalExecutionOwnerType.USER,
        state=state or MoonMindWorkflowState.COMPLETED,
        entry="manifest",
        manifest_ref="artifact://manifest/historical",
        parameters={"task": {"instructions": "historical manifest work"}},
    )
    session.add(record)
    await session.commit()
    await session.refresh(record)
    return record


# ---------------------------------------------------------------------------
# No authoring surface
# ---------------------------------------------------------------------------


def test_served_api_and_cli_offer_no_manifest_or_vector_authoring() -> None:
    """The mounted app and CLI serve ordinary work but no Manifest authoring."""
    import re

    from typer.testing import CliRunner

    from api_service.main import app as production_app
    from moonmind.cli import app as cli_app

    paths = set(production_app.openapi().get("paths", {}))
    assert "/api/executions" in paths
    assert not any(
        path == "/api/manifests" or path.startswith("/api/manifests/") for path in paths
    )
    vector_backend = re.compile(
        r"qdrant|milvus|pgvector|vector[-_ ]?(db|store|service|index)|embeddings?",
        re.IGNORECASE,
    )
    assert not any(vector_backend.search(path) for path in paths)
    # OpenAPI omits include_in_schema=False routes, so probe the served app too.
    client = TestClient(production_app, raise_server_exceptions=False)
    for retired_path in ("/api/manifests", "/api/manifests/anything"):
        assert client.get(retired_path).status_code == 404, retired_path

    retired_cli = CliRunner().invoke(cli_app, ["manifest", "--help"], color=False)
    assert retired_cli.exit_code != 0


# ---------------------------------------------------------------------------
# New submissions
# ---------------------------------------------------------------------------


def test_create_request_schema_rejects_retired_manifest_ingest() -> None:
    from moonmind.schemas.temporal_models import CreateExecutionRequest

    with pytest.raises(ValidationError, match="was retired"):
        CreateExecutionRequest.model_validate(
            {
                "workflowType": "MoonMind.ManifestIngest",
                "initialParameters": {"task": {"instructions": "retired"}},
                "manifestArtifactRef": "artifact://manifest/historical",
            }
        )


def test_http_create_rejects_retired_manifest_ingest_before_the_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from api_service.api.routers.executions import (
        _get_service,
        get_temporal_client,
        router,
    )
    from api_service.auth_providers import (
        get_instance_access,
        get_instance_access_optional,
    )
    from api_service.db.base import get_async_session
    from moonmind.config.settings import settings

    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    admission = OperatorAdmission(via="loopback")
    app.dependency_overrides[_get_service] = lambda: service
    app.dependency_overrides[get_temporal_client] = lambda: SimpleNamespace()
    app.dependency_overrides[get_instance_access] = lambda: admission
    app.dependency_overrides[get_instance_access_optional] = lambda: admission
    app.dependency_overrides[get_async_session] = lambda: AsyncMock()
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "submit_enabled", True)

    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = test_client.post(
            "/api/executions",
            json={
                "workflowType": "MoonMind.ManifestIngest",
                "initialParameters": {"task": {"instructions": "copied history"}},
                "manifestArtifactRef": "artifact://manifest/historical",
                "idempotencyKey": f"ingress-{uuid4()}",
            },
        )

    assert response.status_code == 422, response.text
    assert "was retired" in response.text
    service.create_execution.assert_not_awaited()


@pytest.mark.asyncio
async def test_service_create_rejects_before_profile_artifact_or_launch_effects(
    tmp_path: Path,
) -> None:
    """Stale runtime/profile inputs cannot mask the retirement rejection."""
    from moonmind.workflows.temporal.service import (
        TemporalExecutionService,
        TemporalExecutionValidationError,
    )

    async with _temporal_db(tmp_path) as session:
        service = TemporalExecutionService(session)
        service._validate_readable_temporal_artifact_ref = AsyncMock()  # type: ignore[method-assign]
        service._client_adapter.start_workflow = AsyncMock()  # type: ignore[attr-defined]
        stale_parameters = {
            "task": {
                "instructions": "retired",
                "targetRuntime": "stale-runtime",
                "providerProfileRef": "stale-profile",
            },
            "targetRuntime": "stale-runtime",
        }
        with patch(
            "moonmind.workflows.temporal.service."
            "require_launch_target_provider_profile_runtime",
            new=AsyncMock(),
        ) as provider_guard:
            with pytest.raises(TemporalExecutionValidationError, match="was retired"):
                await service.create_execution(
                    workflow_type="MoonMind.ManifestIngest",
                    owner_id=uuid4(),
                    title=None,
                    input_artifact_ref=None,
                    plan_artifact_ref=None,
                    manifest_artifact_ref="artifact://manifest/1",
                    failure_policy=None,
                    initial_parameters=stale_parameters,
                    idempotency_key=f"retired-{uuid4()}",
                    _skip_pause_guard=True,
                )
            provider_guard.assert_not_awaited()
        service._validate_readable_temporal_artifact_ref.assert_not_awaited()  # type: ignore[attr-defined]
        service._client_adapter.start_workflow.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_retired_manifest_update_rejects_before_loading_the_source(
    tmp_path: Path,
) -> None:
    from moonmind.workflows.temporal.service import (
        RETIRED_MANIFEST_UPDATE_NAMES,
        TemporalExecutionService,
        TemporalExecutionValidationError,
    )

    assert RETIRED_MANIFEST_UPDATE_NAMES
    async with _temporal_db(tmp_path) as session:
        service = TemporalExecutionService(session)
        service._require_source_execution = AsyncMock()  # type: ignore[method-assign]
        for update_name in sorted(RETIRED_MANIFEST_UPDATE_NAMES):
            with pytest.raises(TemporalExecutionValidationError, match="was retired"):
                await service.update_execution(
                    workflow_id="mm:never-loaded", update_name=update_name
                )
        service._require_source_execution.assert_not_awaited()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Restarting historical Manifest rows
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fresh_rerun_from_historical_row_rejects_before_launch(
    tmp_path: Path,
) -> None:
    from moonmind.workflows.temporal.service import (
        TemporalExecutionService,
        TemporalExecutionValidationError,
    )

    async with _temporal_db(tmp_path) as session:
        record = await _insert_historical_manifest_record(session)
        service = TemporalExecutionService(session)
        service._client_adapter.start_workflow = AsyncMock()  # type: ignore[attr-defined]
        with pytest.raises(TemporalExecutionValidationError, match="was retired"):
            await service._create_fresh_rerun_execution(
                record,  # type: ignore[arg-type]
                input_artifact_ref=None,
                plan_artifact_ref=None,
                parameters_patch=None,
                idempotency_key=None,
            )
        service._client_adapter.start_workflow.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_request_rerun_update_on_historical_row_rejects(tmp_path: Path) -> None:
    from moonmind.workflows.temporal.service import (
        TemporalExecutionService,
        TemporalExecutionValidationError,
    )

    async with _temporal_db(tmp_path) as session:
        record = await _insert_historical_manifest_record(session)
        service = TemporalExecutionService(session)
        service._client_adapter.start_workflow = AsyncMock()  # type: ignore[attr-defined]
        with pytest.raises(TemporalExecutionValidationError, match="was retired"):
            await service.update_execution(
                workflow_id=record.workflow_id, update_name="RequestRerun"
            )
        service._client_adapter.start_workflow.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_retry_from_step_on_historical_row_rejects_before_reset(
    tmp_path: Path,
) -> None:
    from moonmind.workflows.temporal.service import (
        TemporalExecutionHistoricalTypeError,
        TemporalExecutionService,
    )

    async with _temporal_db(tmp_path) as session:
        record = await _insert_historical_manifest_record(session)
        service = TemporalExecutionService(session)
        service._client_adapter.reset_workflow_execution = AsyncMock()  # type: ignore[attr-defined]
        with pytest.raises(TemporalExecutionHistoricalTypeError):
            await service.retry_execution_from_step(
                record,  # type: ignore[arg-type]
                ledger_rows=[],
                idempotency_key=f"retry:{uuid4()}",
            )
        service._client_adapter.reset_workflow_execution.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_integration_callback_signals_historical_row_without_new_work(
    tmp_path: Path,
) -> None:
    from api_service.db.models import MoonMindWorkflowState
    from moonmind.workflows.temporal.service import TemporalExecutionService

    async with _temporal_db(tmp_path) as session:
        # Non-terminal, so the callback reaches the signal path.
        record = await _insert_historical_manifest_record(
            session, state=MoonMindWorkflowState.EXECUTING
        )
        service = TemporalExecutionService(session)
        service.create_execution = AsyncMock()  # type: ignore[method-assign]
        service.signal_execution = AsyncMock(return_value=record)  # type: ignore[method-assign]
        service.resolve_integration_callback_target = AsyncMock(  # type: ignore[method-assign]
            return_value=(
                SimpleNamespace(
                    workflow_id=record.workflow_id,
                    external_operation_id="ext-op-1",
                ),
                record,
            )
        )
        await service.ingest_integration_callback(
            integration_name="github",
            callback_correlation_key="key-1",
            payload={"status": "done"},
            payload_artifact_ref=None,
        )
        service.create_execution.assert_not_awaited()  # type: ignore[attr-defined]
        service.signal_execution.assert_awaited_once()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Ordinary work and ordinary "manifest" content stay supported
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ordinary_workflow_launches_and_keeps_a_generic_manifest_artifact_ref(
    tmp_path: Path,
) -> None:
    from api_service.db.models import TemporalExecutionCanonicalRecord
    from moonmind.workflows.temporal.service import TemporalExecutionService

    manifest_ref = "artifact://manifest/ordinary"
    async with _temporal_db(tmp_path) as session:
        service = TemporalExecutionService(session)
        service._validate_readable_temporal_artifact_ref = AsyncMock()  # type: ignore[method-assign]
        start_workflow = AsyncMock(
            return_value=SimpleNamespace(run_id=f"run-{uuid4().hex[:8]}")
        )
        service._client_adapter.start_workflow = start_workflow  # type: ignore[attr-defined]
        created = await service.create_execution(
            workflow_type="MoonMind.UserWorkflow",
            owner_id=uuid4(),
            title="ordinary work",
            input_artifact_ref="artifact://input/ordinary",
            plan_artifact_ref=None,
            manifest_artifact_ref=manifest_ref,
            failure_policy=None,
            initial_parameters={"workflow": {"instructions": "ordinary work"}},
            idempotency_key=f"ordinary-{uuid4()}",
            _skip_pause_guard=True,
        )

        start_workflow.assert_awaited_once()
        assert start_workflow.await_args.kwargs["memo"]["manifest_ref"] == manifest_ref
        assert created.memo["manifest_ref"] == manifest_ref
        assert manifest_ref in list(created.artifact_refs or [])
        stored = await session.get(
            TemporalExecutionCanonicalRecord, created.workflow_id
        )
        assert stored is not None
        assert str(stored.workflow_type.value) == "MoonMind.UserWorkflow"
        assert "rag" not in dict(stored.parameters or {})


@pytest.mark.asyncio
async def test_artifact_named_manifest_yaml_is_ordinary_content(tmp_path: Path) -> None:
    from api_service.db.models import TemporalArtifactRedactionLevel
    from moonmind.workflows.temporal import (
        LocalTemporalArtifactStore,
        TemporalArtifactRepository,
        TemporalArtifactService,
    )

    async with _temporal_db(tmp_path) as session:
        service = TemporalArtifactService(
            TemporalArtifactRepository(session),
            store=LocalTemporalArtifactStore(str(tmp_path / "artifacts")),
        )
        payload = b"name: ordinary-manifest\nkind: generic-artifact\n"
        principal = f"user:{uuid4()}"
        artifact, _upload = await service.create(
            principal=principal,
            content_type="application/x-yaml",
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            retention_class="standard",
            link=None,
            metadata_json={"filename": "manifest.yaml"},
            encryption=None,
            redaction_level=TemporalArtifactRedactionLevel.NONE,
        )
        await service.write_complete(
            artifact_id=artifact.artifact_id,
            principal=principal,
            payload=payload,
            content_type="application/x-yaml",
        )
        _read_artifact, read_bytes = await service.read(
            artifact_id=artifact.artifact_id, access=access_for_test(principal)
        )
        assert read_bytes == payload
