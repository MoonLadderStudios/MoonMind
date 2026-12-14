import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from temporalio.testing import ActivityEnvironment

from moonmind.omnigent import execute as omnigent_execute_module
from moonmind.omnigent.bridge_artifacts import TemporalOmnigentArtifactGateway
from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore
from moonmind.schemas.agent_runtime_models import (
    AgentExecutionRequest,
    AgentRunResult,
    OmnigentExecutionPlanBinding,
)
from moonmind.workflows.temporal.activities import (
    omnigent_activities as omnigent_activities_module,
)
from moonmind.workflows.temporal.activities.omnigent_activities import (
    _checkpoint_branch_from_request,
    _checkpoint_recovery_decision,
    _checkpoint_recovery_from_request,
    _resolve_live_recovery_authority,
    _try_generic_realizer_dispatch,
    omnigent_execute_activity,
    omnigent_prepare_child_execution_plan_activity,
    omnigent_profile_bound_execute_activity,
)
from tests.artifact_access import access_for_test


@pytest.mark.asyncio
@pytest.mark.parametrize("assessment_case", ["inherit", "remove", "replace", "corrupt"], ids=["inherit", "remove", "replace", "corrupt"])
async def test_prepare_child_execution_plan_recompiles_child_skill_authority(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    assessment_case,
) -> None:
    from api_service.services import omnigent_execution_plan_service
    from moonmind.workflows.temporal.activities import omnigent_session_activities
    from moonmind.workflows.temporal.artifacts import (
        ArtifactTransactionOwnership,
        LocalTemporalArtifactStore,
        TemporalArtifactService,
    )

    store = LocalTemporalArtifactStore(tmp_path / "artifacts")
    monkeypatch.setattr(
        TemporalArtifactService,
        "_build_store_from_settings",
        staticmethod(lambda: store),
    )

    from api_service.services.omnigent_execution_plan_service import (
        json_artifact_digest,
    )
    from tests.unit.services.test_assessment_model_delivery import source
    assessment = source({"allowedProfileRefs": ["opencode-zen-free"]}).parameters["assessmentProject"]
    parent_task = {"target": {"initialParameters": {"assessmentProject": assessment}}}
    parent_binding = {
        "planRef": "omnigent-execution-plan:sha256:" + "a" * 64,
        "planDigest": "sha256:" + "a" * 64,
        "planArtifactRef": "art-parent-plan",
        "taskInputSnapshotRef": "art-parent-task",
        "taskInputSnapshotDigest": json_artifact_digest(parent_task),
    }
    child_binding = OmnigentExecutionPlanBinding(
        planRef="omnigent-execution-plan:sha256:" + "c" * 64,
        planDigest="sha256:" + "c" * 64,
        planArtifactRef="art-child-plan",
        taskInputSnapshotRef="art-child-task",
        taskInputSnapshotDigest="sha256:" + "d" * 64,
    )
    parent_plan = SimpleNamespace(
        payload=SimpleNamespace(
            agentProfileSnapshotRef="artifact:art-agent-profile",
            modelConfig=SimpleNamespace(
                qualifiedId="opencode/muse-spark-1.3-contributor-free",
                effort="xhigh",
            ),
            credentialBindings={
                "primary-model": SimpleNamespace(
                    providerProfileRef="opencode-zen-free"
                )
            },
        )
    )
    provider_profile = SimpleNamespace(profile_id="opencode-zen-free")
    observed: dict[str, Any] = {}

    async def fake_load_verified(binding, *, access):
        assert binding == OmnigentExecutionPlanBinding.model_validate(parent_binding)
        assert access == access_for_test("user-1")
        return parent_plan

    async def fake_read_json(ref, *, access):
        if ref == "art-parent-task":
            return {} if assessment_case == "corrupt" else parent_task
        assert ref == "art-agent-profile"
        assert access == access_for_test("user-1")
        return {"document": {"harness": {"id": "opencode-native"}}}

    async def fake_persist_json_artifact(**kwargs):
        observed["taskSnapshot"] = kwargs["payload"]
        observed["artifactService"] = kwargs["artifact_service"]
        return "art-child-task", "sha256:" + "d" * 64

    async def fake_compile_and_persist_execution_plan(**kwargs):
        kwargs["db_session"].commit.assert_not_awaited()
        observed["compile"] = kwargs
        return omnigent_execution_plan_service.PersistedOmnigentExecutionPlan(
            artifact_access=access_for_test("user-1"),
            envelope=SimpleNamespace(),
            binding=child_binding,
            artifact_refs=("art-child-plan", "art-child-skills"),
            resolved_skillset_ref="art-child-skills",
            resolved_skillset_digest="sha256:" + "e" * 64,
        )

    class FakeDbSession:
        commit = AsyncMock()

        async def get(self, model, record_id):
            if model.__name__ == "TemporalExecutionCanonicalRecord":
                assert record_id == "mm:parent"
                return SimpleNamespace(
                    parameters={"omnigentExecutionPlan": parent_binding}
                )
            assert model.__name__ == "ManagedAgentProviderProfile"
            assert record_id == "opencode-zen-free"
            return provider_profile

    class FakeSessionContext:
        async def __aenter__(self):
            return FakeDbSession()

        async def __aexit__(self, _exc_type, _exc, _tb):
            return False

    def fake_session_factory():
        return FakeSessionContext()

    monkeypatch.setattr(
        omnigent_session_activities,
        "_load_verified_execution_plan",
        fake_load_verified,
    )
    monkeypatch.setattr(
        omnigent_session_activities,
        "_read_json_artifact",
        fake_read_json,
    )
    monkeypatch.setattr(
        omnigent_execution_plan_service,
        "persist_json_artifact",
        fake_persist_json_artifact,
    )
    monkeypatch.setattr(
        omnigent_execution_plan_service,
        "compile_and_persist_execution_plan",
        fake_compile_and_persist_execution_plan,
    )
    import api_service.db.base as db_base

    monkeypatch.setattr(db_base, "async_session_maker", fake_session_factory)

    activity_payload = {
            "principal": "user-1",
            "parentWorkflowId": "mm:parent",
            "childWorkflowId": "resolver:child:1",
            "childWorkflowRequest": {
                "workflow_type": "MoonMind.UserWorkflow",
                "title": "Resolve PR #350",
                "initial_parameters": {
                    "repository": "MoonLadderStudios/MoonMind",
                    "targetRuntime": "omnigent",
                    "requiredCapabilities": ["git", "gh"],
                    "workspaceSpec": {
                        "repository": "MoonLadderStudios/MoonMind",
                        "startingBranch": "main",
                        "targetBranch": "feature",
                    },
                    "task": {
                        "instructions": "Resolve PR #350.",
                        "tool": {"type": "skill", "name": "pr-resolver"},
                        "skill": {"id": "pr-resolver", "args": {"pr": "350"}},
                        "runtime": {
                            "mode": "omnigent",
                            "model": "opencode/muse-spark-1.3-contributor-free",
                            "effort": "xhigh",
                        },
                        "publish": {"mode": "auto"},
                    },
                },
            },
        }
    if assessment_case in {"remove", "replace"}:
        activity_payload["childWorkflowRequest"]["initial_parameters"]["assessmentProject"] = (
            None if assessment_case == "remove" else source({"modelDelivery": "allowed"}).parameters["assessmentProject"]
        )
    if assessment_case != "inherit":
        with pytest.raises(ValueError, match="assessment|snapshot"):
            await omnigent_prepare_child_execution_plan_activity(activity_payload, access=access_for_test("user-1"))
        assert "taskSnapshot" not in observed
        return
    result = await omnigent_prepare_child_execution_plan_activity(activity_payload, access=access_for_test("user-1"))
    assert observed["compile"]["initial_parameters"]["assessmentProject"] == assessment

    assert result["initial_parameters"]["omnigentExecutionPlan"] == (
        child_binding.model_dump(mode="json", by_alias=True)
    )
    assert result["initial_parameters"]["resolvedSkillsetRef"] == (
        "art-child-skills"
    )
    snapshot_parameters = observed["taskSnapshot"]["target"]["initialParameters"]
    assert "task" not in snapshot_parameters
    assert snapshot_parameters["workflow"]["tool"]["name"] == "pr-resolver"
    assert snapshot_parameters["workflow"]["workspace"] == {
        "repository": "MoonLadderStudios/MoonMind",
        "startingBranch": "main",
        "targetBranch": "feature",
    }
    compiled_artifacts = observed["compile"]["artifact_service"]
    assert compiled_artifacts is observed["artifactService"]
    assert compiled_artifacts._store is store
    assert (
        compiled_artifacts._transaction_ownership is ArtifactTransactionOwnership.CALLER
    )
    assert compiled_artifacts._repository._session is observed["compile"]["db_session"]
    FakeDbSession.commit.assert_awaited_once()
    assert observed["compile"]["workflow_id"] == "resolver:child:1"
    assert observed["compile"]["provider_profile"] is provider_profile
    compiled_parameters = observed["compile"]["initial_parameters"]
    assert "task" not in compiled_parameters
    assert compiled_parameters["workflow"]["skill"]["id"] == "pr-resolver"
    assert compiled_parameters["workflow"]["workspace"]["targetBranch"] == (
        "feature"
    )
    assert compiled_parameters["workspace"]["targetBranch"] == "feature"
    assert compiled_parameters["model"] == (
        "opencode/muse-spark-1.3-contributor-free"
    )
    assert compiled_parameters["effort"] == "xhigh"
    assert omnigent_execution_plan_service.selected_skill_names(
        compiled_parameters
    ) == ["pr-resolver"]


@pytest_asyncio.fixture()
async def isolated_control_plane(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """Bind the canonical control plane to a per-test SQLite database.

    ``integration.omnigent.execute`` now claims a canonical turn command on every
    execution path, so a test that drives the activity must not write to (or read
    stale commands from) the ambient application database.
    """

    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    import api_service.db.base as db_base
    from api_service.db.models import Base

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/control_plane.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(db_base, "async_session_maker", session_factory)
    yield session_factory
    await engine.dispose()


@pytest.mark.asyncio
async def test_generic_dispatch_loads_persisted_plan_and_invokes_selected_realizer() -> None:
    from tests.unit.omnigent.test_generic_platform_production_services import _plan

    plan = _plan("opencode-go/model")

    class PlanStore:
        async def load(self, plan_ref):
            assert plan_ref == plan.planRef
            return plan

        async def persist(self, _plan):
            raise AssertionError("unchanged admitted authority must not be re-persisted")

    class Realizer:
        async def execute(self, request, admitted):
            assert admitted == plan
            assert request.parameters["executionPlanRef"] == plan.planRef
            return AgentRunResult(summary="generic done")

    class Registry:
        def require(self, ref):
            assert ref == "generic-omnigent-host@1"
            return Realizer()

    result = await _try_generic_realizer_dispatch(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="workflow-generic",
            idempotencyKey="step-generic",
            resolvedSkillsetRef="artifact:skills",
            parameters={"executionPlanRef": plan.planRef},
        ),
        plan_store=PlanStore(),
        realizer_registry=Registry(),
    )

    assert result == AgentRunResult(summary="generic done")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        None,
        "missing_plan",
        "missing_request_ref",
        "other_request_ref",
        "typed_other_plan",
        "typed_wrong_digest",
        "typed_flat_conflict",
        "missing_binding",
        "other_binding",
        "host_binding",
        "host_lease",
        "host_id",
    ],
)
async def test_retained_parameter_plan_dispatch_requires_persisted_bridge_authority(
    isolated_control_plane, fault
):
    """Retained parameter-only dispatch keeps real persisted routing, never chat grants."""
    from sqlalchemy import delete, select

    from api_service.db import models
    from moonmind.omnigent.harness_platform.stores import DbExecutionPlanStore
    from moonmind.omnigent.realizers.generic_host import GenericOmnigentHostRealizer
    from moonmind.omnigent.runtime_bindings import DbRuntimeBindingStore
    from tests.unit.omnigent.test_generic_platform_production_services import _plan
    from tests.unit.workflows.temporal.workflows.test_agent_run_omnigent_capacity_admission import (
        _plan_binding,
    )

    sessions = isolated_control_plane
    plans = DbExecutionPlanStore(sessions)
    plan = await plans.persist(_plan("opencode-go/model"))
    assert plan.payload.effectiveLaunchSnapshotRef is None
    bridge = OmnigentBridgeSessionStore(sessions)
    delivered = []
    conflicts = []

    class Realizer:
        ref = GenericOmnigentHostRealizer.ref

        async def execute(self, request, admitted):
            assert admitted == plan
            assert request.omnigent_execution_plan is None
            runtimes = DbRuntimeBindingStore(sessions)
            binding = await runtimes.create_initial(
                execution_plan_ref=admitted.planRef,
                idempotency_key=request.idempotency_key,
                admission_epoch=0,
                provider_leases={
                    "primary-model": {
                        "providerProfileRef": "retained-profile",
                        "providerLeaseRef": "retained-lease",
                        "credentialGeneration": 7,
                    }
                },
            )
            binding = await runtimes.update(
                binding.bindingId,
                expected_revision=binding.revision,
                expected_fencing_generation=binding.fencingGeneration,
                updates={
                    "hostBindingRef": "retained-host-binding",
                    "hostLeaseRef": "retained-host-lease",
                    "omnigentHostId": "retained-host",
                },
            )
            bound = GenericOmnigentHostRealizer._bind_exact_host(
                self, request, admitted, {"omnigentHostId": "retained-host"}, binding
            )
            assert bound.omnigent_execution_plan is None
            parameters = dict(bound.parameters)
            if fault == "missing_request_ref":
                parameters.pop("executionPlanRef")
            elif fault in {"other_request_ref", "typed_flat_conflict"}:
                parameters["executionPlanRef"] = (
                    "omnigent-execution-plan:sha256:" + "f" * 64
                )
            bound = bound.model_copy(update={"parameters": parameters})
            if fault in {
                "typed_other_plan",
                "typed_wrong_digest",
                "typed_flat_conflict",
            }:
                typed = OmnigentExecutionPlanBinding.model_validate(
                    _plan_binding(plan.planRef)
                )
                if fault == "typed_other_plan":
                    typed = OmnigentExecutionPlanBinding.model_validate(_plan_binding())
                elif fault == "typed_wrong_digest":
                    typed = typed.model_copy(
                        update={"plan_digest": "sha256:" + "f" * 64}
                    )
                bound = bound.model_copy(update={"omnigent_execution_plan": typed})
            authorization = dict(
                parameters["omnigent"]["_moonmindProfileAuthorization"]
            )
            if fault == "other_binding":
                authorization["runtimeBindingRef"] = (
                    "omnigent-runtime-binding:sha256:" + "f" * 64
                )
            for name, key in (
                ("host_binding", "hostBindingRef"),
                ("host_lease", "hostLeaseRef"),
                ("host_id", "omnigentHostId"),
            ):
                if fault == name:
                    authorization[key] = "foreign-host-authority"
            if fault in {"missing_plan", "missing_binding"}:
                model = (
                    models.OmnigentExecutionPlanRecord
                    if fault == "missing_plan"
                    else models.OmnigentRuntimeBindingRecord
                )
                async with sessions() as session:
                    await session.execute(delete(model))
                    await session.commit()
            from moonmind.omnigent.bridge_store import OmnigentIdempotencyError

            try:
                await bridge.bind_profile_authorization(
                    request=bound,
                    endpoint_ref="retained-endpoint",
                    provider_profile_id=authorization["providerProfileId"],
                    provider_lease_id=authorization["providerLeaseRef"],
                    credential_generation=authorization["credentialGeneration"],
                    host_binding_ref=authorization["hostBindingRef"],
                    host_lease_ref=authorization["hostLeaseRef"],
                    omnigent_host_id=authorization["omnigentHostId"],
                    effective_launch_snapshot=authorization,
                )
            except OmnigentIdempotencyError as exc:
                conflicts.append(str(exc))
                raise
            await bridge.attach_session(bound.idempotency_key, "retained-session")
            await bridge.record_session_created(
                bound.idempotency_key,
                session_id="retained-session",
                session_status="running",
                capabilities={"sendMessage": True},
            )
            delivered.append(bound.idempotency_key)
            return AgentRunResult(summary="retained dispatch completed")

    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="retained-run",
        idempotencyKey="retained-step",
        resolvedSkillsetRef="artifact:skills",
        parameters={"executionPlanRef": plan.planRef},
    )
    result = await _try_generic_realizer_dispatch(
        request,
        plan_store=plans,
        realizer_registry=SimpleNamespace(require=lambda _ref: Realizer()),
    )
    async with sessions() as session:
        rows = (
            (await session.execute(select(models.OmnigentBridgeSession)))
            .scalars()
            .all()
        )
    if fault is not None:
        assert result.failure_class == "integration_error"
        assert len(conflicts) == 1 and "authority conflicts" in conflicts[0]
        assert delivered == [] and rows == []
    else:
        assert result == AgentRunResult(
            summary="retained dispatch completed"
        ), conflicts
        assert delivered == [request.idempotency_key] and len(rows) == 1
        assert rows[0].metadata_["executionPlanRef"] == plan.planRef
        assert (
            rows[0].metadata_["executionPlanDigest"]
            == "sha256:" + plan.planRef.rsplit(":", 1)[-1]
        )
        assert "runtimeAuthority" not in rows[0].metadata_
        resolution = await bridge.resolve_chat_binding(
            workflow_id=request.correlation_id
        )
        assert rows[0].omnigent_session_id == "retained-session"
        assert resolution.state == "available"
        assert resolution.read_only is True
        assert resolution.capabilities.get("sendMessage") is not True


@pytest.mark.asyncio
async def test_generic_dispatch_projects_typed_turn_not_started_code() -> None:
    """A typed realizer cause must reach the operator, not a generic code."""

    from moonmind.omnigent.execute import OmnigentTurnNotStartedError
    from tests.unit.omnigent.test_generic_platform_production_services import _plan

    plan = _plan("opencode-go/model")

    class PlanStore:
        async def load(self, plan_ref):
            assert plan_ref == plan.planRef
            return plan

    class Realizer:
        async def execute(self, request, admitted):
            raise OmnigentTurnNotStartedError(
                "Omnigent accepted the marked turn but the provider never started it"
            )

    class Registry:
        def require(self, ref):
            return Realizer()

    result = await _try_generic_realizer_dispatch(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="workflow-not-started",
            idempotencyKey="step-not-started",
            resolvedSkillsetRef="artifact:skills",
            parameters={"executionPlanRef": plan.planRef},
        ),
        plan_store=PlanStore(),
        realizer_registry=Registry(),
    )

    assert result is not None
    assert result.failure_class == "integration_error"
    assert result.provider_error_code == "OMNIGENT_CURRENT_TURN_NOT_STARTED"
    assert result.retry_recommendation == "retry_step_execution"
    # Provider-boundary exception text stays out of workflow history; the
    # typed code is the operator-facing cause.
    assert "OMNIGENT_CURRENT_TURN_NOT_STARTED" in result.summary
    assert "never started" not in result.summary


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_binding", [False, True])
async def test_generic_auth_failure_stops_step_retries_and_names_reauthentication(
    explicit_binding: bool,
) -> None:
    from moonmind.omnigent.harness_platform.failures import (
        HarnessPlatformError,
        HarnessPlatformFailure,
    )
    from moonmind.workflows.temporal.workflows.run import MoonMindRunWorkflow
    from tests.unit.omnigent.test_generic_platform_production_services import _plan

    plan = _plan("gpt-6.1-sol")
    failure = HarnessPlatformError(
        "The ChatGPT login stored for Provider Profile codex_openai_oauth has ended.",
        code=HarnessPlatformFailure.OMNIGENT_HOST_HARNESS_NEEDS_AUTH,
    )
    execute = AsyncMock(side_effect=failure)
    result = await _try_generic_realizer_dispatch(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="workflow-ended-login",
            idempotencyKey="step-ended-login",
            resolvedSkillsetRef="artifact:skills",
            parameters={"executionPlanRef": plan.planRef},
            omnigentExecutionPlan=(
                OmnigentExecutionPlanBinding(
                    planRef=plan.planRef,
                    planDigest="sha256:" + plan.planRef.rsplit(":", 1)[-1],
                    planArtifactRef="artifact:plan",
                    taskInputSnapshotRef="artifact:input",
                    taskInputSnapshotDigest="sha256:" + "a" * 64,
                )
                if explicit_binding
                else None
            ),
        ),
        plan_store=SimpleNamespace(load=AsyncMock(return_value=plan)),
        realizer_registry=SimpleNamespace(
            require=lambda _ref: SimpleNamespace(execute=execute)
        ),
    )

    assert result is not None
    assert result.provider_error_code == "OMNIGENT_HOST_HARNESS_NEEDS_AUTH"
    assert result.retry_recommendation == "reauthenticate"
    parent = MoonMindRunWorkflow()
    parent_result = {"status": "FAILED", "outputs": result.model_dump(by_alias=True)}
    assert (
        parent._activity_result_retryable(
            parent_result, failure_message="execution_error", tool_type="agent_runtime"
        )
        is False
    )
    assert (
        "Provider authentication failed"
        in parent._activity_result_provider_failure_summary(parent_result)
    )
    execute.assert_awaited_once()


def _explicit_plan_request(plan, *, explicit_binding: bool, key: str):
    return AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId=f"workflow-{key}",
        idempotencyKey=f"step-{key}",
        resolvedSkillsetRef="artifact:skills",
        parameters={"executionPlanRef": plan.planRef},
        omnigentExecutionPlan=(
            OmnigentExecutionPlanBinding(
                planRef=plan.planRef,
                planDigest="sha256:" + plan.planRef.rsplit(":", 1)[-1],
                planArtifactRef="artifact:plan",
                taskInputSnapshotRef="artifact:input",
                taskInputSnapshotDigest="sha256:" + "a" * 64,
            )
            if explicit_binding
            else None
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_binding", [False, True])
async def test_full_artifact_store_is_a_diagnosed_retryable_step_failure(
    explicit_binding: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Disk full is named as such and restarts only the interrupted step.

    Production reported ``OMNIGENT_GENERIC_DISPATCH_FAILED`` with
    ``contact_administrator``, so the parent failed the whole workflow.
    """

    from moonmind.workflows.temporal.artifacts import TemporalArtifactStorageFullError
    from moonmind.workflows.temporal.workflows import run as run_module
    from moonmind.workflows.temporal.workflows.run import MoonMindRunWorkflow
    from tests.unit.omnigent.test_generic_platform_production_services import _plan

    plan = _plan("gpt-6.1-sol")
    execute = AsyncMock(
        side_effect=TemporalArtifactStorageFullError(
            "art_journal", operation="write_complete"
        )
    )
    result = await _try_generic_realizer_dispatch(
        _explicit_plan_request(plan, explicit_binding=explicit_binding, key="full"),
        plan_store=SimpleNamespace(load=AsyncMock(return_value=plan)),
        realizer_registry=SimpleNamespace(
            require=lambda _ref: SimpleNamespace(execute=execute)
        ),
    )

    assert result is not None
    assert result.provider_error_code == "OMNIGENT_ARTIFACT_STORAGE_UNAVAILABLE"
    assert result.retry_recommendation == "retry_step_execution"
    assert result.retry_disposition == "retry"
    assert "disk full" in result.summary
    assert result.metadata["artifactStorageFailureCode"] == "artifact_storage_full"
    # The parent decides from the canonical envelope it maps the child into.
    monkeypatch.setattr(run_module.workflow, "patched", lambda _patch: True)
    mapped = MoonMindRunWorkflow()._map_agent_run_result(
        AgentRunResult.model_validate(result.model_dump(by_alias=True, mode="json"))
    )
    assert mapped["outputs"]["agentResult"]["retryDisposition"] == "retry"
    assert MoonMindRunWorkflow()._activity_result_retryable(
        mapped, failure_message="execution_error", tool_type="agent_runtime"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_binding", [False, True])
async def test_retry_materialization_gets_a_bounded_step_dispatch_retry(
    explicit_binding: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A timed-out host image pull is re-dispatched, not a terminal failure."""

    from moonmind.omnigent.harness_platform.failures import (
        HarnessPlatformError,
        HarnessPlatformFailure,
    )
    from moonmind.workflows.temporal.workflows import run as run_module
    from moonmind.workflows.temporal.workflows.run import MoonMindRunWorkflow
    from tests.unit.omnigent.test_generic_platform_production_services import _plan

    plan = _plan("gpt-6.1-sol")
    execute = AsyncMock(
        side_effect=HarnessPlatformError(
            "digest-pinned writer image pull timed out: ghcr.io/example/host@sha256:"
            + "f" * 64,
            code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZATION_FAILED,
        )
    )
    result = await _try_generic_realizer_dispatch(
        _explicit_plan_request(plan, explicit_binding=explicit_binding, key="pull"),
        plan_store=SimpleNamespace(load=AsyncMock(return_value=plan)),
        realizer_registry=SimpleNamespace(
            require=lambda _ref: SimpleNamespace(execute=execute)
        ),
    )

    assert result is not None
    assert result.provider_error_code == "OMNIGENT_CREDENTIAL_MATERIALIZATION_FAILED"
    assert result.retry_recommendation == "retry_materialization"
    assert result.retry_disposition == "retry"
    # The parent decides from the canonical envelope it maps the child into.
    monkeypatch.setattr(run_module.workflow, "patched", lambda _patch: True)
    mapped = MoonMindRunWorkflow()._map_agent_run_result(
        AgentRunResult.model_validate(result.model_dump(by_alias=True, mode="json"))
    )
    assert mapped["outputs"]["agentResult"]["retryDisposition"] == "retry"
    assert MoonMindRunWorkflow()._activity_result_retryable(
        mapped, failure_message="execution_error", tool_type="agent_runtime"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "recommendation", "message"),
    [
        (
            "OMNIGENT_EXTERNAL_SERVICE_UNAVAILABLE",
            "retry_step_execution",
            "API rate limit exceeded",
        ),
        (
            "OMNIGENT_WORKSPACE_SAVE_FAILED",
            "do_not_retry",
            "non-repository submodule contents: module",
        ),
    ],
)
async def test_generic_dispatch_preserves_typed_boundary_failure(
    code, recommendation, message
) -> None:
    """Known boundary failures keep their cause and recovery recommendation."""

    from moonmind.omnigent.harness_platform.failures import HarnessPlatformError
    from tests.unit.omnigent.test_generic_platform_production_services import _plan

    plan = _plan("opencode-go/model")

    class PlanStore:
        async def load(self, plan_ref):
            return plan

    class Realizer:
        async def execute(self, request, admitted):
            raise HarnessPlatformError(
                message,
                code=code,
            )

    class Registry:
        def require(self, ref):
            return Realizer()

    result = await _try_generic_realizer_dispatch(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="workflow-rate-limited",
            idempotencyKey="step-rate-limited",
            resolvedSkillsetRef="artifact:skills",
            parameters={"executionPlanRef": plan.planRef},
        ),
        plan_store=PlanStore(),
        realizer_registry=Registry(),
    )

    assert result is not None
    assert result.failure_class == "integration_error"
    assert result.provider_error_code == code
    assert result.retry_recommendation == recommendation
    assert message in result.summary


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "recommendation"),
    [
        ("OMNIGENT_CURRENT_TURN_NOT_STARTED", "retry_step_execution"),
        ("codex_reauth_required", "reauthenticate"),
    ],
)
@patch("moonmind.omnigent.execute.run_omnigent_execution")
async def test_unprofiled_activity_passes_through_typed_turn_not_started_result(
    mock_run,
    monkeypatch: pytest.MonkeyPatch,
    isolated_control_plane,
    code,
    recommendation,
) -> None:
    """The direct (non-plan) path consumes the typed terminal result unchanged.

    ``run_omnigent_execution`` finalizes a never-started turn itself (evidence
    captured, bridge row terminal) and returns the typed failure; the canonical
    turn wrapper on this path must settle it and keep its classification.
    """

    typed = AgentRunResult(
        summary="Omnigent accepted the marked turn but the provider never started it",
        failureClass="integration_error",
        providerErrorCode=code,
        retryRecommendation=recommendation,
        diagnosticsRef="artifact://diagnostics-never-started",
        outputRefs=["artifact://output-never-started"],
        metadata={"normalizedStatus": "failed", "omnigentSessionId": "session-1"},
    )

    async def never_started(*_args, **_kwargs):
        return typed

    mock_run.side_effect = never_started
    req = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="corr-unprofiled-never-started",
        idempotencyKey="idem-unprofiled-never-started",
    )

    result = await ActivityEnvironment().run(omnigent_execute_activity, req)

    assert result.failure_class == "integration_error"
    assert result.provider_error_code == code
    assert result.retry_recommendation == recommendation
    assert result.diagnostics_ref == "artifact://diagnostics-never-started"
    assert result.output_refs == ["artifact://output-never-started"]
    assert result.metadata["omnigentSessionId"] == "session-1"
    mock_run.assert_called_once()


@pytest.mark.asyncio
@patch("moonmind.omnigent.execute.run_omnigent_execution")
async def test_unprofiled_activity_keeps_raising_ambiguous_terminal(
    mock_run, monkeypatch: pytest.MonkeyPatch, isolated_control_plane
) -> None:
    """Ambiguous still-running turns keep failing the Activity so a retry reattaches."""

    from moonmind.omnigent.execute import OmnigentSessionStillRunningError

    async def still_running(*_args, **_kwargs):
        raise OmnigentSessionStillRunningError("current marked turn is ambiguous")

    mock_run.side_effect = still_running
    req = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="corr-unprofiled-ambiguous",
        idempotencyKey="idem-unprofiled-ambiguous",
    )

    with pytest.raises(OmnigentSessionStillRunningError):
        await ActivityEnvironment().run(omnigent_execute_activity, req)


@pytest.mark.asyncio
async def test_generic_dispatch_keeps_generic_code_for_untyped_cause() -> None:
    from tests.unit.omnigent.test_generic_platform_production_services import _plan

    plan = _plan("opencode-go/model")

    class PlanStore:
        async def load(self, plan_ref):
            return plan

    class Realizer:
        async def execute(self, request, admitted):
            raise RuntimeError("boom")

    class Registry:
        def require(self, ref):
            return Realizer()

    result = await _try_generic_realizer_dispatch(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="workflow-untyped",
            idempotencyKey="step-untyped",
            resolvedSkillsetRef="artifact:skills",
            parameters={"executionPlanRef": plan.planRef},
        ),
        plan_store=PlanStore(),
        realizer_registry=Registry(),
    )

    assert result is not None
    assert result.provider_error_code == "OMNIGENT_GENERIC_DISPATCH_FAILED"
    assert result.retry_recommendation == "contact_administrator"


@pytest.mark.asyncio
async def test_generic_dispatch_names_a_cause_whose_message_is_empty() -> None:
    """``TimeoutError()`` has no text; the projection must still say what failed.

    Production recorded ``dispatchError: ""`` and a summary ending in ``: ``,
    which left nothing to triage from.
    """

    from tests.unit.omnigent.test_generic_platform_production_services import _plan

    plan = _plan("opencode-go/model")
    result = await _try_generic_realizer_dispatch(
        _explicit_plan_request(plan, explicit_binding=True, key="empty-cause"),
        plan_store=SimpleNamespace(load=AsyncMock(return_value=plan)),
        realizer_registry=SimpleNamespace(
            require=lambda _ref: SimpleNamespace(
                execute=AsyncMock(side_effect=TimeoutError())
            )
        ),
    )

    assert result is not None
    assert result.provider_error_code == "OMNIGENT_GENERIC_DISPATCH_FAILED"
    assert result.summary.endswith("dispatch failed: TimeoutError")
    assert result.metadata["dispatchError"] == "TimeoutError"


def _unpack_five(values):
    first, _second, _third, _fourth, _fifth = values
    return first


def _decode_report(text):
    import json

    return json.loads(text)


def _source_line(function, marker: str) -> int:
    import inspect

    lines, start = inspect.getsourcelines(function)
    return start + next(i for i, line in enumerate(lines) if marker in line)


_THIS_TEST_FILE = "tests/unit/workflows/temporal/test_omnigent_activities.py"


async def _dispatch_raising(cause, *, explicit_binding: bool, key: str):
    from tests.unit.omnigent.test_generic_platform_production_services import _plan

    plan = _plan("opencode-go/model")

    async def execute(_request, _admitted):
        cause()

    return await _try_generic_realizer_dispatch(
        _explicit_plan_request(plan, explicit_binding=explicit_binding, key=key),
        plan_store=SimpleNamespace(load=AsyncMock(return_value=plan)),
        realizer_registry=SimpleNamespace(
            require=lambda _ref: SimpleNamespace(execute=execute)
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_binding", [False, True])
async def test_untyped_dispatch_failure_records_its_source_location(
    explicit_binding: bool,
) -> None:
    """An unpack defect stored only its message; the raising line went with the image.

    Both FIFO schedules recorded "too many values to unpack (expected 5, got
    9)" and nothing else, so the failing boundary could not be located once
    the worker image was replaced. The durable result now names the line.
    """

    result = await _dispatch_raising(
        lambda: _unpack_five(list(range(9))),
        explicit_binding=explicit_binding,
        key="unpack",
    )

    assert result is not None
    assert result.provider_error_code == "OMNIGENT_GENERIC_DISPATCH_FAILED"
    assert result.metadata["dispatchErrorType"] == "ValueError"
    assert result.metadata["dispatchErrorLocation"] == (
        f"{_THIS_TEST_FILE}:{_source_line(_unpack_five, '= values')} in _unpack_five"
    )
    # The innermost frame is already first-party, so no separate origin.
    assert "dispatchErrorOrigin" not in result.metadata
    if explicit_binding:
        assert result.metadata["dispatchError"].startswith(
            "too many values to unpack (expected 5"
        )
    else:
        # Parameter-selected dispatch still keeps exception text out of history.
        assert "dispatchError" not in result.metadata
        assert "unpack" not in result.summary


@pytest.mark.asyncio
async def test_dispatch_failure_location_names_our_caller_of_a_library() -> None:
    result = await _dispatch_raising(
        lambda: _decode_report("{"), explicit_binding=True, key="library"
    )

    assert result is not None
    assert result.metadata["dispatchErrorType"] == "JSONDecodeError"
    # Library frames are named relative to their install root, never by the
    # worker's absolute paths.
    assert result.metadata["dispatchErrorLocation"].startswith("json/decoder.py:")
    assert result.metadata["dispatchErrorOrigin"] == (
        f"{_THIS_TEST_FILE}:{_source_line(_decode_report, 'json.loads')}"
        " in _decode_report"
    )


@pytest.mark.asyncio
async def test_dispatch_failure_location_never_records_a_host_path() -> None:
    namespace: dict[str, Any] = {}
    exec(
        compile(
            "def outside():\n    raise RuntimeError('boom')\n",
            "/home/operator/token=ghp_example/outside.py",
            "exec",
        ),
        namespace,
    )

    result = await _dispatch_raising(
        namespace["outside"], explicit_binding=False, key="outside"
    )

    assert result is not None
    assert result.metadata["dispatchErrorLocation"] == "outside.py:2 in outside"
    assert result.metadata["dispatchErrorOrigin"].startswith(f"{_THIS_TEST_FILE}:")
    assert "operator" not in str(result.metadata)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["codex", "claude"])
async def test_fifo_implementation_step_dispatches_its_repository_bound_plan(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both providers' admitted implementation plans reach their realizer.

    The FIFO schedules for Codex and Claude share this dispatch path. A
    repository-bound plan admits its inputs, then runs the realizer with the
    exact persisted plan instead of ending as a generic dispatch failure.
    """

    from moonmind.omnigent.harness_platform.execution_plan import (
        create_execution_plan_envelope,
    )
    from tests.unit.omnigent.test_plan_and_realizer_dispatch import (
        _compile_claude_plan,
        _compile_codex_plan,
    )

    monkeypatch.delenv("MOONMIND_OMNIGENT_GENERIC_CODEX_QUALIFIED", raising=False)
    monkeypatch.delenv("MOONMIND_OMNIGENT_GENERIC_CLAUDE_QUALIFIED", raising=False)
    compiled = (_compile_codex_plan if provider == "codex" else _compile_claude_plan)()
    repository_access = {
        "source_read": {
            "artifactRef": "artifact:repository-access",
            "snapshotRef": "repository-access-snapshot:sha256:" + "1" * 64,
        }
    }
    payload = compiled.payload.model_dump(mode="json", by_alias=True)
    payload["resolvedTools"] = {
        **(payload.get("resolvedTools") or {}),
        "repositoryAccess": repository_access,
    }
    plan = create_execution_plan_envelope(payload)
    events: list[tuple[str, str]] = []

    class Gateway:
        async def admit_execution_plan_inputs(self, *, request, plan):
            events.append(("admit", plan.planRef))

    class Realizer:
        async def execute(self, request, admitted):
            events.append(("execute", admitted.planRef))
            assert admitted.payload.harnessId == f"{provider}-native"
            assert admitted.payload.resolvedTools["repositoryAccess"] == (
                repository_access
            )
            assert request.parameters["executionPlanRef"] == plan.planRef
            return AgentRunResult(summary="implementation turn completed")

    result = await _try_generic_realizer_dispatch(
        _explicit_plan_request(plan, explicit_binding=True, key=f"fifo-{provider}"),
        plan_store=SimpleNamespace(load=AsyncMock(return_value=plan)),
        realizer_registry=SimpleNamespace(
            require=lambda ref: (
                Realizer() if ref == plan.payload.executionRealizerRef else None
            )
        ),
        artifact_gateway=Gateway(),
    )

    assert result == AgentRunResult(summary="implementation turn completed")
    assert events == [("admit", plan.planRef), ("execute", plan.planRef)]


@pytest.mark.asyncio
async def test_generic_dispatch_keeps_raising_ambiguous_terminal_for_retry() -> None:
    from moonmind.omnigent.execute import OmnigentSessionStillRunningError
    from tests.unit.omnigent.test_generic_platform_production_services import _plan

    plan = _plan("opencode-go/model")

    class PlanStore:
        async def load(self, plan_ref):
            return plan

    class Realizer:
        async def execute(self, request, admitted):
            raise OmnigentSessionStillRunningError(
                "current marked turn is still executing a tool"
            )

    class Registry:
        def require(self, ref):
            return Realizer()

    with pytest.raises(OmnigentSessionStillRunningError):
        await _try_generic_realizer_dispatch(
            AgentExecutionRequest(
                agentKind="external",
                agentId="omnigent",
                correlationId="workflow-ambiguous",
                idempotencyKey="step-ambiguous",
                resolvedSkillsetRef="artifact:skills",
                omnigentExecutionPlan=OmnigentExecutionPlanBinding(
                    planRef=plan.planRef,
                    planDigest="sha256:" + plan.planRef.rsplit(":", 1)[-1],
                    planArtifactRef="artifact:plan-ambiguous",
                    taskInputSnapshotRef="artifact:input-ambiguous",
                    taskInputSnapshotDigest="sha256:" + "a" * 64,
                ),
                parameters={"executionPlanRef": plan.planRef},
            ),
            plan_store=PlanStore(),
            realizer_registry=Registry(),
        )


@pytest.mark.asyncio
async def test_generic_profile_selection_fails_typed_when_host_plane_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOONMIND_OMNIGENT_GENERIC_HOST_ENABLED", "false")
    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="workflow-disabled",
        idempotencyKey="step-disabled",
        parameters={
            "omnigent": {
                "agentProfileRef": {
                    "profileId": "omnigent-opencode-default",
                    "version": 1,
                    "digest": "sha256:" + "1" * 64,
                }
            }
        },
    )

    result = await _try_generic_realizer_dispatch(request)

    assert result is not None
    assert result.failure_class == "configuration_error"
    assert result.provider_error_code == "OMNIGENT_GENERIC_REALIZER_NOT_READY"


@pytest.mark.parametrize(
    ("dimension", "changed"),
    [
        ("instructionDigest", "sha256:changed-instructions"),
        ("runtimeId", "codex"),
        ("model", "gpt-5.6"),
        ("effort", "high"),
        ("providerProfileId", "profile-2"),
        ("launchPolicyRef", "artifact://policy/2"),
        ("repositoryBranch", "feature/changed"),
        ("publishMode", "pull_request"),
    ],
)
def test_checkpoint_recovery_decision_requires_branch_for_immutable_change(
    dimension, changed
) -> None:
    immutable_source = {
        "instructionDigest": "sha256:instructions",
        "runtimeId": "omnigent",
        "model": "default",
        "effort": "medium",
        "providerProfileId": "profile-1",
        "launchPolicyRef": "artifact://policy/1",
        "repositoryBranch": "main",
        "publishMode": "none",
    }
    requested = {**immutable_source, dimension: changed}

    decision = _checkpoint_recovery_decision(
        {
            "immutableSource": immutable_source,
            "immutableRequested": requested,
            "liveReattachAvailable": True,
            "coldRestoreAvailable": True,
        }
    )

    assert decision == {
        "recoveryAction": "branch_required",
        "reasonCodes": [f"immutable_{dimension}_changed"],
    }


def test_checkpoint_recovery_decision_requires_new_session_without_branch_evidence() -> None:
    """Changed authority with no branch-capable evidence escalates (#3707 §5)."""

    immutable = {
        "instructionDigest": "sha256:instructions",
        "runtimeId": "omnigent",
        "model": "default",
        "effort": "medium",
        "providerProfileId": "profile-1",
        "launchPolicyRef": "artifact://policy/1",
        "repositoryBranch": "main",
        "publishMode": "none",
    }

    assert _checkpoint_recovery_decision(
        {
            "immutableSource": immutable,
            "immutableRequested": {**immutable, "model": "changed"},
            "omnigentCheckpoint": {
                "validation": {"branchCreationAvailable": False},
            },
        }
    ) == {
        "recoveryAction": "new_session_required",
        "reasonCodes": ["immutable_model_changed"],
    }
    assert _checkpoint_recovery_decision(
        {
            "immutableSource": immutable,
            "immutableRequested": {**immutable, "model": "changed"},
            "omnigentCheckpoint": {
                "validation": {"branchCreationAvailable": True},
            },
        }
    ) == {
        "recoveryAction": "branch_required",
        "reasonCodes": ["immutable_model_changed"],
    }


def test_checkpoint_recovery_decision_uses_the_closed_resume_vocabulary() -> None:
    """Every emitted action is a member of the one typed decision boundary."""

    from moonmind.omnigent.resume_decision import SESSION_RESUME_DECISIONS

    immutable = {
        "instructionDigest": "sha256:instructions",
        "runtimeId": "omnigent",
        "model": "default",
        "effort": "medium",
        "providerProfileId": "profile-1",
        "launchPolicyRef": "artifact://policy/1",
        "repositoryBranch": "main",
        "publishMode": "none",
    }
    emitted = {
        _checkpoint_recovery_decision({})["recoveryAction"],
        _checkpoint_recovery_decision(
            {
                "immutableSource": immutable,
                "immutableRequested": {**immutable, "model": "changed"},
            }
        )["recoveryAction"],
        _checkpoint_recovery_decision(
            {"immutableSource": immutable, "immutableRequested": immutable},
            cold_restore_authorized=True,
        )["recoveryAction"],
    }
    assert emitted <= SESSION_RESUME_DECISIONS
    assert "branch_required" in emitted
    assert "cold_restore" in emitted


def test_checkpoint_recovery_decision_fails_closed_without_authoritative_snapshot() -> None:
    decision = _checkpoint_recovery_decision(
        {"liveReattachAvailable": True, "coldRestoreAvailable": True}
    )

    assert decision == {
        "recoveryAction": "resume_unavailable",
        "reasonCodes": ["immutable_authority_missing"],
    }


def test_checkpoint_recovery_decision_selects_live_or_cold_with_bounded_rationale() -> None:
    immutable = {
        "instructionDigest": "sha256:instructions",
        "runtimeId": "omnigent",
        "model": "default",
        "effort": "medium",
        "providerProfileId": "profile-1",
        "launchPolicyRef": "artifact://policy/1",
        "repositoryBranch": "main",
        "publishMode": "none",
    }

    assert _checkpoint_recovery_decision(
        {
            "immutableSource": immutable,
            "immutableRequested": immutable,
            "liveReattachAvailable": False,
            "coldRestoreAvailable": False,
        },
        live_authority={
            "provider_lease": {"active": True},
            "host_registered": True,
            "session_valid": True,
            "first_message_consistent": True,
            "current_credential_generation": 4,
            "checkpoint_credential_generation": 4,
        },
        cold_restore_authorized=True,
        live_reattach_authorized=True,
    ) == {"recoveryAction": "live_reattach", "reasonCodes": ["all_authority_valid"]}
    assert _checkpoint_recovery_decision(
        {
            "immutableSource": immutable,
            "immutableRequested": immutable,
            "liveReattachAvailable": True,
            "coldRestoreAvailable": False,
        },
        live_authority={
            "provider_lease": None,
            "host_registered": False,
            "session_valid": False,
            "first_message_consistent": False,
            "current_credential_generation": 4,
            "checkpoint_credential_generation": 4,
        },
        cold_restore_authorized=True,
    ) == {
        "recoveryAction": "cold_restore",
        "reasonCodes": ["live_authority_unavailable"],
    }


def test_checkpoint_recovery_decision_ignores_caller_availability_assertions() -> None:
    immutable = {
        "instructionDigest": "sha256:instructions",
        "runtimeId": "omnigent",
        "model": "default",
        "effort": "medium",
        "providerProfileId": "profile-1",
        "launchPolicyRef": "artifact://policy/1",
        "repositoryBranch": "main",
        "publishMode": "none",
    }

    assert _checkpoint_recovery_decision(
        {
            "immutableSource": immutable,
            "immutableRequested": immutable,
            "liveReattachAvailable": True,
            "coldRestoreAvailable": True,
        }
    ) == {
        "recoveryAction": "resume_unavailable",
        "reasonCodes": ["checkpoint_authority_unavailable"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("required", [False, "authored", "legacy_skill", "security"])
@pytest.mark.parametrize("context_ref", [None, "artifact://art-context"])
async def test_direct_execution_delivers_admitted_remediation_context_before_dispatch(
    monkeypatch, isolated_control_plane, required, context_ref
):
    """The ordinary realizer path must deliver the same inputs as supervision."""
    from moonmind.workflows.temporal.activities import omnigent_session_activities

    lookup = AsyncMock(return_value=context_ref)
    monkeypatch.setattr(
        omnigent_session_activities, "_remediation_context_input_ref", lookup
    )
    security_lookup = AsyncMock(return_value=["artifact://art-native"])
    monkeypatch.setattr(
        omnigent_session_activities, "_remediation_security_input_refs", security_lookup
    )
    dispatch = AsyncMock(return_value=None)
    monkeypatch.setattr(
        omnigent_activities_module, "_try_generic_realizer_dispatch", dispatch
    )
    execute = AsyncMock(return_value=AgentRunResult(summary="done"))
    monkeypatch.setattr(omnigent_execute_module, "run_omnigent_execution", execute)
    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="mm:repair",
        idempotencyKey="step-1",
        inputRefs=["artifact://art-existing"],
        parameters=(
            {"workflow": {"remediation": {"target": {"workflowId": "mm:failed"}}}}
            if required in {"authored", "security"}
            else (
                {"metadata": {"moonmind": {"selectedSkill": "remediate-workflow"}}}
                if required == "legacy_skill"
                else {}
            )
        ),
    )
    if required == "security":
        request.parameters["workflow"]["remediation"]["target"]["securityFinding"] = {
            "findingId": "finding-1"
        }

    if required and context_ref is None:
        with pytest.raises(ValueError, match="remediation context"):
            await ActivityEnvironment().run(omnigent_execute_activity, request)
        execute.assert_not_awaited()
    else:
        await ActivityEnvironment().run(omnigent_execute_activity, request)
        delivered = execute.await_args.args[0]
        assert delivered.input_refs == [
            "artifact://art-existing",
            *([context_ref] if required else []),
            *(["artifact://art-native"] if required == "security" else []),
        ]
    if required:
        lookup.assert_awaited_once_with("mm:repair")
    else:
        lookup.assert_not_awaited()
    if required == "security" and context_ref:
        security_lookup.assert_awaited_once_with("mm:repair")
    else:
        security_lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_remediation_input_binding_reuses_same_context_without_mutating_request(
    monkeypatch,
):
    from moonmind.workflows.temporal.activities import omnigent_session_activities

    monkeypatch.setattr(
        omnigent_session_activities,
        "_remediation_context_input_ref",
        AsyncMock(return_value="artifact://art-context"),
    )
    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="mm:repair",
        idempotencyKey="step-1",
        inputRefs=["artifact://art-existing"],
        parameters={
            "workflow": {"remediation": {"target": {"workflowId": "mm:failed"}}}
        },
    )
    bound = await omnigent_session_activities.bind_remediation_context_inputs(request)
    rebound = await omnigent_session_activities.bind_remediation_context_inputs(bound)
    assert rebound.input_refs == ["artifact://art-existing", "artifact://art-context"]
    assert request.input_refs == ["artifact://art-existing"]
    assert rebound.idempotency_key == request.idempotency_key


@pytest.mark.asyncio
@patch("moonmind.omnigent.execute.run_omnigent_execution")
async def test_omnigent_execute_activity_delegates(
    mock_run, monkeypatch: pytest.MonkeyPatch, isolated_control_plane
):
    expected_result = AgentRunResult(summary="done", output_refs=[])
    heartbeats: list[tuple[object, ...]] = []

    async def delayed_run(*_args, **_kwargs):
        omnigent_execute_module._safe_heartbeat(  # type: ignore[attr-defined]
            {"omnigentSessionId": "session-1", "eventsCaptured": 1}
        )
        await asyncio.sleep(0.035)
        return expected_result

    mock_run.side_effect = delayed_run
    monkeypatch.setattr(
        omnigent_execute_module,
        "_ACTIVITY_HEARTBEAT_INTERVAL_SECONDS",
        0.01,
    )

    req = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="123",
        idempotencyKey="key",
    )

    env = ActivityEnvironment()
    env.on_heartbeat = lambda *details: heartbeats.append(details)
    result = await env.run(omnigent_execute_activity, req)

    assert result == expected_result
    mock_run.assert_called_once()
    called_req = mock_run.call_args.args[0]
    assert called_req == req
    assert isinstance(
        mock_run.call_args.kwargs["artifact_gateway"],
        TemporalOmnigentArtifactGateway,
    )
    assert isinstance(mock_run.call_args.kwargs["run_store"], OmnigentBridgeSessionStore)
    assert len(heartbeats) >= 2
    heartbeat_payloads = [
        detail
        for callback_args in heartbeats
        for detail in callback_args
        if isinstance(detail, dict)
    ]
    assert any(payload.get("activityAlive") is True for payload in heartbeat_payloads)
    assert all(
        payload.get("omnigentSessionId") == "session-1"
        for payload in heartbeat_payloads
        if payload.get("activityAlive") is True
        and payload.get("eventsCaptured") == 1
    )


@pytest.mark.asyncio
async def test_plan_bound_execute_dispatches_only_recorded_realizer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan_ref = "omnigent-execution-plan:sha256:" + "a" * 64
    plan = SimpleNamespace(
        planRef=plan_ref,
        payload=SimpleNamespace(executionRealizerRef="generic-omnigent-host@1"),
    )
    calls: list[str] = []

    class PlanStore:
        def __init__(self, _session_factory):
            pass

        async def load(self, loaded_ref: str):
            assert loaded_ref == plan_ref
            return plan

    class RecordedRealizer:
        async def execute(self, request, loaded_plan):
            calls.append("generic-omnigent-host@1")
            assert loaded_plan is plan
            return AgentRunResult(summary="recorded realizer completed")

    class Registry:
        def require(self, realizer_ref: str):
            calls.append(f"require:{realizer_ref}")
            assert realizer_ref == "generic-omnigent-host@1"
            return RecordedRealizer()

    from moonmind.omnigent.harness_platform import stores
    from moonmind.omnigent.realizers import registry

    monkeypatch.setattr(stores, "DbExecutionPlanStore", PlanStore)
    monkeypatch.setattr(registry, "get_default_registry", lambda: Registry())
    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        executionProfileRef="provider-codex",
        correlationId="workflow-codex",
        idempotencyKey="step-codex",
        omnigentExecutionPlan=OmnigentExecutionPlanBinding(
            planRef=plan_ref,
            planDigest="sha256:" + "a" * 64,
            planArtifactRef="art-plan-codex",
            taskInputSnapshotRef="art-task-codex",
            taskInputSnapshotDigest="sha256:" + "b" * 64,
        ),
    )

    result = await omnigent_activities_module._try_generic_realizer_dispatch(
        request,
        artifact_gateway=object(),
        run_store=object(),
    )

    assert result is not None
    assert result.summary == "recorded realizer completed"
    assert calls == [
        "require:generic-omnigent-host@1",
        "generic-omnigent-host@1",
    ]


_OMNIGENT_IMPORT_PROBE = r"""
import json
import sys

sys.path[:0] = json.loads(sys.argv[1])
import moonmind.omnigent.execute
import moonmind.workflows.temporal.activities.omnigent_activities

managed_runtime = {
    "moonmind.workflows.temporal.runtime.github_auth_broker",
    "moonmind.workflows.temporal.runtime.launcher",
    "moonmind.workflows.temporal.runtime.managed_session_controller",
}
loaded = sorted(managed_runtime & set(sys.modules))
if loaded:
    raise SystemExit(f"Omnigent execution loaded managed-runtime GitHub auth: {loaded}")
"""


def test_omnigent_execution_path_does_not_use_managed_github_broker(tmp_path) -> None:
    """Omnigent is an external-agent adapter, not a managed runtime launcher.

    The managed runtime's GitHub broker (socket, gh wrapper, credential helper,
    ``GITHUB_TOKEN`` injection) lives with its launcher; loading the Omnigent
    execution path in a fresh interpreter must not bring either along.
    """

    import json
    import subprocess
    import sys

    probe = subprocess.run(
        [sys.executable, "-I", "-c", _OMNIGENT_IMPORT_PROBE, json.dumps(sys.path)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert probe.returncode == 0, probe.stderr[-4000:] or probe.stdout[-4000:]


def test_checkpoint_recovery_request_builds_validated_candidate_workspace() -> None:
    from tests.unit.omnigent.test_oauth_profile_lifecycle import _checkpoint

    checkpoint = _checkpoint()
    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        executionProfileRef=checkpoint.provider_profile_id,
        correlationId="recovery-workflow",
        idempotencyKey="recovery-step",
        checkpointRecovery={
            "omnigentCheckpoint": checkpoint.model_dump(
                by_alias=True, mode="json", exclude_none=True
            )
        },
    )

    parsed = _checkpoint_recovery_from_request(request)

    assert parsed is not None
    parsed_checkpoint, candidate = parsed
    assert parsed_checkpoint == checkpoint
    assert candidate.loop_id == (
        f"{checkpoint.workflow_id}:{checkpoint.logical_step_id}"
    )
    assert candidate.head_ref == checkpoint.head_ref
    assert candidate.checkpoint_ref == checkpoint.workspace_checkpoint_ref


def test_checkpoint_recovery_requires_the_admitted_execution_plan() -> None:
    from tests.unit.omnigent.test_oauth_profile_lifecycle import _checkpoint

    plan_ref = "omnigent-execution-plan:sha256:" + "a" * 64
    checkpoint = _checkpoint().model_copy(
        update={
            "execution_plan_ref": plan_ref,
            "runtime_binding_ref": (
                "omnigent-runtime-binding:sha256:" + "b" * 64
            ),
            "runtime_binding_revision": 2,
            "runtime_binding_fencing_generation": 3,
        }
    )
    checkpoint_payload = checkpoint.model_dump(
        by_alias=True, mode="json", exclude_none=True
    )
    binding = OmnigentExecutionPlanBinding(
        planRef=plan_ref,
        planDigest="sha256:" + "a" * 64,
        planArtifactRef="art-plan",
        taskInputSnapshotRef="art-input",
        taskInputSnapshotDigest="sha256:" + "c" * 64,
    )
    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        executionProfileRef=checkpoint.provider_profile_id,
        correlationId="recovery-workflow",
        idempotencyKey="recovery-step",
        omnigentExecutionPlan=binding,
        checkpointRecovery={"omnigentCheckpoint": checkpoint_payload},
    )

    parsed = _checkpoint_recovery_from_request(request)
    assert parsed is not None
    assert parsed[0].execution_plan_ref == plan_ref

    mismatched = request.model_copy(
        update={
            "omnigent_execution_plan": binding.model_copy(
                update={
                    "plan_ref": (
                        "omnigent-execution-plan:sha256:" + "d" * 64
                    ),
                    "plan_digest": "sha256:" + "d" * 64,
                }
            )
        }
    )
    with pytest.raises(
        ValueError,
        match="checkpoint execution plan does not match the admitted request",
    ):
        _checkpoint_recovery_from_request(mismatched)


def test_checkpoint_branch_request_requires_explicit_action_and_new_boundary() -> None:
    from tests.unit.omnigent.test_oauth_profile_lifecycle import _checkpoint

    checkpoint = _checkpoint()
    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        executionProfileRef=checkpoint.provider_profile_id,
        correlationId="branch-workflow",
        idempotencyKey="branch-turn-1",
        checkpointRecovery={
            "recoveryAction": "branch_required",
            "omnigentCheckpoint": checkpoint.model_dump(
                by_alias=True, mode="json", exclude_none=True
            ),
        },
    )

    parsed = _checkpoint_branch_from_request(request)

    assert parsed is not None
    parsed_checkpoint, candidate = parsed
    assert parsed_checkpoint == checkpoint
    assert candidate.checkpoint_ref == checkpoint.workspace_checkpoint_ref


def test_checkpoint_branch_request_is_derived_from_immutable_input_change() -> None:
    from tests.unit.omnigent.test_oauth_profile_lifecycle import _checkpoint

    checkpoint = _checkpoint()
    source = {
        "instructionDigest": "sha256:old",
        "runtimeId": "omnigent",
        "model": "default",
        "effort": "medium",
        "providerProfileId": checkpoint.provider_profile_id,
        "launchPolicyRef": checkpoint.launch_policy_ref,
        "repositoryBranch": "main",
        "publishMode": "none",
    }
    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        executionProfileRef=checkpoint.provider_profile_id,
        correlationId="branch-workflow",
        idempotencyKey="branch-turn-derived",
        checkpointRecovery={
            "omnigentCheckpoint": checkpoint.model_dump(
                by_alias=True, mode="json", exclude_none=True
            ),
            "immutableSource": source,
            "immutableRequested": {
                **source,
                "instructionDigest": "sha256:new",
            },
            "liveReattachAvailable": True,
            "coldRestoreAvailable": True,
        },
    )

    assert _checkpoint_branch_from_request(request) is not None
    assert request.checkpoint_recovery["recoveryDecision"] == {
        "recoveryAction": "branch_required",
        "reasonCodes": ["immutable_instructionDigest_changed"],
    }


def test_checkpoint_branch_request_rejects_source_idempotency_boundary() -> None:
    from tests.unit.omnigent.test_oauth_profile_lifecycle import _checkpoint

    checkpoint = _checkpoint()
    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        executionProfileRef=checkpoint.provider_profile_id,
        correlationId="branch-workflow",
        idempotencyKey=checkpoint.idempotency_key,
        checkpointRecovery={
            "recoveryAction": "branch_required",
            "omnigentCheckpoint": checkpoint.model_dump(
                by_alias=True, mode="json", exclude_none=True
            ),
        },
    )

    with pytest.raises(ValueError, match="new idempotency key"):
        _checkpoint_branch_from_request(request)


@pytest.mark.asyncio
async def test_live_recovery_authority_requires_matching_current_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.omnigent.test_oauth_profile_lifecycle import _checkpoint

    checkpoint = _checkpoint().model_copy(
        update={
            "provider_lease_ref": "provider-lease",
            "host_lease_ref": "host-lease",
            "omnigent_host_id": "host-1",
            "omnigent_session_id": "session-1",
            "last_bridge_event_cursor": "4",
            "first_message_id": "message-1",
            "first_message_digest": "sha256:" + "a" * 64,
            "execution_plan_ref": (
                "omnigent-execution-plan:sha256:" + "b" * 64
            ),
            "runtime_binding_ref": (
                "omnigent-runtime-binding:sha256:" + "c" * 64
            ),
            "runtime_binding_revision": 4,
            "runtime_binding_fencing_generation": 5,
        }
    )
    provider = SimpleNamespace(credential_generation=checkpoint.credential_generation)
    provider_lease = SimpleNamespace(
        lease_id="provider-lease",
        owner_id="owner-1",
        idempotency_key=checkpoint.idempotency_key,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )

    class Result:
        def __init__(self, value):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

        def scalars(self):
            value = self.value if isinstance(self.value, list) else [self.value]
            return SimpleNamespace(all=lambda: value)

        def scalar(self):
            return self.value

    class Session:
        calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, *_args):
            return provider

        async def execute(self, _query):
            self.calls += 1
            return Result(provider_lease if self.calls == 1 else 7)

    host = SimpleNamespace(
        omnigent_host_id="host-1",
        omnigent_session_id="session-1",
        bridge_session_id=checkpoint.bridge_session_id,
        status="assigned",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        model_dump=lambda **_kwargs: {
            "leaseId": "host-lease",
            "status": "assigned",
            "credentialGeneration": checkpoint.credential_generation,
        },
    )
    bridge = SimpleNamespace(
        omnigent_host_id="host-1",
        omnigent_session_id="session-1",
        status="active",
        first_message_digest=checkpoint.first_message_digest,
        first_message_item_id="message-1",
        first_message_pending_id=None,
        first_message_state="posted",
    )

    provider_authority = SimpleNamespace(
        providerProfileRef=checkpoint.provider_profile_id,
        providerLeaseRef=checkpoint.provider_lease_ref,
        credentialGeneration=checkpoint.credential_generation,
    )
    runtime_state = SimpleNamespace(
        binding=SimpleNamespace(
            executionPlanRef=checkpoint.execution_plan_ref,
            runtimeBindingRef=checkpoint.runtime_binding_ref,
            hostBindingRef=checkpoint.host_binding_ref,
            hostLeaseRef=checkpoint.host_lease_ref,
            omnigentHostId=checkpoint.omnigent_host_id,
            omnigentSessionId=checkpoint.omnigent_session_id,
            providerLeases={"primary-model": provider_authority},
        ),
        revision=checkpoint.runtime_binding_revision,
        fencing_generation=checkpoint.runtime_binding_fencing_generation,
    )

    class RuntimeBindingStore:
        def __init__(self, _session_factory):
            pass

        async def get_state(self, binding_ref):
            assert binding_ref == checkpoint.runtime_binding_ref
            return runtime_state

    from moonmind.omnigent.harness_platform import stores

    monkeypatch.setattr(stores, "DbRuntimeBindingStore", RuntimeBindingStore)
    authority = await _resolve_live_recovery_authority(
        checkpoint=checkpoint,
        session_factory=Session,
        host_repository=SimpleNamespace(
            get_host_lease=lambda _lease_id: _async_value(host)
        ),
        run_store=SimpleNamespace(
            get_bridge_session=lambda _bridge_id: _async_value(bridge)
        ),
    )

    assert authority["provider_lease"]["active"] is True
    assert authority["host_registered"] is True
    assert authority["session_valid"] is True
    assert authority["first_message_consistent"] is True
    assert authority["runtime_binding_current"] is True
    assert (
        authority["current_credential_generation"]
        == checkpoint.credential_generation
    )

    runtime_state.revision += 1
    stale_authority = await _resolve_live_recovery_authority(
        checkpoint=checkpoint,
        session_factory=Session,
        host_repository=SimpleNamespace(
            get_host_lease=lambda _lease_id: _async_value(host)
        ),
        run_store=SimpleNamespace(
            get_bridge_session=lambda _bridge_id: _async_value(bridge)
        ),
    )

    assert stale_authority["runtime_binding_current"] is False
    assert stale_authority["host_registered"] is False
    assert stale_authority["session_valid"] is False
    assert stale_authority["first_message_consistent"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lease_rows",
    [
        [],
        [
            SimpleNamespace(
                lease_id="provider-lease",
                owner_id="owner-1",
                idempotency_key="wrong-boundary",
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        ],
        [
            SimpleNamespace(
                lease_id="provider-lease",
                owner_id="owner-1",
                idempotency_key="checkpoint-key",
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            ),
            SimpleNamespace(
                lease_id="provider-lease",
                owner_id="owner-2",
                idempotency_key="checkpoint-key",
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            ),
        ],
    ],
)
async def test_live_recovery_authority_fails_closed_for_ambiguous_or_mismatched_lease(
    lease_rows,
) -> None:
    from tests.unit.omnigent.test_oauth_profile_lifecycle import _checkpoint

    checkpoint = _checkpoint().model_copy(
        update={
            "idempotency_key": "checkpoint-key",
            "provider_lease_ref": "provider-lease",
            "host_lease_ref": "host-lease",
            "omnigent_host_id": "host-1",
            "omnigent_session_id": "session-1",
            "last_bridge_event_cursor": "4",
            "first_message_id": "message-1",
            "first_message_digest": "sha256:" + "a" * 64,
        }
    )

    class Result:
        def __init__(self, value):
            self.value = value

        def scalars(self):
            return SimpleNamespace(all=lambda: self.value)

        def scalar(self):
            return self.value

    class Session:
        calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, *_args):
            return SimpleNamespace(
                credential_generation=checkpoint.credential_generation
            )

        async def execute(self, _query):
            self.calls += 1
            return Result(lease_rows if self.calls == 1 else 7)

    authority = await _resolve_live_recovery_authority(
        checkpoint=checkpoint,
        session_factory=Session,
        host_repository=SimpleNamespace(get_host_lease=lambda _ref: _async_value(None)),
        run_store=SimpleNamespace(get_bridge_session=lambda _ref: _async_value(None)),
    )

    assert authority["provider_lease"] is None or not authority["provider_lease"][
        "active"
    ]


async def _async_value(value):
    return value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "activity_fn",
    [omnigent_execute_activity, omnigent_profile_bound_execute_activity],
    ids=["execute", "profile_bound_execute"],
)
async def test_profiled_request_without_plan_returns_typed_retirement_result(
    monkeypatch: pytest.MonkeyPatch, isolated_control_plane, activity_fn
) -> None:
    """A profiled request with no admitted plan ran only on the removed coordinator.

    It must not reach the provider; it reports the typed realizer-unavailable
    result with the retirement message so the operator can recreate the step.
    """

    from moonmind.omnigent.harness_platform.support import (
        PROFILE_BOUND_RETIRED_MESSAGE,
    )

    monkeypatch.setattr(
        omnigent_activities_module,
        "_try_generic_realizer_dispatch",
        AsyncMock(return_value=None),
    )
    execute = AsyncMock(return_value=AgentRunResult(summary="must not run"))
    monkeypatch.setattr(omnigent_execute_module, "run_omnigent_execution", execute)
    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="legacy-run",
        idempotencyKey="legacy-key",
        executionProfileRef="codex-profile-1",
        parameters={"publishMode": "none"},
    )

    result = await ActivityEnvironment().run(activity_fn, request)

    assert result.failure_class == "integration_error"
    assert result.provider_error_code == "OMNIGENT_EXECUTION_REALIZER_UNAVAILABLE"
    assert result.summary == PROFILE_BOUND_RETIRED_MESSAGE
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_unprofiled_execute_claims_the_canonical_turn_boundary(
    monkeypatch: pytest.MonkeyPatch, isolated_control_plane
) -> None:
    """The unprofiled path mutates the provider, so it claims like every other.

    A request with no ``executionProfileRef`` is not realizer-dispatched, yet
    ``run_omnigent_execution`` creates a provider session and posts its first message. Before this boundary it did so
    with no command claim, no immutable admission, no owner check, and no
    cleanup fence.
    """

    from moonmind.omnigent.control_plane import OmnigentControlPlaneStore, TurnSource
    from moonmind.omnigent.control_plane.identities import canonical_omnigent_session_id

    session_factory = isolated_control_plane

    expected_result = AgentRunResult(
        summary="unprofiled path",
        output_refs=[],
        metadata={"omnigentSessionId": "provider-session-unprofiled"},
    )

    async def fake_run(*_args, **_kwargs):
        return expected_result

    monkeypatch.setattr(omnigent_execute_module, "run_omnigent_execution", fake_run)

    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="unprofiled-run",
        idempotencyKey="unprofiled-key",
    )

    result = await ActivityEnvironment().run(omnigent_execute_activity, request)

    assert result == expected_result
    session_id = canonical_omnigent_session_id(
        workflow_id="unprofiled-run",
        step_execution_id="unprofiled-run",
        agent_run_id="unprofiled-run",
    )
    store = OmnigentControlPlaneStore(session_factory)
    async with store.transaction() as repos:
        session = await repos.sessions.get(session_id)
        turns = await repos.turn_attempts.list_for_session(session_id)
        commands = await repos.commands.list_for_session(session_id)
        cleanup = await repos.cleanup.get(session_id)

    assert [turn.lineage_kind for turn in turns] == [TurnSource.INITIAL.value]
    assert len(commands) == 1
    # The admitted turn fenced incompatible cleanup before the provider mutation
    # and the delivered provider session is attached to canonical authority.
    assert cleanup is not None and cleanup.generation >= 1
    assert session.provider_session_ref == "provider-session-unprofiled"


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_binding", [False, True])
async def test_projected_host_refresh_failure_reaches_bounded_same_request_retry(
    monkeypatch, explicit_binding
):
    import moonmind.workflows.temporal.workflows.agent_run as agent_run_module
    from moonmind.omnigent.host_failures import OmnigentOAuthHostError
    from tests.unit.omnigent.test_generic_platform_production_services import _plan

    plan = _plan("opencode-go/model")
    failure = OmnigentOAuthHostError(
        "existing host GitHub projection refresh failed; retain the host for retry",
        code="OMNIGENT_GITHUB_PROJECTION_REFRESH_FAILED",
    )
    failure.admitted_provider_capacity_cleanup_completed = False
    result = AgentRunResult(summary="continued on the same host")
    execute = AsyncMock(side_effect=[failure, result])
    registry = SimpleNamespace(require=lambda _ref: SimpleNamespace(execute=execute))
    plan_store = SimpleNamespace(load=AsyncMock(return_value=plan))
    binding = OmnigentExecutionPlanBinding(
        planRef=plan.planRef,
        planDigest="sha256:" + plan.planRef.rsplit(":", 1)[-1],
        planArtifactRef="artifact:refresh-plan",
        taskInputSnapshotRef="artifact:refresh-input",
        taskInputSnapshotDigest="sha256:" + "a" * 64,
    )
    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        executionProfileRef="codex",
        correlationId="workflow-refresh",
        idempotencyKey="step-refresh",
        resolvedSkillsetRef="artifact:skills",
        omnigentExecutionPlan=binding if explicit_binding else None,
        parameters={"executionPlanRef": plan.planRef},
    )
    clocks = iter(
        [
            datetime(2026, 10, 8, tzinfo=UTC),
            datetime(2026, 10, 8, tzinfo=UTC) + timedelta(seconds=20),
        ]
    )
    monkeypatch.setattr(agent_run_module.workflow, "now", lambda: next(clocks))
    attempts = []

    async def admitted_attempt(**kwargs):
        attempts.append(kwargs)
        response = await _try_generic_realizer_dispatch(
            kwargs["request"],
            plan_store=plan_store,
            realizer_registry=registry,
        )
        return response, None

    run = agent_run_module.MoonMindAgentRun()
    monkeypatch.setattr(
        run, "_execute_omnigent_with_admitted_capacity", admitted_attempt
    )
    actual, _ = await run._execute_profile_bound_with_remaining_budget(
        act_name="integration.omnigent.profile_bound_execute",
        request=request,
        admission=object(),
        parent_info=None,
        stc_seconds=3600,
        admit_capacity_before_activity=False,
        execution_plan_admission=True,
    )
    assert actual == result
    assert [attempt["stc_seconds"] for attempt in attempts] == [3600, 3580]
    assert all(attempt["request"] is request for attempt in attempts)
    assert all(attempt["retry_policy"].maximum_attempts == 1 for attempt in attempts)
    assert execute.await_count == 2
    assert failure.admitted_provider_capacity_cleanup_completed is False
    assert [call.args[0].idempotency_key for call in execute.await_args_list] == [
        "step-refresh",
        "step-refresh",
    ]
