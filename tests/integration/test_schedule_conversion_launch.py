"""Convert action -> admitted plan -> planned Step -> restricted launch -> answer.

Admission, the saved Provider Profile, the execution plan, the run planner, the
parent Step dispatch, the Omnigent session-create payload, report publication
and the result read use their production owners. Temporal scheduling and the
provider turn are controlled; no paid provider is called.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from api_service.api.routers import executions
from api_service.auth_providers import get_artifact_access, get_instance_access
from api_service.db.base import get_async_session
from api_service.db.models import (
    ManagedAgentProviderProfile,
    MoonMindWorkflowState,
    TemporalExecutionCanonicalRecord,
    TemporalExecutionCloseStatus,
)
from api_service.services.omnigent_agent_bootstrap_service import (
    reconcile_bootstrap_agent_profile,
)
from api_service.services.omnigent_agent_profile_service import (
    synchronize_omnigent_harness_catalog,
)
from moonmind.config.settings import settings
from moonmind.omnigent.bridge_store import WORKFLOW_LAUNCH_DEFAULTS
from moonmind.omnigent.harness_platform.stores import DbExecutionPlanStore
from moonmind.omnigent.settings import resolved_server_url
from moonmind.provider_profiles.model_families import first_party_family_tier_template
from moonmind.schemas.agent_runtime_models import AgentRunResult
from moonmind.security.operator_admission import OperatorAdmission
from moonmind.workflows.adapters.omnigent_agent_adapter import (
    CLAUDE_NO_TOOL_ACCESS_DENIES,
    OmnigentResolvedTarget,
    build_omnigent_selection,
    build_omnigent_session_create_payload,
)
from moonmind.workflows.adapters.omnigent_client import OmnigentHttpClient
from moonmind.workflows.recurring.schedule_conversion import (
    CONVERSION_TIMEOUT_SECONDS,
    conversion_prompt,
)
from moonmind.workflows.report_output import build_agent_report_bundle
from moonmind.workflows.temporal.artifacts import (
    ArtifactAccessContext,
    TemporalArtifactRepository,
    TemporalArtifactService,
)
from moonmind.workflows.temporal.service import TemporalExecutionService
from moonmind.workflows.temporal.worker_runtime import _build_runtime_planner
from moonmind.workflows.temporal.workflows import run as run_module
from tests.integration.omnigent import (
    test_generic_native_durable_journey as native_fixture,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]
native_journey = native_fixture.native_journey
session_factory = native_fixture.session_factory

HAIKU = "claude-haiku-5-5"
LA = "America/Los_Angeles"
TEXT = "Every weekday at 9am"


@pytest.mark.parametrize(
    "native_journey", [{"harness": "claude-native", "model": HAIKU}], indirect=True
)
async def test_convert_launches_one_restricted_small_model_step(
    native_journey, monkeypatch, tmp_path
):
    journey = native_journey
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path / "runtime-store"))
    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    inventory = await OmnigentHttpClient(base_url=resolved_server_url()).list_agents()
    operator = OperatorAdmission(via="loopback")
    access = ArtifactAccessContext.for_operator(operator)
    request_body = {
        "requestId": "convert-0001",
        "text": TEXT,
        "timezone": LA,
        "profileId": native_fixture.PROFILE,
    }
    async with journey.session_factory() as session:
        profile = await session.get(ManagedAgentProviderProfile, native_fixture.PROFILE)
        # The stock Claude family tiers: the helper finds Haiku by family.
        profile.model_tiers, _ = first_party_family_tier_template(
            "claude_code", "anthropic"
        )
        profile.default_model_tier = 2
        await session.commit()
        await reconcile_bootstrap_agent_profile(session, inventory=inventory)
        await synchronize_omnigent_harness_catalog(session)
        service = TemporalExecutionService(session)
        service._client_adapter.start_workflow = AsyncMock(
            return_value=SimpleNamespace(run_id="conversion-run")
        )
        service._client_adapter.describe_workflow = AsyncMock(return_value=None)
        service._client_adapter.namespace_retention_seconds = AsyncMock(
            return_value=86400
        )
        service._enforce_worker_code_freshness = AsyncMock()
        app = FastAPI()
        app.include_router(executions.router)
        app.dependency_overrides[executions._get_service] = lambda: service
        app.dependency_overrides[get_async_session] = lambda: session
        app.dependency_overrides[get_instance_access] = lambda: operator
        app.dependency_overrides[get_artifact_access] = lambda: access
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Valid cron text is accepted without any inference.
            raw = await client.post(
                "/api/executions/schedule-conversions",
                json={
                    **request_body,
                    "requestId": "convert-raw",
                    "text": "0 9 * * 1-5",
                },
            )
            assert raw.status_code == 200, raw.text
            assert raw.json()["status"] == "ok"
            assert raw.json()["execution"] is None
            assert service._client_adapter.start_workflow.await_count == 0

            response = await client.post(
                "/api/executions/schedule-conversions", json=request_body
            )
            assert response.status_code == 200, response.text
            started = response.json()
            assert started["status"] == "pending", started
            workflow_id = started["execution"]["workflowId"]
            assert started["execution"]["detailHref"].endswith(workflow_id)

            # A retried Convert reattaches instead of starting another run.
            again = await client.post(
                "/api/executions/schedule-conversions", json=request_body
            )
            assert again.json()["execution"]["workflowId"] == workflow_id
            assert service._client_adapter.start_workflow.await_count == 1

            pending = await client.get(
                f"/api/executions/{workflow_id}/schedule-conversion"
            )
            assert pending.status_code == 200, pending.text
            assert pending.json()["status"] == "pending"

        record = await session.get(TemporalExecutionCanonicalRecord, workflow_id)
        parameters = record.parameters
        workflow_payload = parameters["workflow"]
        # The fixed prompt only: no report-writing contract, Skills or repo.
        assert workflow_payload["instructions"] == conversion_prompt(TEXT, LA)
        assert parameters["publishMode"] == "none"
        assert not parameters.get("repository")
        assert not workflow_payload.get("skills")
        plan = await DbExecutionPlanStore(journey.session_factory).load(
            parameters["omnigentExecutionPlan"]["planRef"]
        )
        assert plan.payload.harnessId == "claude-native"
        assert plan.payload.modelConfig.qualifiedId == HAIKU
        assert plan.payload.modelConfig.effort == "low"
        assert not (plan.payload.resolvedSkills or {}).get("skills")

    info = SimpleNamespace(
        namespace=record.namespace,
        workflow_id=record.workflow_id,
        run_id=record.run_id,
        task_queue="mm.workflow.user.v2",
        parent=None,
    )
    monkeypatch.setattr(run_module.workflow, "info", lambda: info)
    monkeypatch.setattr(run_module.workflow, "now", lambda: datetime.now(UTC))
    monkeypatch.setattr(run_module.workflow, "patched", lambda _: True)
    async with journey.session_factory() as session:
        artifacts = TemporalArtifactService(TemporalArtifactRepository(session))
        registry, _ = await artifacts.create(
            principal=access.principal, content_type="application/json"
        )
        await artifacts.write_complete(
            artifact_id=registry.artifact_id,
            principal=access.principal,
            payload=b'{"skills": []}',
            content_type="application/json",
        )
    planned = _build_runtime_planner()(
        inputs={"workflow": workflow_payload},
        parameters=parameters,
        snapshot=run_module.ToolRegistrySnapshot(
            digest=run_module.compute_registry_digest(skills=()),
            artifact_ref=registry.artifact_id,
            skills=(),
        ),
    )
    assert len(planned["nodes"]) == 1
    node = planned["nodes"][0]
    assert node["inputs"]["annotations"]["singleAgentAttempt"] is True
    assert (
        node["inputs"]["timeoutPolicy"]["timeout_seconds"] == CONVERSION_TIMEOUT_SECONDS
    )

    answer = json.dumps({"status": "ok", "cron": "0 9 * * 1-5", "timezone": LA})
    child_requests = []

    async def execute_conversion_child(workflow_name, request, **kwargs):
        assert workflow_name == "MoonMind.AgentRun"
        child_requests.append(request)
        assert request.timeout_policy["timeout_seconds"] == CONVERSION_TIMEOUT_SECONDS
        assert not request.skill or not request.skill.get("name")
        # The production host binding and session-create payload for this
        # Step's actual request: the launch the Omnigent server would receive.
        bound = journey.realizer._bind_exact_host(
            request,
            plan,
            {"omnigentHostId": "host-1", "workspacePath": "/workspaces/run"},
            SimpleNamespace(
                bindingId="binding-1",
                providerLeases={},
                hostBindingRef="host-binding-1",
                hostLeaseRef="host-lease-1",
            ),
        )
        created = build_omnigent_session_create_payload(
            request=bound,
            selection=build_omnigent_selection(bound),
            target=OmnigentResolvedTarget(agent_id="agent-1", source="agent_id"),
            launch_defaults=WORKFLOW_LAUNCH_DEFAULTS,
        )
        launch_args = created["terminal_launch_args"]
        assert launch_args[:2] == ["--permission-mode", "dontAsk"]
        assert "bypassPermissions" not in launch_args
        denied = set(launch_args[launch_args.index("--disallowedTools") + 1].split(","))
        assert set(CLAUDE_NO_TOOL_ACCESS_DENIES) | {"ScheduleWakeup"} <= denied
        assert created["model_override"] == HAIKU
        assert created["reasoning_effort"] == "low"
        # An explicit title: Omnigent never spends a model call naming it.
        assert created["title"]
        return AgentRunResult(
            summary="Converted.",
            metadata={
                "lastAssistantText": answer,
                "moonmind": {"reportOutput": request.parameters["reportOutput"]},
            },
        )

    enabled = {
        run_module.RUN_CONDITIONAL_REGISTRY_READ_PATCH,
        run_module.RUN_AGENT_RUNTIME_RETRY_CLASSIFICATION_PATCH,
        run_module.RUN_EXPLICIT_STEP_RETRY_RECOMMENDATION_PATCH,
        run_module.RUN_SINGLE_AGENT_ATTEMPT_PATCH,
        run_module.RUN_JSON_ARTIFACT_WRITE_COMPLETE_PATCH,
        run_module.RUN_EXECUTION_SCOPED_PRINCIPAL_PATCH,
        run_module.RUN_STEP_PROFILE_SELECTION_INHERITANCE_PATCH,
        run_module.RUN_ACCOUNT_INTENT_NORMALIZATION_PATCH,
        run_module.RUN_WORKFLOW_PREPARED_INPUTS_PATCH,
        run_module.RUN_DEFER_WORKFLOW_SCOPED_SESSION_UNTIL_SLOT_PATCH,
        run_module.RUN_LOGICAL_STEP_EXECUTION_BUDGET_PATCH,
        "run-typed-agent-outcomes-v1",
    }
    monkeypatch.setattr(run_module.workflow, "logger", logging.getLogger(__name__))
    monkeypatch.setattr(run_module.workflow, "patched", lambda name: name in enabled)
    monkeypatch.setattr(run_module.workflow, "upsert_memo", lambda _memo: None)
    monkeypatch.setattr(
        run_module.workflow, "upsert_search_attributes", lambda _attrs: None
    )
    monkeypatch.setattr(
        run_module.workflow, "execute_child_workflow", execute_conversion_child
    )

    async def wait_condition(predicate, **_kwargs):
        assert predicate(), "Unexpected parent wait in the controlled scheduler"

    monkeypatch.setattr(run_module.workflow, "wait_condition", wait_condition)
    parent = run_module.MoonMindRunWorkflow()
    async with journey.session_factory() as session:
        artifacts = TemporalArtifactService(TemporalArtifactRepository(session))
        plan_artifact, _ = await artifacts.create(
            principal=access.principal, content_type="application/json"
        )
        await artifacts.write_complete(
            artifact_id=plan_artifact.artifact_id,
            principal=access.principal,
            payload=json.dumps(planned).encode(),
            content_type="application/json",
        )

        async def artifact_activity(name, payload, **_kwargs):
            if name == "artifact.read":
                return (
                    await artifacts.read(
                        artifact_id=payload.artifact_ref, access=access
                    )
                )[1]
            if name == "artifact.create":
                created, _ = await artifacts.create(
                    principal=payload["principal"],
                    content_type=payload["content_type"],
                    metadata_json={
                        **payload.get("metadata_json", {}),
                        "name": payload["name"],
                    },
                )
                return {"artifact_id": created.artifact_id}
            if name == "artifact.write_complete":
                return await artifacts.write_complete(
                    artifact_id=payload.artifact_id,
                    principal=payload.principal,
                    payload=payload.payload,
                    content_type=payload.content_type,
                )
            raise AssertionError(f"Unexpected parent side effect: {name}")

        monkeypatch.setattr(run_module, "execute_typed_activity", artifact_activity)
        monkeypatch.setattr(run_module.workflow, "execute_activity", artifact_activity)
        await parent._run_execution_stage(
            parameters=parameters, plan_ref=plan_artifact.artifact_id
        )
        assert parent._step_ledger_row_for(node["id"])["status"] == "completed"
    # One agent Step and no review, planner or follow-up work.
    assert len(child_requests) == 1

    # The ordinary report owner saves the final answer for the parent run.
    [request] = child_requests
    async with journey.session_factory() as session:
        artifacts = TemporalArtifactService(TemporalArtifactRepository(session))
        await artifacts.publish_report_bundle(
            **build_agent_report_bundle(
                {
                    "summary": "Converted.",
                    "metadata": {
                        "lastAssistantText": answer,
                        "moonmind": {
                            "reportOutput": request.parameters["reportOutput"]
                        },
                    },
                },
                fallback_execution={"namespace": "", "workflow_id": "", "run_id": ""},
            )
        )
        record = await session.get(TemporalExecutionCanonicalRecord, workflow_id)
        record.state = MoonMindWorkflowState.COMPLETED
        record.close_status = TemporalExecutionCloseStatus.COMPLETED
        record.closed_at = datetime.now(UTC)
        await session.commit()
    async with journey.session_factory() as session:
        service = TemporalExecutionService(session)
        service._client_adapter.describe_workflow = AsyncMock(return_value=None)
        app.dependency_overrides[executions._get_service] = lambda: service
        app.dependency_overrides[get_async_session] = lambda: session
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            result = await client.get(
                f"/api/executions/{workflow_id}/schedule-conversion"
            )
    assert result.status_code == 200, result.text
    converted = result.json()
    assert (converted["status"], converted["cron"], converted["timezone"]) == (
        "ok",
        "0 9 * * 1-5",
        LA,
    ), converted
    assert converted["diagnostics"]["model"] == HAIKU
    assert converted["diagnostics"]["providerProfileRef"] == native_fixture.PROFILE
    assert converted["diagnostics"]["maxAgentAttempts"] == 1
