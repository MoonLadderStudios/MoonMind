"""Unit tests for recurring workflow scheduling service."""

from __future__ import annotations

import copy
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.services.omnigent_execution_plan_service import PersistedOmnigentExecutionPlan

from api_service.db.models import (
    Base,
    ManagedAgentProviderProfile,
    OmnigentAgentProfile,
    OmnigentAgentProfileUsage,
    OmnigentAgentProfileVersion,
    OmnigentOAuthHostBindingRecord,
    RecurringWorkflowDefinition,
    RecurringWorkflowRun,
    MoonMindWorkflowState,
    RecurringWorkflowRunOutcome,
    TemporalArtifact,
    TemporalArtifactStatus,
    TemporalExecutionRecord,
    TemporalWorkflowType,
)
from api_service.services.provider_profile_runtime import (
    ProviderProfileRuntimeMismatchError,
)
from api_service.services.recurring_workflows_service import (
    RecurringScheduleRuntimeSummary,
    RecurringWorkflowConflictError,
    RecurringWorkflowsService,
    RecurringWorkflowValidationError,
)
from moonmind.security.operator_admission import OperatorAdmission
from moonmind.workflows.temporal.client import ScheduleTriggerResult
from moonmind.workflows.temporal.schedule_mapping import make_scheduled_workflow_id_base
from moonmind.workflows.temporal.schedule_errors import (
    ScheduleNotFoundError,
    ScheduleOperationError,
)

pytestmark = [pytest.mark.asyncio]


@pytest.mark.parametrize("owned_admission", [False, True])
@pytest.mark.parametrize("migrated_route", [False, True])
async def test_existing_action_needs_server_identity_admission(
    mock_temporal_adapter, owned_admission, migrated_route,
):
    from moonmind.workflows.executions.provider_profile_projection import (
        PROVIDER_PROFILE_MEMO_KEY,
        PROVIDER_PROFILE_SEARCH_ATTRIBUTE,
    )

    definition_id = uuid4()
    service = RecurringWorkflowsService(
        None, temporal_client_adapter=mock_temporal_adapter
    )
    workflow_type, workflow_input = service._workflow_bundle_for_target(
        definition_id=definition_id,
        name="Scheduled work",
        owner_user_id=None,
        target_payload={
            "workflowType": "MoonMind.UserWorkflow",
            "initialParameters": {},
        },
    )
    memo = {PROVIDER_PROFILE_MEMO_KEY: {}}
    if owned_admission:
        memo["publicationGitIdentityAdmission"] = {
            "schemaVersion": "v1",
            "identity": workflow_input["initial_parameters"]["_publicationGitIdentity"],
        }
    action = SimpleNamespace(
        workflow=workflow_type,
        id=make_scheduled_workflow_id_base(definition_id),
        args=[workflow_input],
        task_queue="mm.workflow.user.v2" + (".publication-v1" if migrated_route else ""),
        memo=memo,
        typed_search_attributes=[
            SimpleNamespace(key=SimpleNamespace(name=PROVIDER_PROFILE_SEARCH_ATTRIBUTE))
        ],
    )
    assert service._schedule_action_mismatch(
        action=action,
        definition_id=definition_id,
        workflow_type=workflow_type,
        workflow_input=workflow_input,
    ) is (not (owned_admission and migrated_route))


@asynccontextmanager
async def recurring_db(tmp_path: Path):
    db_path = tmp_path / "recurring_workflows.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", future=True)
    async_session_maker = sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        # Compiler doubles below return these durable artifact identities.
        # Keep their metadata real instead of bypassing target retention.
        async with async_session_maker() as artifacts_session:
            artifacts_session.add_all(
                TemporalArtifact(
                    artifact_id=artifact_id,
                    storage_key=f"schedule-fixture/{artifact_id}",
                    status=TemporalArtifactStatus.COMPLETE,
                    created_by_principal="operator",
                )
                for artifact_id in ("art_plan", "art_task", "art_profile", "art_skills")
            )
            await artifacts_session.commit()
        yield async_session_maker
    finally:
        await engine.dispose()


def _mock_compiler_dependency_owner(monkeypatch):
    """Pair synthetic compiler metadata with an explicit publication double.

    These scheduling units intentionally do not create plan envelopes/bytes.
    Actual store records still use the real dependency owner; its production
    boundary is exercised in compiler, schedule-root and PostgreSQL tests.
    """
    current = RecurringWorkflowsService._retain_target_artifacts
    if getattr(current, "_synthetic_schedule_owner", False):
        return

    async def retain(self, target, **kwargs):
        from moonmind.workflows.temporal.artifacts import (
            TemporalArtifactRepository,
            schedule_input_artifact_ids,
        )

        binding = (target.get("initialParameters") or {}).get("omnigentExecutionPlan")
        refs = schedule_input_artifact_ids(target)
        if isinstance(binding, dict) and refs:
            rows = [await self._session.get(TemporalArtifact, ref) for ref in refs]
            if all(
                row is not None
                and row.storage_key == f"schedule-fixture/{row.artifact_id}"
                for row in rows
            ):
                await TemporalArtifactRepository(self._session).retain_schedule_inputs(
                    target
                )
                root_id = binding["planArtifactRef"].removeprefix("artifact:")
                assert root_id in refs
                return root_id
        return await current(self, target, **kwargs)

    retain._synthetic_schedule_owner = True
    monkeypatch.setattr(RecurringWorkflowsService, "_retain_target_artifacts", retain)
    keep_current = RecurringWorkflowsService._keep_saved_inputs

    async def keep(self, definition):
        from moonmind.workflows.temporal.artifacts import TemporalArtifactService

        # Only a real artifact service published bytes that can be copied.
        if isinstance(self._artifact_service, TemporalArtifactService):
            return await keep_current(self, definition)
        return False

    monkeypatch.setattr(RecurringWorkflowsService, "_keep_saved_inputs", keep)


@pytest.fixture(autouse=True)
def _synthetic_compiler_dependencies(monkeypatch):
    _mock_compiler_dependency_owner(monkeypatch)


@pytest.fixture(autouse=True)
def _managed_default_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep runtime-less fixtures on a plan-free managed default.

    These tests exercise scheduling mechanics with targets that name no
    runtime. Under an Omnigent default such a target is admitted through plan
    compilation (MoonLadderStudios/MoonMind#3935), which the tests for that
    behavior opt into explicitly.
    """

    from moonmind.config.settings import settings

    monkeypatch.setattr(settings.workflow, "default_runtime", "codex_cli")


@pytest.fixture
def mock_temporal_adapter():
    adapter = MagicMock()
    adapter.create_schedule = AsyncMock(return_value="mm-schedule:id")
    adapter.update_schedule = AsyncMock()
    adapter.pause_schedule = AsyncMock()
    adapter.unpause_schedule = AsyncMock()
    adapter.trigger_schedule = AsyncMock(return_value=ScheduleTriggerResult())
    adapter.delete_schedule = AsyncMock()
    adapter.describe_schedule = AsyncMock()
    adapter.resolve_workflow_task_queue = MagicMock(return_value="mm.workflow.user.v2")
    return adapter


@pytest.mark.parametrize(
    "forged_identity",
    [{"name": "forged", "email": "forged@example.invalid"}, "malformed"],
)
async def test_create_definition_creates_temporal_schedule(
    tmp_path: Path, mock_temporal_adapter, monkeypatch, forged_identity
) -> None:
    from moonmind.config.settings import settings

    monkeypatch.setattr(settings.workflow, "git_user_name", "Admitted operator")
    monkeypatch.setattr(settings.workflow, "git_user_email", "admitted@example.invalid")
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            definition = await service.create_definition(
                name="Daily Demo",
                description="Nightly schedule",
                enabled=True,
                schedule_type="cron",
                cron="0 6 * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=uuid4(),
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {
                        "_publicationGitIdentity": forged_identity,
                        "publicationGitIdentityAdmission": {
                            "schemaVersion": "v1",
                            "identity": {
                                "name": "forged",
                                "email": "forged@example.invalid",
                            },
                        },
                        # Only submission admits repository tool selections.
                        "repositoryToolAdmissions": [
                            {"tool": "gitlab.merge_request", "principalRef": "forged"}
                        ],
                        "repository": "MoonLadderStudios/MoonMind",
                        "targetRuntime": "codex",
                        "task": {
                            "instructions": "Queue job",
                            "publish": {"mode": "none"},
                            "skill": {"id": "auto", "args": {}},
                        },
                    },
                },
                policy={"misfireGraceSeconds": 300},
            )

            assert definition.schedule_type.value == "cron"
            assert definition.next_run_at is not None
            assert definition.next_run_at.hour == 6
            assert definition.next_run_at.minute == 0
            assert definition.version == 1

            mock_temporal_adapter.create_schedule.assert_called_once()
            call_kwargs = mock_temporal_adapter.create_schedule.call_args.kwargs
            assert call_kwargs["definition_id"] == definition.id
            assert call_kwargs["cron_expression"] == "0 6 * * *"
            assert call_kwargs["timezone"] == "UTC"
            assert call_kwargs["workflow_type"] == "MoonMind.UserWorkflow"
            assert call_kwargs["workflow_input"]["workflow_type"] == (
                "MoonMind.UserWorkflow"
            )
            assert "workflowType" not in call_kwargs["workflow_input"]
            identity = {
                "name": "Admitted operator",
                "email": "admitted@example.invalid",
            }
            assert (
                call_kwargs["workflow_input"]["initial_parameters"][
                    "_publicationGitIdentity"
                ]
                == identity
            )
            assert call_kwargs["memo"]["publicationGitIdentityAdmission"] == {
                "schemaVersion": "v1",
                "identity": identity,
            }
            assert (
                "_publicationGitIdentity" not in definition.target["initialParameters"]
            )
            for parameters in (
                definition.target["initialParameters"],
                call_kwargs["workflow_input"]["initial_parameters"],
            ):
                assert "repositoryToolAdmissions" not in parameters
            assert (
                call_kwargs["workflow_input"]["initial_parameters"]["task"][
                    "instructions"
                ]
                == "Queue job"
            )
            assert call_kwargs["workflow_input"]["initial_parameters"]["system"][
                "recurrence"
            ]["definitionId"] == str(definition.id)
            assert call_kwargs["search_attributes"] == {
                "mm_owner_type": "user",
                "mm_owner_id": str(definition.owner_user_id),
                "mm_provider_profile": "ppstpending",
            }


@pytest.mark.parametrize("explicit_configuration", [False, True])
@pytest.mark.parametrize("flat_selection", [False, True])
async def test_create_definition_compiles_agent_profile_snapshot_separately(
    explicit_configuration,
    flat_selection,
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_model = "vendor/" + "future-model-" * 16
    provider_effort = "future-provider-effort"
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        "profileId": "omnigent-bootstrap-default",
        "version": 1,
        "digest": "sha256:" + "a" * 64,
        "providerProfileRef": "codex-openai-oauth",
        "executionProfileRef": "omnigent-codex@1",
        "launchPolicyRef": "codex-on-demand@1",
        "agentId": "upstream-codex-agent",
        "document": {
            "model": {"settings": {}},
            "rag": {},
            "capture": {"stream": True},
            "workspace": {"mutation": "allowed"},
        },
    }
    resolver = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(
        "api_service.services.recurring_workflows_service.resolve_agent_profile_snapshot",
        resolver,
    )
    default_resolver = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(
        "api_service.services.recurring_workflows_service.resolve_default_agent_profile_snapshot",
        default_resolver,
    )
    plan_binding = {
        "planRef": "omnigent-execution-plan:sha256:" + "b" * 64,
        "planDigest": "sha256:" + "b" * 64,
        "planArtifactRef": "art_plan",
        "taskInputSnapshotRef": "art_task",
        "taskInputSnapshotDigest": "sha256:" + "c" * 64,
    }
    compile_plan = AsyncMock(
        return_value=_CompiledPlan(
            binding=SimpleNamespace(
                model_dump=lambda **_kwargs: dict(plan_binding)
            ),
            artifact_refs=("art_profile", "art_skills", "art_plan"),
            resolved_skillset_ref="art_skills",
            runtime_provider_rollout={"targetId": "codex.generic-omnigent"},
        )
    )
    monkeypatch.setattr(
        "api_service.services.omnigent_execution_plan_service."
        "compile_and_persist_execution_plan",
        compile_plan,
    )
    monkeypatch.setattr(
        "api_service.services.omnigent_execution_plan_service."
        "persist_json_artifact",
        AsyncMock(return_value=("art_task", "sha256:" + "c" * 64)),
    )

    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id="codex-openai-oauth",
                runtime_id="codex_cli",
                provider_id="openai",
                default_model=provider_model,
                default_effort=provider_effort,
            )
        )
        await session.flush()
        service = RecurringWorkflowsService(
            session,
            temporal_client_adapter=mock_temporal_adapter,
            artifact_service=SimpleNamespace(),
        )
        definition = await service.create_definition(
            name="Profile schedule",
            description=None,
            enabled=True,
            schedule_type="cron",
            cron="0 6 * * *",
            timezone="UTC",
            scope_type="personal",
            scope_ref=None,
            owner_user_id=uuid4(),
            target={
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {
                    "targetRuntime": "omnigent",
                    **(
                        {"model": "saved-flat-model", "effort": "max"}
                        if flat_selection
                        else {}
                    ),
                    "omnigent": {
                        "executionTargetRef": "omnigent-codex@1",
                        "launchPolicyRef": "codex-on-demand@1",
                    },
                    "workflow": {
                        "instructions": "Run the selected profile.",
                        "runtime": {
                            "mode": "omnigent",
                            "profileId": "codex-openai-oauth",
                        },
                    },
                },
            },
            policy=None,
            agent_profile_selection=(
                {
                    "profileId": "omnigent-bootstrap-default",
                    "providerProfileRef": "codex-openai-oauth",
                }
                if explicit_configuration
                else None
            ),
            actor=OperatorAdmission(via="loopback"),
        )

    # The created target is provenance, not a pin: fresh occurrences follow
    # the installed backend's qualified target.
    assert definition.target["runtimeProviderTarget"] == {
        "targetId": "codex.generic-omnigent"
    }
    assert "runtimeProviderTargetUpdatePolicy" not in definition.target
    initial_parameters = definition.target["initialParameters"]
    assert initial_parameters["agentProfileSnapshot"] == snapshot
    assert initial_parameters["omnigent"] == {
        "executionTargetRef": "omnigent-codex@1",
        "launchPolicyRef": "codex-on-demand@1",
    }
    assert "agentProfileRef" not in initial_parameters["omnigent"]
    assert "executionProfileRef" not in initial_parameters["omnigent"]
    assert initial_parameters["omnigentExecutionPlan"] == plan_binding
    assert initial_parameters["resolvedSkillsetRef"] == "art_skills"
    assert compile_plan.await_count == 1
    if not explicit_configuration:
        assert default_resolver.await_args.kwargs["provider_profile_ref"] == "codex-openai-oauth"
        resolver.assert_not_awaited()
        expected_model = "saved-flat-model" if flat_selection else provider_model
        expected_effort = "max" if flat_selection else provider_effort
        assert initial_parameters["model"] == expected_model
        assert initial_parameters["effort"] == expected_effort
        assert (
            compile_plan.await_args.kwargs["initial_parameters"]["model"]
            == expected_model
        )
    scheduled_parameters = mock_temporal_adapter.create_schedule.await_args.kwargs[
        "workflow_input"
    ]["initial_parameters"]
    assert scheduled_parameters["agentProfileSnapshot"] == snapshot
    assert scheduled_parameters["omnigent"] == initial_parameters["omnigent"]
    assert scheduled_parameters["omnigentExecutionPlan"] == plan_binding


@pytest.mark.parametrize("explicit_configuration", [False, True])
@pytest.mark.parametrize("step_capture", [None, {"snapshots": False}])
async def test_schedule_admission_carries_authored_capture_settings(
    step_capture,
    explicit_configuration,
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Capture is resolved with the profile, or refused where it would be lost."""

    class Resolved(Exception):
        pass

    resolver = AsyncMock(side_effect=Resolved)
    name = "resolve_agent_profile_snapshot"
    if not explicit_configuration:
        name = "resolve_default_agent_profile_snapshot"
    monkeypatch.setattr(
        f"api_service.services.recurring_workflows_service.{name}", resolver
    )
    selection = {"profileId": "team-codex", "providerProfileRef": "codex-openai-oauth"}
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id="codex-openai-oauth",
                runtime_id="codex_cli",
                provider_id="openai",
            )
        )
        await session.flush()
        service = RecurringWorkflowsService(
            session,
            temporal_client_adapter=mock_temporal_adapter,
            artifact_service=SimpleNamespace(),
        )
        with pytest.raises(Exception) as raised:
            await service.create_definition(
                name="Profile schedule",
                description=None,
                enabled=True,
                schedule_type="cron",
                cron="0 6 * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=uuid4(),
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {
                        "targetRuntime": "omnigent",
                        "omnigent": {"capture": {"retentionDays": 5}},
                        "workflow": {
                            "instructions": "Run the selected profile.",
                            "runtime": {
                                "mode": "omnigent",
                                "profileId": "codex-openai-oauth",
                            },
                            "steps": [
                                {
                                    "id": "one",
                                    "instructions": "Run one step.",
                                    "runtime": {
                                        "mode": "omnigent",
                                        **(
                                            {"omnigent": {"capture": step_capture}}
                                            if step_capture
                                            else {}
                                        ),
                                    },
                                }
                            ],
                        },
                    },
                },
                policy=None,
                agent_profile_selection=selection if explicit_configuration else None,
                actor=OperatorAdmission(via="loopback"),
            )
    if step_capture:
        assert "steps[0].runtime.omnigent.capture" in str(raised.value)
        resolver.assert_not_awaited()
    else:
        assert raised.type is Resolved
        assert resolver.await_args.kwargs["authored_capture"] == {"retentionDays": 5}


async def test_create_definition_compiles_a_plan_for_a_default_omnigent_runtime(
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonLadderStudios/MoonMind#3935: an omitted runtime that defaults to
    Omnigent is admitted exactly like an explicit one, so the schedule launches
    the plan-bound realizer instead of the plan-less session supervisor."""

    from moonmind.config.settings import settings

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        "profileId": "omnigent-bootstrap-default",
        "version": 1,
        "digest": "sha256:" + "a" * 64,
        "providerProfileRef": "codex-openai-oauth",
        "executionProfileRef": "omnigent-codex@1",
        "launchPolicyRef": "codex-on-demand@1",
        "agentId": "upstream-codex-agent",
        "document": {
            "model": {"settings": {}},
            "rag": {},
            "capture": {"stream": True},
            "workspace": {"mutation": "allowed"},
        },
    }
    default_resolver = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(
        "api_service.services.recurring_workflows_service.resolve_default_agent_profile_snapshot",
        default_resolver,
    )
    plan_binding = {
        "planRef": "omnigent-execution-plan:sha256:" + "b" * 64,
        "planDigest": "sha256:" + "b" * 64,
        "planArtifactRef": "art_plan",
        "taskInputSnapshotRef": "art_task",
        "taskInputSnapshotDigest": "sha256:" + "c" * 64,
    }
    compile_plan = AsyncMock(
        return_value=_CompiledPlan(
            binding=SimpleNamespace(model_dump=lambda **_kwargs: dict(plan_binding)),
            artifact_refs=("art_profile", "art_skills", "art_plan"),
            resolved_skillset_ref="art_skills",
        )
    )
    monkeypatch.setattr(
        "api_service.services.omnigent_execution_plan_service."
        "compile_and_persist_execution_plan",
        compile_plan,
    )
    monkeypatch.setattr(
        "api_service.services.omnigent_execution_plan_service."
        "persist_json_artifact",
        AsyncMock(return_value=("art_task", "sha256:" + "c" * 64)),
    )

    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id="codex-openai-oauth",
                runtime_id="codex_cli",
                provider_id="openai",
            )
        )
        await session.flush()
        service = RecurringWorkflowsService(
            session,
            temporal_client_adapter=mock_temporal_adapter,
            artifact_service=SimpleNamespace(),
        )
        # The raw target `tools/single_user_journey_checks.py` creates.
        definition = await service.create_definition(
            name="Default runtime schedule",
            description=None,
            enabled=True,
            schedule_type="cron",
            cron="0 6 * * *",
            timezone="UTC",
            scope_type="personal",
            scope_ref=None,
            owner_user_id=None,
            target={
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {
                    "task": {"instructions": "Recurring default-runtime check."},
                    "repository": "MoonLadderStudios/MoonMind",
                    "publishMode": "none",
                },
            },
            policy=None,
            actor=OperatorAdmission(via="loopback"),
        )

    default_resolver.assert_awaited_once()
    assert default_resolver.await_args.kwargs["provider_profile_ref"] is None
    compile_plan.assert_awaited_once()
    initial_parameters = definition.target["initialParameters"]
    assert initial_parameters["targetRuntime"] == "omnigent"
    assert initial_parameters["agentProfileSnapshot"] == snapshot
    assert initial_parameters["omnigentExecutionPlan"] == plan_binding
    assert initial_parameters["publishMode"] == "none"
    scheduled_parameters = mock_temporal_adapter.create_schedule.await_args.kwargs[
        "workflow_input"
    ]["initial_parameters"]
    assert scheduled_parameters["targetRuntime"] == "omnigent"
    assert scheduled_parameters["omnigentExecutionPlan"] == plan_binding


async def test_create_definition_failure_after_admission_leaves_no_definition(
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failed input admission leaves no definition for reconciliation to launch."""

    from moonmind.config.settings import settings

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        "profileId": "omnigent-bootstrap-default",
        "version": 1,
        "digest": "sha256:" + "a" * 64,
        "providerProfileRef": "codex-openai-oauth",
        "executionProfileRef": "omnigent-codex@1",
        "launchPolicyRef": "codex-on-demand@1",
        "agentId": "upstream-codex-agent",
        "document": {
            "model": {"settings": {}},
            "rag": {},
            "capture": {"stream": True},
            "workspace": {"mutation": "allowed"},
        },
    }
    monkeypatch.setattr(
        "api_service.services.recurring_workflows_service.resolve_default_agent_profile_snapshot",
        AsyncMock(return_value=snapshot),
    )
    plan_binding = {
        "planRef": "omnigent-execution-plan:sha256:" + "b" * 64,
        "planDigest": "sha256:" + "b" * 64,
        "planArtifactRef": "art_plan",
        "taskInputSnapshotRef": "art_task",
        "taskInputSnapshotDigest": "sha256:" + "c" * 64,
    }
    monkeypatch.setattr(
        "api_service.services.omnigent_execution_plan_service."
        "compile_and_persist_execution_plan",
        AsyncMock(
            side_effect=RuntimeError("plan compilation unavailable"),
            return_value=_CompiledPlan(
                binding=SimpleNamespace(
                    model_dump=lambda **_kwargs: dict(plan_binding)
                ),
                artifact_refs=("art_profile", "art_skills", "art_plan"),
                resolved_skillset_ref="art_skills",
            )
        ),
    )

    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            session.add(
                ManagedAgentProviderProfile(
                    profile_id="codex-openai-oauth",
                    runtime_id="codex_cli",
                    provider_id="openai",
                )
            )
            await session.commit()

            async def _persist_and_flush(**_kwargs):
                await session.flush()
                return ("art_task", "sha256:" + "c" * 64)

            monkeypatch.setattr(
                "api_service.services.omnigent_execution_plan_service."
                "persist_json_artifact",
                _persist_and_flush,
            )
            service = RecurringWorkflowsService(
                session,
                temporal_client_adapter=mock_temporal_adapter,
                artifact_service=SimpleNamespace(),
            )
            with pytest.raises(RecurringWorkflowValidationError):
                await service.create_definition(
                    name="Default runtime schedule",
                    description=None,
                    enabled=True,
                    schedule_type="cron",
                    cron="0 6 * * *",
                    timezone="UTC",
                    scope_type="personal",
                    scope_ref=None,
                    owner_user_id=None,
                    target={
                        "workflowType": "MoonMind.UserWorkflow",
                        "initialParameters": {
                            "task": {"instructions": "Recurring check."},
                        },
                    },
                    policy=None,
                    actor=OperatorAdmission(via="loopback"),
                )
            await session.rollback()

        async with session_maker() as session:
            stored = (
                await session.execute(select(RecurringWorkflowDefinition))
            ).scalars().all()
    assert stored == []
    mock_temporal_adapter.create_schedule.assert_not_awaited()


async def test_create_definition_leaves_a_default_managed_runtime_plan_free(
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-Omnigent deployment default is not routed through plan admission."""

    from moonmind.config.settings import settings

    monkeypatch.setattr(settings.workflow, "default_runtime", "codex_cli")
    default_resolver = AsyncMock()
    monkeypatch.setattr(
        "api_service.services.recurring_workflows_service.resolve_default_agent_profile_snapshot",
        default_resolver,
    )

    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session, temporal_client_adapter=mock_temporal_adapter
        )
        definition = await service.create_definition(
            name="Managed default schedule",
            description=None,
            enabled=True,
            schedule_type="cron",
            cron="0 6 * * *",
            timezone="UTC",
            scope_type="personal",
            scope_ref=None,
            owner_user_id=None,
            target={
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {"task": {"instructions": "Queue job"}},
            },
            policy=None,
        )

    default_resolver.assert_not_awaited()
    initial_parameters = definition.target["initialParameters"]
    assert "targetRuntime" not in initial_parameters
    assert "omnigentExecutionPlan" not in initial_parameters


class _CompiledPlan(SimpleNamespace):
    """Compiler transport double exposing the production handoff property."""
    envelope = SimpleNamespace(payload=SimpleNamespace(resolvedTools={}))
    step_parameters = None
    execution_parameters = PersistedOmnigentExecutionPlan.execution_parameters


def _mm3935_plan_admission(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Substitute default Agent Profile resolution and plan compilation only."""

    _mock_compiler_dependency_owner(monkeypatch)
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        "profileId": "omnigent-bootstrap-default",
        "version": 1,
        "digest": "sha256:" + "a" * 64,
        "providerProfileRef": "codex-openai-oauth",
        "executionProfileRef": "omnigent-codex@1",
        "launchPolicyRef": "codex-on-demand@1",
        "agentId": "upstream-codex-agent",
        "document": {
            "model": {"settings": {}},
            "capture": {"stream": True},
            "workspace": {"mutation": "allowed"},
        },
    }
    plan_binding = {
        "planRef": "omnigent-execution-plan:sha256:" + "b" * 64,
        "planDigest": "sha256:" + "b" * 64,
        "planArtifactRef": "art_plan",
        "taskInputSnapshotRef": "art_task",
        "taskInputSnapshotDigest": "sha256:" + "c" * 64,
    }
    default_resolver = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(
        "api_service.services.recurring_workflows_service."
        "resolve_default_agent_profile_snapshot",
        default_resolver,
    )
    compile_plan = AsyncMock(
        return_value=_CompiledPlan(
            binding=SimpleNamespace(model_dump=lambda **_kwargs: dict(plan_binding)),
            artifact_refs=("art_profile", "art_skills", "art_plan"),
            resolved_skillset_ref="art_skills",
        )
    )

    async def compile_with_metadata(**kwargs):
        # This shared compiler double promises durable refs to both service
        # and router callers; materialize their metadata in the caller's unit
        # of work instead of depending on a particular database fixture.
        session = kwargs["db_session"]
        for artifact_id in ("art_plan", "art_task", "art_profile", "art_skills"):
            if await session.get(TemporalArtifact, artifact_id) is None:
                session.add(
                    TemporalArtifact(
                        artifact_id=artifact_id,
                        status=TemporalArtifactStatus.COMPLETE,
                        storage_key=f"schedule-fixture/{artifact_id}",
                        created_by_principal=kwargs["principal"],
                    )
                )
        return compile_plan.return_value

    compile_plan.side_effect = compile_with_metadata
    monkeypatch.setattr(
        "api_service.services.omnigent_execution_plan_service."
        "compile_and_persist_execution_plan",
        compile_plan,
    )
    persist_task_input = AsyncMock(return_value=("art_task", "sha256:" + "c" * 64))
    monkeypatch.setattr(
        "api_service.services.omnigent_execution_plan_service." "persist_json_artifact",
        persist_task_input,
    )
    return SimpleNamespace(
        snapshot=snapshot,
        plan_binding=plan_binding,
        default_resolver=default_resolver,
        compile_plan=compile_plan,
        persist_task_input=persist_task_input,
    )


async def _mm3935_plan_less_schedule(
    session: AsyncSession, service: RecurringWorkflowsService
) -> RecurringWorkflowDefinition:
    """A runtime-less schedule saved while the deployment default was managed."""

    session.add(
        ManagedAgentProviderProfile(
            profile_id="codex-openai-oauth",
            runtime_id="codex_cli",
            provider_id="openai",
        )
    )
    await session.flush()
    return await service.create_definition(
        name="Plan-less schedule",
        description=None,
        enabled=True,
        schedule_type="cron",
        cron="0 6 * * *",
        timezone="UTC",
        scope_type="personal",
        scope_ref=None,
        owner_user_id=None,
        target={
            "workflowType": "MoonMind.UserWorkflow",
            "initialParameters": {
                "task": {"instructions": "Recurring default-runtime check."},
                "repository": "MoonLadderStudios/MoonMind",
                "publishMode": "none",
            },
        },
        policy=None,
    )


@pytest.mark.parametrize("selection", ["default", "explicit"])
async def test_update_definition_admits_an_omnigent_edit_through_the_plan_owner(
    selection: str,
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonLadderStudios/MoonMind#3935: a Schedules-page target edit that names
    Omnigent, or omits the runtime under an Omnigent default, compiles the
    plan like creation instead of storing a plan-less supervisor target."""

    from moonmind.config.settings import settings

    admission = _mm3935_plan_admission(monkeypatch)
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session,
            temporal_client_adapter=mock_temporal_adapter,
            artifact_service=SimpleNamespace(),
        )
        definition = await _mm3935_plan_less_schedule(session, service)
        assert "omnigentExecutionPlan" not in definition.target["initialParameters"]
        if selection == "default":
            monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
        edited_parameters = {
            "task": {"instructions": "Edited recurring check."},
            "repository": "MoonLadderStudios/MoonMind",
            "publishMode": "none",
        }
        if selection == "explicit":
            edited_parameters["targetRuntime"] = "omnigent"

        updated = await service.update_definition(
            definition,
            name="Edited schedule",
            target={
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": edited_parameters,
            },
            expected_version=definition.version,
            actor=OperatorAdmission(via="loopback"),
        )

    admission.default_resolver.assert_awaited_once()
    assert admission.default_resolver.await_args.kwargs["consumer_id"] == str(
        updated.id
    )
    admission.compile_plan.assert_awaited_once()
    assert admission.compile_plan.await_args.kwargs["workflow_id"] == (
        f"mm-schedule:{updated.id}"
    )
    initial_parameters = updated.target["initialParameters"]
    assert initial_parameters["targetRuntime"] == "omnigent"
    assert initial_parameters["task"] == {"instructions": "Edited recurring check."}
    assert initial_parameters["agentProfileSnapshot"] == admission.snapshot
    assert initial_parameters["omnigentExecutionPlan"] == admission.plan_binding
    assert updated.target["agentProfileSnapshot"] == admission.snapshot
    assert updated.name == "Edited schedule"
    assert updated.version == 2
    mock_temporal_adapter.update_schedule.assert_awaited_once()
    scheduled_parameters = mock_temporal_adapter.update_schedule.await_args.kwargs[
        "workflow_input"
    ]["initial_parameters"]
    assert scheduled_parameters["targetRuntime"] == "omnigent"
    assert scheduled_parameters["omnigentExecutionPlan"] == admission.plan_binding


async def test_schedule_edits_keep_saved_capture_and_refuse_an_ignored_change(
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saved value that never had an effect cannot block an unrelated edit."""

    admission = _mm3935_plan_admission(monkeypatch)
    actor = OperatorAdmission(via="loopback")

    def target(capture, **admitted):
        return {
            "workflowType": "MoonMind.UserWorkflow",
            "initialParameters": {
                "targetRuntime": "omnigent",
                "task": {"instructions": "Edited recurring check."},
                "omnigent": {"capture": capture},
                **admitted,
            },
        }

    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session,
            temporal_client_adapter=mock_temporal_adapter,
            artifact_service=SimpleNamespace(),
        )
        definition = await _mm3935_plan_less_schedule(session, service)
        saved = {"retentionDays": 5, "artifactClasses": ["events"]}
        definition.target = target(saved)

        await service.update_definition(definition, target=target(saved), actor=actor)
        kept = admission.default_resolver.await_args.kwargs
        assert kept["authored_capture"] == {"retentionDays": 5}
        assert kept["recorded_overrides"] is True

        admitted = {
            key: definition.target["initialParameters"][key]
            for key in ("omnigentExecutionPlan", "agentProfileSnapshot")
        }
        with pytest.raises(RecurringWorkflowValidationError, match="omnigent.capture"):
            await service.update_definition(
                definition, target=target({"retentionDays": 9}, **admitted), actor=actor
            )

        definition.target = target(saved)
        await service.update_definition(
            definition, target=target({"retentionDays": 9}), actor=actor
        )
        changed = admission.default_resolver.await_args.kwargs
        assert changed["authored_capture"] == {"retentionDays": 9}
        assert not changed.get("recorded_overrides")


async def test_update_definition_leaves_a_managed_default_edit_plan_free(
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admission = _mm3935_plan_admission(monkeypatch)
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session, temporal_client_adapter=mock_temporal_adapter
        )
        definition = await _mm3935_plan_less_schedule(session, service)
        updated = await service.update_definition(
            definition,
            target={
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {"task": {"instructions": "Edited job"}},
            },
            actor=OperatorAdmission(via="loopback"),
        )

    admission.default_resolver.assert_not_awaited()
    admission.compile_plan.assert_not_awaited()
    assert updated.target["initialParameters"] == {
        "task": {"instructions": "Edited job"}
    }
    mock_temporal_adapter.update_schedule.assert_awaited_once()


async def test_update_definition_rejects_an_unadmittable_omnigent_edit_unchanged(
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plan that cannot be compiled rejects the edit; it never falls back to
    storing the plan-less target."""

    from moonmind.config.settings import settings

    admission = _mm3935_plan_admission(monkeypatch)
    admission.compile_plan.side_effect = RuntimeError("launch policy unavailable")
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session,
            temporal_client_adapter=mock_temporal_adapter,
            artifact_service=SimpleNamespace(),
        )
        definition = await _mm3935_plan_less_schedule(session, service)
        definition_id = definition.id
        stored_target = dict(definition.target)
        monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")

        with pytest.raises(
            RecurringWorkflowValidationError,
            match="invalid Omnigent schedule authority: launch policy unavailable",
        ):
            await service.update_definition(
                definition,
                name="Rejected edit",
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {"task": {"instructions": "Edited"}},
                },
                actor=OperatorAdmission(via="loopback"),
            )

        mock_temporal_adapter.update_schedule.assert_not_called()
        await session.rollback()
        reloaded = await session.get(
            RecurringWorkflowDefinition, definition_id, populate_existing=True
        )
        assert reloaded.target == stored_target
        assert reloaded.name == "Plan-less schedule"
        assert reloaded.version == 1


@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize("selection", ["default", "explicit"])
async def test_authored_omnigent_snapshot_without_plan_cannot_bypass_admission(
    operation: str,
    selection: str,
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copied legacy snapshot cannot create new supervisor-owned work."""

    from moonmind.config.settings import settings

    admission = _mm3935_plan_admission(monkeypatch)
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session,
            temporal_client_adapter=mock_temporal_adapter,
            artifact_service=SimpleNamespace(),
        )
        definition = await _mm3935_plan_less_schedule(session, service)
        definition_id = definition.id
        stored_target = dict(definition.target)
        mock_temporal_adapter.reset_mock()
        monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
        target = {
            "workflowType": "MoonMind.UserWorkflow",
            "initialParameters": {
                "task": {"instructions": "Copied legacy target"},
                "agentProfileSnapshot": admission.snapshot,
                **({"targetRuntime": "omnigent"} if selection == "explicit" else {}),
            },
        }

        with pytest.raises(
            RecurringWorkflowValidationError,
            match="Agent Profile snapshot without an execution plan",
        ):
            if operation == "create":
                await service.create_definition(
                    name="Copied legacy target",
                    description=None,
                    enabled=True,
                    schedule_type="cron",
                    cron="0 6 * * *",
                    timezone="UTC",
                    scope_type="personal",
                    scope_ref=None,
                    owner_user_id=None,
                    target=target,
                    policy=None,
                    actor=OperatorAdmission(via="loopback"),
                )
            else:
                await service.update_definition(
                    definition,
                    name="Rejected edit",
                    target=target,
                    actor=OperatorAdmission(via="loopback"),
                )

        mock_temporal_adapter.create_schedule.assert_not_awaited()
        mock_temporal_adapter.update_schedule.assert_not_awaited()
        await session.rollback()
        reloaded = await session.get(
            RecurringWorkflowDefinition, definition_id, populate_existing=True
        )
        assert reloaded.target == stored_target
        assert reloaded.name == "Plan-less schedule"
        assert reloaded.version == 1


@pytest.mark.parametrize("tampered", [False, True])
async def test_snapshot_only_schedule_edit_preserves_verified_frozen_authority(
    tampered: bool,
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retained schedule derives its plan from its own admitted snapshot."""

    import copy

    admission = _mm3935_plan_admission(monkeypatch)
    admission.default_resolver.side_effect = AssertionError("must not reselect defaults")
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session,
            temporal_client_adapter=mock_temporal_adapter,
            artifact_service=SimpleNamespace(),
        )
        definition = await _mm3935_plan_less_schedule(session, service)
        definition.target = {
            **definition.target,
            "agentProfileSnapshot": admission.snapshot,
            "initialParameters": {
                **definition.target["initialParameters"],
                "targetRuntime": "omnigent",
                "agentProfileSnapshot": admission.snapshot,
                "model": "retained-model",
                "effort": "max",
            },
        }
        session.add(
            OmnigentAgentProfileUsage(
                consumer_type="schedule",
                consumer_id=str(definition.id),
                profile_id=admission.snapshot["profileId"],
                version=admission.snapshot["version"],
                digest=admission.snapshot["digest"],
                effective_snapshot=admission.snapshot,
            )
        )
        await session.commit()
        stored_target = copy.deepcopy(definition.target)
        target = copy.deepcopy(stored_target)
        target["initialParameters"]["task"]["instructions"] = "Edited saved work"
        if tampered:
            target["initialParameters"]["agentProfileSnapshot"]["providerProfileRef"] = (
                "another-provider"
            )
            with pytest.raises(RecurringWorkflowValidationError, match="snapshot"):
                await service.update_definition(
                    definition, target=target, actor=OperatorAdmission(via="loopback")
                )
            admission.compile_plan.assert_not_awaited()
            assert definition.target == stored_target
            mock_temporal_adapter.update_schedule.assert_not_awaited()
        else:
            updated = await service.update_definition(
                definition, target=target, actor=OperatorAdmission(via="loopback")
            )
            admission.compile_plan.assert_awaited_once()
            compiled = admission.compile_plan.await_args.kwargs
            assert compiled["agent_profile_snapshot"] == admission.snapshot
            assert compiled["initial_parameters"]["model"] == "retained-model"
            assert compiled["initial_parameters"]["effort"] == "max"
            assert compiled["initial_parameters"]["task"]["instructions"] == (
                "Edited saved work"
            )
            assert updated.target["initialParameters"]["omnigentExecutionPlan"] == (
                admission.plan_binding
            )
            mock_temporal_adapter.update_schedule.assert_awaited_once()
        admission.default_resolver.assert_not_awaited()


async def test_refresh_admits_a_stored_plan_less_omnigent_schedule(
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A runtime-less schedule stored before creation compiled plans is moved
    onto the plan owner by the existing deployment refresh pass, so it stops
    starting new plan-less supervisor work."""

    from moonmind.config.settings import settings

    admission = _mm3935_plan_admission(monkeypatch)
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session,
            temporal_client_adapter=mock_temporal_adapter,
            artifact_service=SimpleNamespace(),
        )
        definition = await _mm3935_plan_less_schedule(session, service)
        definition_id = definition.id
        stored = copy.deepcopy(definition.target)
        stored["initialParameters"]["omnigent"] = {
            "capture": {"retentionDays": 900, "snapshots": "yes"}
        }
        definition.target = stored
        await session.commit()

        monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
        mock_temporal_adapter.describe_schedule.side_effect = ScheduleNotFoundError(
            "missing"
        )
        outcome = await service.refresh_managed_bootstrap_schedules()

        assert outcome.failures == ()
        assert outcome.refreshed == 1
        admission.default_resolver.assert_awaited_once()
        # An unattended refresh keeps what it can instead of failing.
        refreshed = admission.default_resolver.await_args.kwargs
        assert refreshed["authored_capture"] == {"retentionDays": 900}
        assert refreshed["recorded_overrides"] is True
        assert admission.default_resolver.await_args.kwargs["user"] is None
        admission.compile_plan.assert_awaited_once()
        assert admission.compile_plan.await_args.kwargs["principal"] == "system"
        reloaded = await session.get(
            RecurringWorkflowDefinition, definition_id, populate_existing=True
        )
        initial_parameters = reloaded.target["initialParameters"]
        assert initial_parameters["targetRuntime"] == "omnigent"
        assert initial_parameters["task"] == {
            "instructions": "Recurring default-runtime check."
        }
        assert initial_parameters["omnigentExecutionPlan"] == admission.plan_binding
        assert reloaded.version == 2
        scheduled_parameters = mock_temporal_adapter.create_schedule.await_args.kwargs[
            "workflow_input"
        ]["initial_parameters"]
        assert scheduled_parameters["omnigentExecutionPlan"] == admission.plan_binding


async def test_refresh_leaves_a_managed_default_plan_less_schedule_alone(
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admission = _mm3935_plan_admission(monkeypatch)
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session, temporal_client_adapter=mock_temporal_adapter
        )
        definition = await _mm3935_plan_less_schedule(session, service)
        await session.commit()
        mock_temporal_adapter.reset_mock()

        outcome = await service.refresh_managed_bootstrap_schedules()

    assert outcome.refreshed == 0
    assert outcome.failures == ()
    admission.compile_plan.assert_not_awaited()
    mock_temporal_adapter.update_schedule.assert_not_called()
    assert "omnigentExecutionPlan" not in definition.target["initialParameters"]


@pytest.mark.parametrize("profile", ["operator", "bootstrap"])
@pytest.mark.parametrize("verified", [True, False])
async def test_refresh_admits_a_stored_snapshot_only_omnigent_schedule(
    profile: str,
    verified: bool,
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonLadderStudios/MoonMind#3935: a schedule stored with an Agent Profile
    snapshot but no execution plan is compiled from its own verified frozen
    authority by the deployment refresh, instead of starting new plan-less
    supervisor work until an operator edits it. A copied snapshot without
    matching durable usage stays rejected and is reported."""

    import copy

    admission = _mm3935_plan_admission(monkeypatch)
    admission.default_resolver.side_effect = AssertionError("must not reselect defaults")
    snapshot = dict(admission.snapshot)
    if profile == "operator":
        snapshot["profileId"] = "operator-profile"
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session,
            temporal_client_adapter=mock_temporal_adapter,
            artifact_service=SimpleNamespace(),
        )
        definition = await _mm3935_plan_less_schedule(session, service)
        definition_id = definition.id
        definition.target = {
            **definition.target,
            "agentProfileSnapshot": snapshot,
            "initialParameters": {
                **definition.target["initialParameters"],
                "targetRuntime": "omnigent",
                "agentProfileSnapshot": snapshot,
                "model": "retained-model",
                "effort": "max",
            },
        }
        if profile == "bootstrap":
            session.add(
                OmnigentAgentProfile(
                    profile_id=snapshot["profileId"],
                    display_name="Codex via Omnigent",
                    visibility="workspace",
                    state="active",
                    active_version=snapshot["version"],
                    default_for_runtime=True,
                )
            )
            session.add(
                OmnigentAgentProfileVersion(
                    profile_id=snapshot["profileId"],
                    version=snapshot["version"],
                    digest=snapshot["digest"],
                    document={},
                    validation_result={"ready": True},
                )
            )
        if verified:
            session.add(
                OmnigentAgentProfileUsage(
                    consumer_type="schedule",
                    consumer_id=str(definition_id),
                    profile_id=snapshot["profileId"],
                    version=snapshot["version"],
                    digest=snapshot["digest"],
                    effective_snapshot=snapshot,
                )
            )
        await session.commit()
        stored_target = copy.deepcopy(definition.target)
        mock_temporal_adapter.reset_mock()
        mock_temporal_adapter.describe_schedule.side_effect = ScheduleNotFoundError(
            "missing"
        )

        outcome = await service.refresh_managed_bootstrap_schedules()

        reloaded = await session.get(
            RecurringWorkflowDefinition, definition_id, populate_existing=True
        )
        if not verified:
            assert outcome.refreshed == 0
            [failure] = outcome.failures
            assert str(definition_id) in failure
            assert "snapshot without an execution plan" in failure
            admission.compile_plan.assert_not_awaited()
            mock_temporal_adapter.create_schedule.assert_not_awaited()
            mock_temporal_adapter.update_schedule.assert_not_awaited()
            assert reloaded.target == stored_target
            assert reloaded.version == 1
            return

        assert outcome.failures == ()
        assert outcome.refreshed == 1
        admission.default_resolver.assert_not_awaited()
        admission.compile_plan.assert_awaited_once()
        compiled = admission.compile_plan.await_args.kwargs
        assert compiled["workflow_id"] == f"mm-schedule:{definition_id}"
        assert compiled["agent_profile_snapshot"] == snapshot
        assert compiled["initial_parameters"]["model"] == "retained-model"
        assert compiled["initial_parameters"]["effort"] == "max"
        initial_parameters = reloaded.target["initialParameters"]
        assert initial_parameters["omnigentExecutionPlan"] == admission.plan_binding
        assert initial_parameters["agentProfileSnapshot"] == snapshot
        assert initial_parameters["task"] == {
            "instructions": "Recurring default-runtime check."
        }
        assert reloaded.version == 2
        scheduled_parameters = mock_temporal_adapter.create_schedule.await_args.kwargs[
            "workflow_input"
        ]["initial_parameters"]
        assert scheduled_parameters["omnigentExecutionPlan"] == admission.plan_binding


@pytest.mark.parametrize("stored", [{}, "", []])
async def test_refresh_rejects_a_present_but_empty_stored_snapshot(
    stored: object,
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonLadderStudios/MoonMind#3935: a stored snapshot that is present but
    empty is invalid authority, not an absent one. The deployment refresh
    rejects it instead of replacing it with present-day defaults."""

    import copy

    admission = _mm3935_plan_admission(monkeypatch)
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session,
            temporal_client_adapter=mock_temporal_adapter,
            artifact_service=SimpleNamespace(),
        )
        definition = await _mm3935_plan_less_schedule(session, service)
        definition_id = definition.id
        definition.target = {
            **definition.target,
            "initialParameters": {
                **definition.target["initialParameters"],
                "targetRuntime": "omnigent",
                "agentProfileSnapshot": stored,
            },
        }
        await session.commit()
        stored_target = copy.deepcopy(definition.target)
        mock_temporal_adapter.reset_mock()

        outcome = await service.refresh_managed_bootstrap_schedules()

        reloaded = await session.get(
            RecurringWorkflowDefinition, definition_id, populate_existing=True
        )
        assert outcome.refreshed == 0
        [failure] = outcome.failures
        assert str(definition_id) in failure
        assert "snapshot without an execution plan" in failure
        admission.default_resolver.assert_not_awaited()
        admission.compile_plan.assert_not_awaited()
        mock_temporal_adapter.update_schedule.assert_not_awaited()
        assert reloaded.target == stored_target
        assert reloaded.version == 1


async def test_run_executions_report_recorded_lifecycle_and_outcome(
    tmp_path: Path,
) -> None:
    """Schedule runs read the execution they dispatched, including executions
    that have not started real work yet; unknown workflows are omitted."""

    started_at = datetime(2026, 6, 24, 2, 0, 2, tzinfo=UTC)
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            for workflow_id, state, started, memo in (
                (
                    "wf-handed-off",
                    MoonMindWorkflowState.COMPLETED,
                    started_at,
                    {
                        "objectiveOutcome": "succeeded",
                        "completionDisposition": "gated_continuation",
                    },
                ),
                (
                    "wf-blocked",
                    MoonMindWorkflowState.COMPLETED,
                    started_at,
                    {"objectiveOutcome": "verification_blocked"},
                ),
                ("wf-waiting", MoonMindWorkflowState.AWAITING_SLOT, None, {}),
            ):
                session.add(
                    TemporalExecutionRecord(
                        workflow_id=workflow_id,
                        run_id=f"{workflow_id}-run",
                        namespace="default",
                        workflow_type=TemporalWorkflowType.USER_WORKFLOW,
                        state=state,
                        entry="user_workflow",
                        memo=memo,
                        started_at=started,
                    )
                )
            await session.commit()

            executions = await RecurringWorkflowsService(
                session
            ).run_executions_by_workflow_id(
                ["wf-handed-off", "wf-blocked", "wf-waiting", "wf-unknown"]
            )

    assert set(executions) == {"wf-handed-off", "wf-blocked", "wf-waiting"}
    handed_off = executions["wf-handed-off"]
    assert handed_off.started_at is not None
    assert handed_off.started_at.replace(tzinfo=UTC) == started_at
    assert handed_off.state == "completed"
    assert handed_off.completion_disposition == "gated_continuation"
    assert executions["wf-blocked"].objective_outcome == "verification_blocked"
    assert executions["wf-blocked"].completion_disposition is None
    waiting = executions["wf-waiting"]
    assert waiting.state == "awaiting_slot"
    assert waiting.started_at is None
    assert waiting.objective_outcome is None


@pytest.mark.parametrize(
    ("state", "memo", "final_outcome", "expected"),
    [
        ("completed", {"objectiveOutcome": "active"}, "failed", "failed"),
        ("completed", {}, "idle", "idle"),
        (
            "completed",
            {"objectiveOutcome": "invalid"},
            "verification_blocked",
            "verification_blocked",
        ),
        ("completed", {"objectiveOutcome": "succeeded"}, "failed", "succeeded"),
        ("executing", {"objectiveOutcome": "active"}, "failed", "active"),
        ("completed", {"objectiveOutcome": "active"}, "active", "active"),
    ],
)
async def test_run_executions_recover_stale_terminal_outcome(
    tmp_path: Path,
    state: str,
    memo: dict,
    final_outcome: str,
    expected: str,
) -> None:
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        record = TemporalExecutionRecord(
            workflow_id="wf-terminal-summary",
            run_id="wf-terminal-summary-run",
            namespace="default",
            workflow_type=TemporalWorkflowType.USER_WORKFLOW,
            state=MoonMindWorkflowState(state),
            entry="user_workflow",
            memo=memo,
            finish_summary_json={"publishContext": {"objectiveOutcome": final_outcome}},
        )
        session.add(record)
        await session.commit()

        executions = await RecurringWorkflowsService(
            session
        ).run_executions_by_workflow_id([record.workflow_id])

        assert executions[record.workflow_id].state == state
        assert executions[record.workflow_id].objective_outcome == expected
        assert record.memo == memo


async def test_create_definition_normalizes_snake_case_target_aliases(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = RecurringWorkflowsService(
                session,
                temporal_client_adapter=mock_temporal_adapter,
                artifact_service=SimpleNamespace(
                    read=AsyncMock(return_value=(SimpleNamespace(), b"{}"))
                ),
            )
            definition = await service.create_definition(
                name="Daily Demo",
                description="Nightly schedule",
                enabled=True,
                schedule_type="cron",
                cron="0 6 * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=uuid4(),
                target={
                    "workflow_type": "MoonMind.UserWorkflow",
                    "initial_parameters": {
                        "task": {
                            "instructions": "Queue job",
                        },
                    },
                    "input_artifact_ref": "artifact://input/1",
                    "plan_artifact_ref": "artifact://plan/1",
                    "failure_policy": "fail_fast",
                },
                policy={},
            )

            assert definition.target["workflowType"] == "MoonMind.UserWorkflow"
            assert definition.target["initialParameters"]["task"][
                "instructions"
            ] == "Queue job"
            assert definition.target["inputArtifactRef"] == "artifact://input/1"
            assert definition.target["planArtifactRef"] == "artifact://plan/1"
            assert definition.target["failurePolicy"] == "fail_fast"
            assert "workflow_type" not in definition.target
            assert "initial_parameters" not in definition.target
            assert "input_artifact_ref" not in definition.target
            call_kwargs = mock_temporal_adapter.create_schedule.call_args.kwargs
            assert call_kwargs["workflow_input"]["input_artifact_ref"] == (
                "artifact://input/1"
            )
            assert call_kwargs["workflow_input"]["plan_artifact_ref"] == (
                "artifact://plan/1"
            )
            assert call_kwargs["workflow_input"]["failure_policy"] == "fail_fast"

async def test_create_definition_rejects_invalid_policy(tmp_path: Path, mock_temporal_adapter) -> None:
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = RecurringWorkflowsService(session, temporal_client_adapter=mock_temporal_adapter)
            with pytest.raises(RecurringWorkflowValidationError):
                await service.create_definition(
                    name="Invalid Policy",
                    description=None,
                    enabled=True,
                    schedule_type="cron",
                    cron="0 6 * * *",
                    timezone="UTC",
                    scope_type="personal",
                    scope_ref=None,
                    owner_user_id=uuid4(),
                    target={
                        "workflowType": "MoonMind.UserWorkflow",
                        "initialParameters": {
                            "repository": "MoonLadderStudios/MoonMind",
                            "targetRuntime": "codex",
                            "task": {
                                "instructions": "Queue job",
                                "publish": {"mode": "none"},
                                "skill": {"id": "auto", "args": {}},
                            },
                        },
                    },
                    policy={"catchup": {"mode": "invalid"}},
                )

async def test_target_workflow_type_housekeeping_is_rejected(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = RecurringWorkflowsService(session, temporal_client_adapter=mock_temporal_adapter)
            with pytest.raises(RecurringWorkflowValidationError):
                await service.create_definition(
                    name="Housekeeping",
                    description=None,
                    enabled=True,
                    schedule_type="cron",
                    cron="* * * * *",
                    timezone="UTC",
                    scope_type="personal",
                    scope_ref=None,
                    owner_user_id=uuid4(),
                    target={
                        "workflowType": "MoonMind.Housekeeping",
                        "initialParameters": {"action": "prune_artifacts"},
                    },
                    policy={},
                )

async def test_update_definition_updates_temporal_schedule(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            definition = await service.create_definition(
                name="Daily Demo",
                description="Nightly schedule",
                enabled=True,
                schedule_type="cron",
                cron="0 6 * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=uuid4(),
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {
                        "task": {
                            "instructions": "Queue job",
                        },
                    },
                },
                policy={},
            )

            mock_temporal_adapter.create_schedule.assert_called_once()
            mock_temporal_adapter.update_schedule.assert_not_called()

            # Now update the definition
            updated = await service.update_definition(
                definition,
                name="Updated Name",
                enabled=False,
                cron="0 12 * * *",
            )

            assert updated.name == "Updated Name"
            assert updated.enabled is False
            assert updated.cron == "0 12 * * *"
            
            mock_temporal_adapter.pause_schedule.assert_called_once_with(definition_id=definition.id)
            mock_temporal_adapter.update_schedule.assert_called_once()
            call_kwargs = mock_temporal_adapter.update_schedule.call_args.kwargs
            assert call_kwargs["definition_id"] == definition.id
            assert call_kwargs["cron_expression"] == "0 12 * * *"
            assert call_kwargs["enabled"] is False
            assert "workflow_type" not in call_kwargs
            assert "workflow_input" not in call_kwargs
            assert definition.target["initialParameters"]["task"]["instructions"] == "Queue job"

async def test_create_manual_run_triggers_temporal_schedule(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            definition = await service.create_definition(
                name="Daily Demo",
                description="Nightly schedule",
                enabled=True,
                schedule_type="cron",
                cron="0 6 * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=uuid4(),
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {
                        "task": {
                            "instructions": "Queue job",
                        },
                    },
                },
                policy={},
            )
            workflow_type, workflow_input = service._workflow_bundle_for_definition(
                definition
            )
            from moonmind.workflows.temporal.client import _build_typed_search_attributes
            created_metadata = mock_temporal_adapter.create_schedule.await_args.kwargs
            triggered_at = datetime.now(UTC)
            mock_temporal_adapter.describe_schedule.return_value = SimpleNamespace(
                schedule=SimpleNamespace(
                    action=SimpleNamespace(
                        workflow=workflow_type,
                        id=make_scheduled_workflow_id_base(definition.id),
                        args=[workflow_input],
                        task_queue="mm.workflow.user.v2.publication-v1",
                        memo=created_metadata["memo"],
                        typed_search_attributes=_build_typed_search_attributes(
                            {key: [value] for key, value in created_metadata["search_attributes"].items()}
                        ),
                    )
                )
            )
            mock_temporal_adapter.trigger_schedule.return_value = ScheduleTriggerResult(
                scheduled_at=triggered_at,
                started_at=triggered_at,
                workflow_id="workflow-from-trigger",
                run_id="run-from-trigger",
                disposition="started",
            )

            run = await service.create_manual_run(definition)

            mock_temporal_adapter.trigger_schedule.assert_called_once_with(
                definition_id=definition.id,
                request_id=str(run.id),
                scheduled_at=run.scheduled_for,
            )
            assert run.outcome == RecurringWorkflowRunOutcome.ENQUEUED
            assert run.scheduled_for.replace(tzinfo=UTC) >= triggered_at
            assert run.temporal_workflow_id == "workflow-from-trigger"
            assert run.temporal_run_id == "run-from-trigger"
            assert run.message == "Execution started."
            assert definition.last_scheduled_for == run.scheduled_for
            assert definition.last_dispatch_status == "enqueued"
            mock_temporal_adapter.update_schedule.assert_not_called()

async def test_create_manual_run_repairs_legacy_task_queue_before_trigger(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            definition = await service.create_definition(
                name="Daily Demo",
                description="Nightly schedule",
                enabled=True,
                schedule_type="cron",
                cron="0 6 * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=uuid4(),
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {
                        "task": {
                            "instructions": "Queue job",
                        },
                    },
                },
                policy={},
            )
            workflow_type, workflow_input = service._workflow_bundle_for_definition(
                definition
            )
            mock_temporal_adapter.update_schedule.reset_mock()
            mock_temporal_adapter.describe_schedule.return_value = SimpleNamespace(
                schedule=SimpleNamespace(
                    action=SimpleNamespace(
                        workflow=workflow_type,
                        args=[workflow_input],
                        task_queue="mm.workflow",
                    )
                )
            )

            run = await service.create_manual_run(definition)

            mock_temporal_adapter.update_schedule.assert_called_once()
            call_kwargs = mock_temporal_adapter.update_schedule.call_args.kwargs
            assert call_kwargs["definition_id"] == definition.id
            assert call_kwargs["workflow_type"] == workflow_type
            assert call_kwargs["workflow_input"] == workflow_input
            mock_temporal_adapter.trigger_schedule.assert_called_once_with(
                definition_id=definition.id,
                request_id=str(run.id),
                scheduled_at=run.scheduled_for,
            )

async def test_create_manual_run_adopts_observe_evidence_when_trigger_ack_lost(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    """A lost trigger acknowledgement adopts read-only evidence immediately.

    The trigger itself is never resubmitted: one safe observe for the exact
    recorded identity is enough to move an accepted-but-unacknowledged
    request to enqueued without waiting for the background sweep.
    """
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            definition = await service.create_definition(
                name="Ack lost",
                description="",
                enabled=True,
                schedule_type="cron",
                cron="0 6 * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=uuid4(),
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {"task": {"instructions": "Work"}},
                },
                policy={},
            )
            service._ensure_schedule_action_current = AsyncMock()
            mock_temporal_adapter.trigger_schedule.side_effect = ConnectionError(
                "accepted, response lost"
            )
            mock_temporal_adapter.observe_schedule_trigger = AsyncMock(
                return_value=ScheduleTriggerResult(
                    workflow_id="started-workflow",
                    run_id="exact-run",
                    disposition="started",
                )
            )

            run = await service.create_manual_run(definition)

            assert run.outcome == RecurringWorkflowRunOutcome.ENQUEUED
            assert run.temporal_workflow_id == "started-workflow"
            assert run.temporal_run_id == "exact-run"
            assert run.message == "Execution started."
            mock_temporal_adapter.trigger_schedule.assert_awaited_once()
            mock_temporal_adapter.observe_schedule_trigger.assert_awaited_once()

async def test_delete_definition_deletes_temporal_schedule_and_db_row(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            definition = await service.create_definition(
                name="Daily Demo",
                description="Nightly schedule",
                enabled=True,
                schedule_type="cron",
                cron="0 6 * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=uuid4(),
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {
                        "task": {
                            "instructions": "Queue job",
                        },
                    },
                },
                policy={},
            )

            await service.delete_definition(definition)

            mock_temporal_adapter.delete_schedule.assert_called_once_with(
                definition_id=definition.id
            )
            result = await session.execute(
                select(RecurringWorkflowDefinition).where(
                    RecurringWorkflowDefinition.id == definition.id
                )
            )
            assert result.scalars().first() is None

async def test_delete_definition_removes_db_row_when_temporal_schedule_is_missing(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            definition = await service.create_definition(
                name="Daily Demo",
                description="Nightly schedule",
                enabled=True,
                schedule_type="cron",
                cron="0 6 * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=uuid4(),
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {
                        "task": {
                            "instructions": "Queue job",
                        },
                    },
                },
                policy={},
            )
            mock_temporal_adapter.delete_schedule.side_effect = ScheduleNotFoundError(
                "missing"
            )

            await service.delete_definition(definition)

            result = await session.execute(
                select(RecurringWorkflowDefinition).where(
                    RecurringWorkflowDefinition.id == definition.id
                )
            )
            assert result.scalars().first() is None

async def test_runtime_summary_uses_temporal_future_and_recent_actions(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            definition = await service.create_definition(
                name="Daily Demo",
                description="Nightly schedule",
                enabled=True,
                schedule_type="cron",
                cron="0 6 * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=uuid4(),
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {
                        "task": {
                            "instructions": "Queue job",
                        },
                    },
                },
                policy={},
            )
            next_run = datetime(2026, 6, 24, 13, tzinfo=UTC)
            scheduled_for = datetime(2026, 6, 23, 13, tzinfo=UTC)
            mock_temporal_adapter.describe_schedule.return_value = SimpleNamespace(
                schedule=SimpleNamespace(state=SimpleNamespace(paused=False)),
                info=SimpleNamespace(
                    next_action_times=[next_run],
                    recent_actions=[
                        SimpleNamespace(
                            scheduled_at=scheduled_for,
                            started_at=scheduled_for,
                            action=SimpleNamespace(
                                workflow="MoonMind.UserWorkflow",
                                args=[],
                            ),
                        )
                    ],
                ),
            )

            summary = await service.runtime_summary_for_definition(definition)

            assert summary == RecurringScheduleRuntimeSummary(
                next_run_at=next_run,
                last_scheduled_for=scheduled_for,
                last_dispatch_status=RecurringWorkflowRunOutcome.ENQUEUED.value,
                last_dispatch_error=None,
            )

async def test_reconcile_repairs_existing_schedule_action_payload(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            definition = await service.create_definition(
                name="Daily Demo",
                description="Nightly schedule",
                enabled=True,
                schedule_type="cron",
                cron="0 6 * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=uuid4(),
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {
                        "task": {
                            "instructions": "Queue job",
                        },
                    },
                },
                policy={},
            )
            mock_temporal_adapter.create_schedule.reset_mock()
            mock_temporal_adapter.update_schedule.reset_mock()
            mock_temporal_adapter.describe_schedule.return_value = SimpleNamespace(
                schedule=SimpleNamespace(
                    spec=SimpleNamespace(
                        cron_expressions=["0 6 * * *"],
                        time_zone_name="UTC",
                        jitter=timedelta(seconds=0),
                    ),
                    policy=SimpleNamespace(
                        overlap=SimpleNamespace(name="SKIP"),
                        catchup_window=timedelta(minutes=15),
                    ),
                    state=SimpleNamespace(paused=False, note="Daily Demo"),
                )
            )

            reconciled = await service.reconcile_schedules()

            assert reconciled == 1
            mock_temporal_adapter.update_schedule.assert_called_once()
            call_kwargs = mock_temporal_adapter.update_schedule.call_args.kwargs
            assert call_kwargs["definition_id"] == definition.id
            assert call_kwargs["cron_expression"] is None
            assert call_kwargs["workflow_type"] == "MoonMind.UserWorkflow"
            assert call_kwargs["workflow_input"]["workflow_type"] == (
                "MoonMind.UserWorkflow"
            )
            assert "workflowType" not in call_kwargs["workflow_input"]


async def test_update_definition_cannot_replace_recorded_omnigent_plan(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    plan = {
        "planRef": "omnigent-execution-plan:sha256:" + "1" * 64,
        "planDigest": "sha256:" + "1" * 64,
        "planArtifactRef": "art_plan",
        "taskInputSnapshotRef": "art_task",
        "taskInputSnapshotDigest": "sha256:" + "2" * 64,
    }
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session, temporal_client_adapter=mock_temporal_adapter
        )
        definition = await service.create_definition(
            name="Immutable Omnigent schedule",
            description=None,
            enabled=True,
            schedule_type="cron",
            cron="0 6 * * *",
            timezone="UTC",
            scope_type="personal",
            scope_ref=None,
            owner_user_id=uuid4(),
            target={
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {
                    "targetRuntime": "omnigent",
                    "omnigentExecutionPlan": plan,
                },
            },
            policy={},
        )

        with pytest.raises(
            RecurringWorkflowValidationError, match="replacement plan"
        ):
            await service.update_definition(
                definition,
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {"targetRuntime": "omnigent"},
                },
            )


async def _admitted_omnigent_schedule(
    session: AsyncSession, service: RecurringWorkflowsService
) -> RecurringWorkflowDefinition:
    """A schedule admitted onto an Omnigent plan under an Omnigent default."""

    session.add(
        ManagedAgentProviderProfile(
            profile_id="codex-openai-oauth",
            runtime_id="codex_cli",
            provider_id="openai",
        )
    )
    await session.flush()
    definition = await service.create_definition(
        name="Admitted Omnigent schedule",
        description=None,
        enabled=True,
        schedule_type="cron",
        cron="0 6 * * *",
        timezone="UTC",
        scope_type="personal",
        scope_ref=None,
        owner_user_id=None,
        target={
            "workflowType": "MoonMind.UserWorkflow",
            "initialParameters": {"task": {"instructions": "Nightly check."}},
        },
        policy=None,
        actor=OperatorAdmission(via="loopback"),
    )
    assert definition.target["initialParameters"]["omnigentExecutionPlan"]
    return definition


async def test_update_definition_replaces_the_plan_for_a_new_provider_profile(
    tmp_path: Path, mock_temporal_adapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A schedule edit that selects another account is a new admission: the
    recorded plan and Agent Profile snapshot belong to the previous account."""

    from moonmind.config.settings import settings
    from moonmind.workflows.recurring.agent_selection import (
        replace_schedule_agent_selection,
    )

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    admission = _mm3935_plan_admission(monkeypatch)
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session,
            temporal_client_adapter=mock_temporal_adapter,
            artifact_service=SimpleNamespace(),
        )
        session.add(
            ManagedAgentProviderProfile(
                profile_id="codex-second-account",
                runtime_id="codex_cli",
                provider_id="openai",
            )
        )
        definition = await _admitted_omnigent_schedule(session, service)
        session.add(
            OmnigentAgentProfileUsage(
                consumer_type="schedule",
                consumer_id=str(definition.id),
                profile_id=admission.snapshot["profileId"],
                version=admission.snapshot["version"],
                digest=admission.snapshot["digest"],
                effective_snapshot=admission.snapshot,
            )
        )
        await session.commit()
        next_snapshot = {
            **admission.snapshot,
            "providerProfileRef": "codex-second-account",
        }
        admission.default_resolver.reset_mock()
        admission.default_resolver.return_value = next_snapshot
        admission.compile_plan.reset_mock()
        target = replace_schedule_agent_selection(
            definition.target, {"profileId": "codex-second-account"}
        )
        target["initialParameters"]["targetRuntime"] = "omnigent"

        updated = await service.update_definition(
            definition,
            target=target,
            expected_version=definition.version,
            actor=OperatorAdmission(via="loopback"),
            replace_agent_selection=True,
        )

    resolved = admission.default_resolver.await_args.kwargs
    assert resolved["provider_profile_ref"] == "codex-second-account"
    # The definition's usage moves with it instead of conflicting.
    assert resolved["replace_existing_usage"] is True
    admission.compile_plan.assert_awaited_once()
    assert admission.compile_plan.await_args.kwargs["agent_profile_snapshot"] == (
        next_snapshot
    )
    parameters = updated.target["initialParameters"]
    assert parameters["agentProfileSnapshot"] == next_snapshot
    assert parameters["profileId"] == "codex-second-account"
    assert parameters["omnigentExecutionPlan"] == admission.plan_binding
    assert updated.target["agentProfileSnapshot"] == next_snapshot
    scheduled = mock_temporal_adapter.update_schedule.await_args.kwargs[
        "workflow_input"
    ]["initial_parameters"]
    assert scheduled["agentProfileSnapshot"] == next_snapshot


async def test_update_definition_refuses_a_plan_with_a_replaced_agent_selection(
    tmp_path: Path, mock_temporal_adapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    from moonmind.config.settings import settings

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    _mm3935_plan_admission(monkeypatch)
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session,
            temporal_client_adapter=mock_temporal_adapter,
            artifact_service=SimpleNamespace(),
        )
        definition = await _admitted_omnigent_schedule(session, service)

        with pytest.raises(
            RecurringWorkflowValidationError, match="cannot carry an execution plan"
        ):
            await service.update_definition(
                definition,
                target=definition.target,
                actor=OperatorAdmission(via="loopback"),
                replace_agent_selection=True,
            )


async def test_managed_refresh_recompiles_recorded_omnigent_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = RecurringWorkflowsService(AsyncMock(spec=AsyncSession))
    definition = SimpleNamespace(
        target={
            "initialParameters": {
                "omnigentExecutionPlan": {
                    "planRef": "omnigent-execution-plan:sha256:" + "3" * 64
                }
            }
        }
    )
    refresh = AsyncMock(return_value=True)
    monkeypatch.setattr(
        service,
        "_refresh_omnigent_execution_plan_target",
        refresh,
    )

    assert await service._refresh_managed_bootstrap_target(definition) is True
    refresh.assert_awaited_once()


async def test_managed_bootstrap_policy_cutover_refreshes_schedule_action(
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admission = _mm3935_plan_admission(monkeypatch)
    old_digest = "sha256:" + "3" * 64
    new_digest = "sha256:" + "4" * 64
    old_snapshot = {
        "profileId": "omnigent-bootstrap-default",
        "version": 2,
        "digest": old_digest,
        "providerProfileRef": "codex_openai_oauth",
        "executionProfileRef": "omnigent-codex@1",
        "launchPolicyRef": "codex-on-demand@3",
        "agentId": "upstream-codex-agent",
        "document": {"model": {}, "capture": {}, "rag": {}, "publish": {}},
    }
    new_snapshot = {
        **old_snapshot,
        "version": 3,
        "digest": new_digest,
        "launchPolicyRef": "codex-on-demand@4",
    }
    refresh_calls: list[dict[str, object]] = []

    async def refresh_snapshot(
        session,
        *,
        parameters,
        consumer_type,
        consumer_id,
        user,
        replace_existing_usage,
        persist_usage=True,
    ):
        refresh_calls.append(
            {
                "consumerType": consumer_type,
                "consumerId": consumer_id,
                "replaceExistingUsage": replace_existing_usage,
                "persistUsage": persist_usage,
            }
        )
        if persist_usage:
            # The real resolver replaces the schedule's durable usage row.
            usage = await session.scalar(
                select(OmnigentAgentProfileUsage).where(
                    OmnigentAgentProfileUsage.consumer_id == consumer_id
                )
            )
            usage.version = new_snapshot["version"]
            usage.digest = new_snapshot["digest"]
            usage.effective_snapshot = new_snapshot
        return {
            **dict(parameters),
            "agentProfile": {
                "profileId": "omnigent-bootstrap-default",
                "version": 3,
                "digest": new_digest,
            },
            "agentProfileSnapshot": new_snapshot,
            "omnigent": {
                "executionTargetRef": "omnigent-codex@1",
                "launchPolicyRef": "codex-on-demand@4",
            },
        }

    monkeypatch.setattr(
        "api_service.services.recurring_workflows_service."
        "refresh_managed_bootstrap_snapshot",
        refresh_snapshot,
    )

    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session,
            temporal_client_adapter=mock_temporal_adapter,
            artifact_service=SimpleNamespace(),
        )
        # Seed a retained snapshot-only definition directly: current authoring
        # no longer admits this historical shape without an execution plan.
        definition_id = uuid4()
        definition = RecurringWorkflowDefinition(
            id=definition_id,
            temporal_schedule_id=f"mm-schedule:{definition_id}",
            version=1,
            name="Daily Dependabot Resolver",
            description=None,
            enabled=True,
            schedule_type="cron",
            cron="0 13 * * *",
            timezone="UTC",
            scope_type="personal",
            scope_ref=None,
            owner_user_id=uuid4(),
            target={
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {
                    "targetRuntime": "omnigent",
                    "agentProfile": {
                        "profileId": "omnigent-bootstrap-default",
                        "version": 2,
                        "digest": old_digest,
                    },
                    "agentProfileSnapshot": old_snapshot,
                    "omnigent": {
                        "executionTargetRef": "omnigent-codex@1",
                        "launchPolicyRef": "codex-on-demand@3",
                    },
                },
                "agentProfile": {
                    "profileId": "omnigent-bootstrap-default",
                    "version": 2,
                    "digest": old_digest,
                },
                "agentProfileSnapshot": old_snapshot,
            },
            policy={},
        )
        session.add(definition)
        session.add(
            ManagedAgentProviderProfile(
                profile_id="codex_openai_oauth",
                runtime_id="codex_cli",
                provider_id="openai",
            )
        )
        session.add(
            OmnigentAgentProfileUsage(
                consumer_type="schedule",
                consumer_id=str(definition_id),
                profile_id=old_snapshot["profileId"],
                version=old_snapshot["version"],
                digest=old_snapshot["digest"],
                effective_snapshot=old_snapshot,
            )
        )
        session.add(
            OmnigentAgentProfile(
                profile_id="omnigent-bootstrap-default",
                display_name="Codex via Omnigent",
                visibility="workspace",
                state="active",
                active_version=3,
                default_for_runtime=True,
            )
        )
        session.add(
            OmnigentAgentProfileVersion(
                profile_id="omnigent-bootstrap-default",
                version=3,
                digest=new_digest,
                document={
                    "execution": {
                        "allowedLaunchPolicyRefs": ["codex-on-demand@4"],
                    }
                },
                validation_result={"ready": True},
            )
        )
        binding = OmnigentOAuthHostBindingRecord(
            binding_ref="codex-openai-oauth-host",
            provider_profile_id="codex_openai_oauth",
            endpoint_ref="default",
            harness="codex-native",
            credential_mount_template_json={
                "authVolumeRef": {
                    "providerProfileId": "codex_openai_oauth",
                    "runtimeId": "codex_cli",
                    "providerId": "openai",
                    "volumeRef": "codex_auth_volume",
                    "credentialGeneration": 1,
                    "ownerUserId": "user-1",
                },
                "targetPath": "/home/app/.codex",
                "accessMode": "read_write",
                "runtimeUid": 1000,
                "runtimeGid": 1000,
            },
            launch_policy_ref="codex-on-demand@3",
        )
        session.add(binding)
        await session.commit()

        old_workflow_type, old_workflow_input = (
            service._workflow_bundle_for_definition(definition)
        )
        mock_temporal_adapter.create_schedule.reset_mock()
        mock_temporal_adapter.update_schedule.reset_mock()
        mock_temporal_adapter.describe_schedule.return_value = SimpleNamespace(
            schedule=SimpleNamespace(
                action=SimpleNamespace(
                    workflow=old_workflow_type,
                    id=make_scheduled_workflow_id_base(definition.id),
                    args=[old_workflow_input],
                    task_queue="mm.workflow.user.v2",
                )
            )
        )

        assert (await service.refresh_managed_bootstrap_schedules()).refreshed == 0
        mock_temporal_adapter.update_schedule.assert_not_called()
        assert refresh_calls == []
        admission.compile_plan.assert_not_awaited()

        binding.launch_policy_ref = "codex-on-demand@4"
        await session.commit()

        async def usage_snapshot() -> dict[str, object]:
            usage = await session.scalar(
                select(OmnigentAgentProfileUsage)
                .where(OmnigentAgentProfileUsage.consumer_id == str(definition_id))
                .execution_options(populate_existing=True)
            )
            return usage.effective_snapshot

        # Failed compilation leaves usage and desired definition unchanged.
        async def flush_then_fail(**_kwargs):
            await session.flush()
            raise RuntimeError("plan compilation unavailable")

        admission.compile_plan.side_effect = flush_then_fail
        failed = await service.refresh_managed_bootstrap_schedules()
        assert failed.refreshed == 0
        [failure] = failed.failures
        assert "plan compilation unavailable" in failure
        await session.refresh(definition)
        assert definition.version == 1
        assert definition.target["agentProfileSnapshot"] == old_snapshot
        assert await usage_snapshot() == old_snapshot
        mock_temporal_adapter.update_schedule.assert_not_called()

        admission.compile_plan.reset_mock()
        refresh_calls.clear()
        # Uncertain Temporal dispatch retains the complete desired revision.
        # Reconciliation retries the action without repeating admission.
        compiled_plan = admission.compile_plan.return_value

        async def compile_after_flush(**_kwargs):
            await session.flush()
            return compiled_plan

        admission.compile_plan.side_effect = compile_after_flush
        mock_temporal_adapter.update_schedule.side_effect = RuntimeError(
            "schedule update unavailable"
        )
        failed = await service.refresh_managed_bootstrap_schedules()
        assert failed.refreshed == 0
        [failure] = failed.failures
        assert "schedule update unavailable" in failure
        await session.refresh(definition)
        assert definition.version == 2
        assert definition.target["agentProfileSnapshot"] == new_snapshot
        assert await usage_snapshot() == new_snapshot

        mock_temporal_adapter.update_schedule.side_effect = None
        mock_temporal_adapter.update_schedule.reset_mock()
        # The existing action reconciler applies the committed desired revision.
        await service._ensure_schedule_action_current(definition)

        await session.refresh(definition)
        assert definition.version == 2
        assert definition.target["agentProfile"]["version"] == 3
        assert definition.target["initialParameters"]["omnigent"] == {
            "executionTargetRef": "omnigent-codex@1",
            "launchPolicyRef": "codex-on-demand@4",
        }
        assert refresh_calls == [
            {
                "consumerType": "schedule",
                "consumerId": str(definition.id),
                "replaceExistingUsage": True,
                "persistUsage": False,
            }
        ]
        # Usage advances with the admitted schedule revision.
        assert await usage_snapshot() == new_snapshot
        # MoonLadderStudios/MoonMind#3935: the advanced snapshot-only
        # schedule is compiled onto the plan owner in the same revision.
        admission.compile_plan.assert_awaited_once()
        assert admission.compile_plan.await_args.kwargs[
            "agent_profile_snapshot"
        ] == new_snapshot
        assert definition.target["agentProfileSnapshot"] == new_snapshot
        assert definition.target["initialParameters"][
            "omnigentExecutionPlan"
        ] == admission.plan_binding
        update = mock_temporal_adapter.update_schedule.call_args.kwargs
        scheduled_parameters = update["workflow_input"]["initial_parameters"]
        assert scheduled_parameters["omnigent"]["launchPolicyRef"] == (
            "codex-on-demand@4"
        )
        assert scheduled_parameters["omnigentExecutionPlan"] == (
            admission.plan_binding
        )


async def test_managed_bootstrap_refresh_contains_individual_failures(
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session,
            temporal_client_adapter=mock_temporal_adapter,
        )
        definitions = []
        for name in ("Broken", "Healthy"):
            definitions.append(
                await service.create_definition(
                    name=name,
                    description=None,
                    enabled=True,
                    schedule_type="cron",
                    cron="0 13 * * *",
                    timezone="UTC",
                    scope_type="personal",
                    scope_ref=None,
                    owner_user_id=uuid4(),
                    target={
                        "workflowType": "MoonMind.UserWorkflow",
                        "initialParameters": {"task": {"instructions": name}},
                    },
                    policy={},
                )
            )
        definition_ids = [definition.id for definition in definitions]

        visited: list[object] = []

        async def refresh_target(definition):
            visited.append(definition.id)
            if definition.id == definition_ids[0]:
                raise RecurringWorkflowValidationError("missing usage row")
            return True

        monkeypatch.setattr(service, "_refresh_managed_bootstrap_target", refresh_target)
        monkeypatch.setattr(
            service,
            "_ensure_schedule_action_current",
            AsyncMock(),
        )

        outcome = await service.refresh_managed_bootstrap_schedules()
        assert outcome.refreshed == 1
        assert outcome.failures == (f"{definition_ids[0]}: missing usage row",)
        assert set(visited) == set(definition_ids)


async def test_managed_bootstrap_refresh_reports_why_a_schedule_failed(
    tmp_path: Path,
    mock_temporal_adapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed refresh names the reason, not only the definition id.

    The release migration records this in its receipt from a detached updater
    container that is gone by the time an operator reads it, so an id-only
    message left the failure undiagnosable outside container logs.
    """

    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session,
            temporal_client_adapter=mock_temporal_adapter,
        )
        definition = await service.create_definition(
            name="Broken",
            description=None,
            enabled=True,
            schedule_type="cron",
            cron="0 13 * * *",
            timezone="UTC",
            scope_type="personal",
            scope_ref=None,
            owner_user_id=uuid4(),
            target={
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {"task": {"instructions": "Broken"}},
            },
            policy={},
        )

        definition_id = definition.id

        async def refresh_target(_definition):
            raise RecurringWorkflowValidationError(
                "this deployment is not qualified for the requested execution combination"
            )

        monkeypatch.setattr(service, "_refresh_managed_bootstrap_target", refresh_target)
        monkeypatch.setattr(service, "_ensure_schedule_action_current", AsyncMock())

        outcome = await service.refresh_managed_bootstrap_schedules()

        assert outcome.refreshed == 0
        [message] = outcome.failures
        assert str(definition_id) in message
        assert "not qualified for the requested execution combination" in message


async def test_update_definition_rejects_stale_target_version(
    tmp_path: Path,
    mock_temporal_adapter,
) -> None:
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session,
            temporal_client_adapter=mock_temporal_adapter,
        )
        original_target = {
            "workflowType": "MoonMind.UserWorkflow",
            "initialParameters": {"omnigent": {"launchPolicyRef": "policy@1"}},
        }
        current_target = {
            "workflowType": "MoonMind.UserWorkflow",
            "initialParameters": {"omnigent": {"launchPolicyRef": "policy@2"}},
        }
        definition = await service.create_definition(
            name="Daily Resolver",
            description=None,
            enabled=True,
            schedule_type="cron",
            cron="0 13 * * *",
            timezone="UTC",
            scope_type="personal",
            scope_ref=None,
            owner_user_id=uuid4(),
            target=original_target,
            policy={},
        )
        definition.target = current_target
        definition.version = 2
        await session.commit()
        mock_temporal_adapter.update_schedule.reset_mock()

        with pytest.raises(RecurringWorkflowConflictError, match="refresh and retry"):
            await service.update_definition(
                definition,
                target=original_target,
                expected_version=1,
            )

        assert definition.target == current_target
        mock_temporal_adapter.update_schedule.assert_not_called()


async def test_reconcile_skips_update_when_metadata_and_action_match(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            definition = await service.create_definition(
                name="Daily Demo",
                description="Nightly schedule",
                enabled=True,
                schedule_type="cron",
                cron="0 6 * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=uuid4(),
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {
                        "task": {
                            "instructions": "Queue job",
                        },
                    },
                },
                policy={},
            )
            _workflow_type, workflow_input = service._workflow_bundle_for_definition(
                definition
            )
            from moonmind.workflows.temporal.client import _build_typed_search_attributes
            created = mock_temporal_adapter.create_schedule.await_args.kwargs
            mock_temporal_adapter.create_schedule.reset_mock()
            mock_temporal_adapter.update_schedule.reset_mock()
            mock_temporal_adapter.describe_schedule.return_value = SimpleNamespace(
                schedule=SimpleNamespace(
                    spec=SimpleNamespace(
                        cron_expressions=["0 6 * * *"],
                        time_zone_name="UTC",
                        jitter=timedelta(seconds=0),
                    ),
                    policy=SimpleNamespace(
                        overlap=SimpleNamespace(name="SKIP"),
                        catchup_window=timedelta(minutes=15),
                    ),
                    state=SimpleNamespace(paused=False, note="Daily Demo"),
                    action=SimpleNamespace(
                        workflow="MoonMind.UserWorkflow",
                        id=make_scheduled_workflow_id_base(definition.id),
                        args=[workflow_input],
                        task_queue="mm.workflow.user.v2.publication-v1",
                        memo=created["memo"],
                        typed_search_attributes=_build_typed_search_attributes(
                            {key: [value] for key, value in created["search_attributes"].items()}
                        ),
                    ),
                )
            )

            reconciled = await service.reconcile_schedules()

            assert reconciled == 0
            mock_temporal_adapter.update_schedule.assert_not_called()

async def test_reconcile_repairs_schedule_action_task_queue(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            definition = await service.create_definition(
                name="Daily Demo",
                description="Nightly schedule",
                enabled=True,
                schedule_type="cron",
                cron="0 6 * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=uuid4(),
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {
                        "task": {
                            "instructions": "Queue job",
                        },
                    },
                },
                policy={},
            )
            _workflow_type, workflow_input = service._workflow_bundle_for_definition(
                definition
            )
            mock_temporal_adapter.create_schedule.reset_mock()
            mock_temporal_adapter.update_schedule.reset_mock()
            mock_temporal_adapter.describe_schedule.return_value = SimpleNamespace(
                schedule=SimpleNamespace(
                    spec=SimpleNamespace(
                        cron_expressions=["0 6 * * *"],
                        time_zone_name="UTC",
                        jitter=timedelta(seconds=0),
                    ),
                    policy=SimpleNamespace(
                        overlap=SimpleNamespace(name="SKIP"),
                        catchup_window=timedelta(minutes=15),
                    ),
                    state=SimpleNamespace(paused=False, note="Daily Demo"),
                    action=SimpleNamespace(
                        workflow="MoonMind.UserWorkflow",
                        args=[workflow_input],
                        task_queue="mm.workflow",
                    ),
                )
            )

            reconciled = await service.reconcile_schedules()

            assert reconciled == 1
            mock_temporal_adapter.update_schedule.assert_called_once()
            call_kwargs = mock_temporal_adapter.update_schedule.call_args.kwargs
            assert call_kwargs["definition_id"] == definition.id
            assert call_kwargs["workflow_type"] == "MoonMind.UserWorkflow"
            assert call_kwargs["workflow_input"] == workflow_input

async def test_reconcile_repairs_literal_schedule_time_action_id(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            definition = await service.create_definition(
                name="Daily Demo",
                description="Nightly schedule",
                enabled=True,
                schedule_type="cron",
                cron="0 6 * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=uuid4(),
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {
                        "task": {
                            "instructions": "Queue job",
                        },
                    },
                },
                policy={},
            )
            _workflow_type, workflow_input = service._workflow_bundle_for_definition(
                definition
            )
            mock_temporal_adapter.create_schedule.reset_mock()
            mock_temporal_adapter.update_schedule.reset_mock()
            mock_temporal_adapter.describe_schedule.return_value = SimpleNamespace(
                schedule=SimpleNamespace(
                    spec=SimpleNamespace(
                        cron_expressions=["0 6 * * *"],
                        time_zone_name="UTC",
                        jitter=timedelta(seconds=0),
                    ),
                    policy=SimpleNamespace(
                        overlap=SimpleNamespace(name="SKIP"),
                        catchup_window=timedelta(minutes=15),
                    ),
                    state=SimpleNamespace(paused=False, note="Daily Demo"),
                    action=SimpleNamespace(
                        workflow="MoonMind.UserWorkflow",
                        id=f"mm:{definition.id}:{{{{.ScheduleTime}}}}",
                        args=[workflow_input],
                        task_queue="mm.workflow.user.v2",
                    ),
                )
            )

            reconciled = await service.reconcile_schedules()

            assert reconciled == 1
            mock_temporal_adapter.update_schedule.assert_called_once()
            call_kwargs = mock_temporal_adapter.update_schedule.call_args.kwargs
            assert call_kwargs["definition_id"] == definition.id
            assert call_kwargs["workflow_type"] == "MoonMind.UserWorkflow"
            assert call_kwargs["workflow_input"] == workflow_input

def _summary_definition(*, scheduled: bool = True, **fields) -> SimpleNamespace:
    definition_id = uuid4()
    values = {
        "id": definition_id,
        "enabled": True,
        "temporal_schedule_id": f"mm-schedule:{definition_id}" if scheduled else None,
        "next_run_at": datetime(2026, 1, 1, tzinfo=UTC),
        "last_scheduled_for": None,
        "last_dispatch_status": None,
        "last_dispatch_error": None,
    }
    values.update(fields)
    return SimpleNamespace(**values)


def _temporal_schedule(*, next_run=None, paused=False, scheduled_for=None):
    return SimpleNamespace(
        schedule=SimpleNamespace(state=SimpleNamespace(paused=paused)),
        info=SimpleNamespace(
            next_action_times=[next_run] if next_run else [],
            recent_actions=(
                [
                    SimpleNamespace(
                        scheduled_at=scheduled_for,
                        started_at=scheduled_for,
                        action=SimpleNamespace(workflow_id="mm:run"),
                    )
                ]
                if scheduled_for
                else []
            ),
        ),
    )


async def test_runtime_summaries_read_one_listing_and_describe_only_unlisted(
    mock_temporal_adapter,
) -> None:
    """MoonLadderStudios/MoonMind#5745: no describe per listed schedule."""

    next_run = datetime(2026, 6, 24, 13, tzinfo=UTC)
    scheduled_for = datetime(2026, 6, 23, 13, tzinfo=UTC)
    running = _summary_definition()
    paused = _summary_definition()
    missing = _summary_definition(last_dispatch_status=None)
    unscheduled = _summary_definition(scheduled=False)
    schedules = {
        running.temporal_schedule_id: _temporal_schedule(
            next_run=next_run, scheduled_for=scheduled_for
        ),
        paused.temporal_schedule_id: _temporal_schedule(next_run=next_run, paused=True),
        # Another owner's schedule is listed too and never shown.
        f"mm-schedule:{uuid4()}": _temporal_schedule(next_run=next_run),
    }
    mock_temporal_adapter.list_schedules_by_id = AsyncMock(return_value=schedules)
    mock_temporal_adapter.describe_schedule = AsyncMock(
        side_effect=ScheduleNotFoundError("Schedule not found")
    )
    service = RecurringWorkflowsService(
        None, temporal_client_adapter=mock_temporal_adapter
    )

    summaries = await service.runtime_summaries_for_definitions(
        [running, paused, missing, unscheduled]
    )

    assert summaries[running.id] == RecurringScheduleRuntimeSummary(
        next_run_at=next_run,
        last_scheduled_for=scheduled_for,
        last_dispatch_status=RecurringWorkflowRunOutcome.ENQUEUED.value,
    )
    assert summaries[paused.id].next_run_at is None
    assert summaries[missing.id] == RecurringScheduleRuntimeSummary(
        next_run_at=None,
        last_dispatch_status=RecurringWorkflowRunOutcome.DISPATCH_ERROR.value,
        last_dispatch_error="Schedule not found",
    )
    assert summaries[unscheduled.id].next_run_at is None
    assert "no Temporal schedule" in summaries[unscheduled.id].last_dispatch_error
    mock_temporal_adapter.list_schedules_by_id.assert_awaited_once_with()
    mock_temporal_adapter.describe_schedule.assert_awaited_once_with(
        definition_id=missing.id
    )

    # A listed schedule reads as the same schedule described.
    for definition in (running, paused):
        mock_temporal_adapter.describe_schedule = AsyncMock(
            return_value=schedules[definition.temporal_schedule_id]
        )
        assert summaries[definition.id] == await service.runtime_summary_for_definition(
            definition
        )


async def test_runtime_summaries_show_stored_fields_when_temporal_cannot_list(
    mock_temporal_adapter,
) -> None:
    stored = _summary_definition(
        last_scheduled_for=datetime(2025, 12, 31, tzinfo=UTC),
        last_dispatch_status="enqueued",
    )
    mock_temporal_adapter.list_schedules_by_id = AsyncMock(
        side_effect=ScheduleOperationError("Temporal unavailable")
    )
    service = RecurringWorkflowsService(
        None, temporal_client_adapter=mock_temporal_adapter
    )

    summaries = await service.runtime_summaries_for_definitions([stored])

    assert summaries == {
        stored.id: RecurringScheduleRuntimeSummary(
            next_run_at=stored.next_run_at,
            last_scheduled_for=stored.last_scheduled_for,
            last_dispatch_status="enqueued",
        )
    }
    mock_temporal_adapter.describe_schedule.assert_not_awaited()


async def test_runtime_summaries_describe_a_schedule_listed_without_details(
    mock_temporal_adapter,
) -> None:
    # Servers without advanced visibility list a schedule with no details.
    definition = _summary_definition()
    next_run = datetime(2026, 6, 24, 13, tzinfo=UTC)
    mock_temporal_adapter.list_schedules_by_id = AsyncMock(
        return_value={
            definition.temporal_schedule_id: SimpleNamespace(schedule=None, info=None)
        }
    )
    mock_temporal_adapter.describe_schedule = AsyncMock(
        return_value=_temporal_schedule(next_run=next_run)
    )
    service = RecurringWorkflowsService(
        None, temporal_client_adapter=mock_temporal_adapter
    )

    summaries = await service.runtime_summaries_for_definitions([definition])

    assert summaries[definition.id].next_run_at == next_run
    mock_temporal_adapter.describe_schedule.assert_awaited_once_with(
        definition_id=definition.id
    )


async def test_runtime_summaries_skip_the_listing_without_temporal_schedules(
    mock_temporal_adapter,
) -> None:
    mock_temporal_adapter.list_schedules_by_id = AsyncMock()
    service = RecurringWorkflowsService(
        None, temporal_client_adapter=mock_temporal_adapter
    )

    summaries = await service.runtime_summaries_for_definitions(
        [_summary_definition(scheduled=False, enabled=False)]
    )

    assert len(summaries) == 1
    mock_temporal_adapter.list_schedules_by_id.assert_not_awaited()


def _bare_listing(definitions) -> dict:
    # Servers without advanced visibility list every schedule without details.
    return {
        definition.temporal_schedule_id: SimpleNamespace(schedule=None, info=None)
        for definition in definitions
    }


async def test_runtime_summaries_keep_outstanding_describes_bounded(
    mock_temporal_adapter,
) -> None:
    """MoonLadderStudios/MoonMind#5746: no describe per schedule at once."""

    import asyncio

    next_run = datetime(2026, 6, 24, 13, tzinfo=UTC)
    definitions = [_summary_definition() for _ in range(30)]
    outstanding = peak = 0

    async def describe(*, definition_id):
        nonlocal outstanding, peak
        outstanding += 1
        peak = max(peak, outstanding)
        try:
            await asyncio.sleep(0.01)
        finally:
            outstanding -= 1
        if definition_id == definitions[0].id:
            raise ScheduleOperationError("Temporal unavailable")
        if definition_id == definitions[1].id:
            raise ScheduleNotFoundError("Schedule not found")
        return _temporal_schedule(next_run=next_run)

    mock_temporal_adapter.list_schedules_by_id = AsyncMock(
        return_value=_bare_listing(definitions)
    )
    mock_temporal_adapter.describe_schedule = describe
    service = RecurringWorkflowsService(
        None, temporal_client_adapter=mock_temporal_adapter
    )

    summaries = await service.runtime_summaries_for_definitions(definitions)

    assert peak == 8
    assert list(summaries) == [definition.id for definition in definitions]
    # A failed describe shows stored fields, a missing schedule has no next run.
    assert summaries[definitions[0].id].next_run_at == definitions[0].next_run_at
    assert summaries[definitions[1].id].next_run_at is None
    assert {summaries[item.id].next_run_at for item in definitions[2:]} == {next_run}


async def test_cancelling_runtime_summaries_cancels_outstanding_describes(
    mock_temporal_adapter,
) -> None:
    import asyncio

    definitions = [_summary_definition() for _ in range(20)]
    release = asyncio.Event()
    started: list = []
    cancelled = 0

    async def describe(*, definition_id):
        nonlocal cancelled
        started.append(definition_id)
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled += 1
            raise

    mock_temporal_adapter.list_schedules_by_id = AsyncMock(
        return_value=_bare_listing(definitions)
    )
    mock_temporal_adapter.describe_schedule = describe
    service = RecurringWorkflowsService(
        None, temporal_client_adapter=mock_temporal_adapter
    )

    summaries = asyncio.create_task(
        service.runtime_summaries_for_definitions(definitions)
    )
    async with asyncio.timeout(5):
        while len(started) < 8:
            await asyncio.sleep(0.01)
    summaries.cancel()
    with pytest.raises(asyncio.CancelledError):
        await summaries

    assert len(started) == 8
    assert cancelled == 8


# ---------------------------------------------------------------------------
# MoonLadderStudios/MoonMind#3788 — a recurring schedule persists the target
# whose initialParameters a later schedule action launches, so the
# runtime-owned Provider Profile invariant is enforced before that target is
# stored, not only on the direct execution-submission path.
# ---------------------------------------------------------------------------


def _mm3788_target(
    *,
    target_runtime: str,
    profile_id: str,
    profile_key: str = "providerProfileRef",
    in_runtime_block: bool = True,
) -> dict[str, object]:
    runtime_block: dict[str, object] = {"mode": target_runtime}
    initial_parameters: dict[str, object] = {
        "targetRuntime": target_runtime,
        "workflow": {
            "instructions": "Run the nightly resolver.",
            "runtime": runtime_block,
        },
    }
    if in_runtime_block:
        runtime_block[profile_key] = profile_id
    else:
        initial_parameters[profile_key] = profile_id
    return {
        "workflowType": "MoonMind.UserWorkflow",
        "initialParameters": initial_parameters,
    }


async def _mm3788_create(
    service: RecurringWorkflowsService,
    *,
    target: dict[str, object],
    owner_user_id,
    name: str = "MM-3788 schedule",
) -> RecurringWorkflowDefinition:
    return await service.create_definition(
        name=name,
        description=None,
        enabled=True,
        schedule_type="cron",
        cron="0 6 * * *",
        timezone="UTC",
        scope_type="personal",
        scope_ref=None,
        owner_user_id=owner_user_id,
        target=target,
        policy=None,
    )


async def test_mm3788_create_definition_rejects_provider_profile_from_another_runtime(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id="codex_minimax_team",
                runtime_id="codex_cli",
                provider_id="minimax",
            )
        )
        await session.flush()
        service = RecurringWorkflowsService(
            session, temporal_client_adapter=mock_temporal_adapter
        )

        with pytest.raises(ProviderProfileRuntimeMismatchError) as excinfo:
            await _mm3788_create(
                service,
                target=_mm3788_target(
                    target_runtime="claude_code", profile_id="codex_minimax_team"
                ),
                owner_user_id=uuid4(),
            )

        assert excinfo.value.detail == {
            "code": "provider_profile_runtime_mismatch",
            "message": (
                "Provider Profile 'codex_minimax_team' belongs to runtime "
                "'codex_cli' and cannot be used with runtime 'claude_code'."
            ),
            "profileId": "codex_minimax_team",
            "profileRuntime": "codex_cli",
            "selectedRuntime": "claude_code",
        }
        # Nothing was persisted and no Temporal schedule was created.
        mock_temporal_adapter.create_schedule.assert_not_awaited()
        stored = (
            await session.execute(select(RecurringWorkflowDefinition))
        ).scalars().all()
        assert stored == []


async def test_mm3788_create_definition_accepts_provider_profile_owned_by_the_runtime(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id="claude_minimax_team",
                runtime_id="claude_code",
                provider_id="minimax",
            )
        )
        await session.flush()
        service = RecurringWorkflowsService(
            session, temporal_client_adapter=mock_temporal_adapter
        )

        definition = await _mm3788_create(
            service,
            target=_mm3788_target(
                target_runtime="claude_code", profile_id="claude_minimax_team"
            ),
            owner_user_id=uuid4(),
        )

        runtime_block = definition.target["initialParameters"]["workflow"]["runtime"]
        assert runtime_block["providerProfileRef"] == "claude_minimax_team"
        mock_temporal_adapter.create_schedule.assert_awaited_once()


async def test_mm3788_create_definition_rejects_a_legacy_runtime_alias_mismatch(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    """Canonical runtime IDs decide the comparison, not the authored spelling."""

    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id="claude_minimax_team",
                runtime_id="claude_code",
                provider_id="minimax",
            )
        )
        await session.flush()
        service = RecurringWorkflowsService(
            session, temporal_client_adapter=mock_temporal_adapter
        )

        with pytest.raises(ProviderProfileRuntimeMismatchError) as excinfo:
            await _mm3788_create(
                service,
                # ``profileId`` on initialParameters is the alias the raw target
                # JSON editor produces; ``codex`` normalizes to ``codex_cli``.
                target=_mm3788_target(
                    target_runtime="codex",
                    profile_id="claude_minimax_team",
                    profile_key="profileId",
                    in_runtime_block=False,
                ),
                owner_user_id=uuid4(),
            )

        assert excinfo.value.selected_runtime == "codex_cli"
        assert excinfo.value.profile_runtime == "claude_code"
        mock_temporal_adapter.create_schedule.assert_not_awaited()


async def test_mm3788_create_definition_leaves_omnigent_compatibility_to_selection(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    """``omnigent`` is a facade: the profile stays owned by a managed runtime."""

    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id="codex_minimax_team",
                runtime_id="codex_cli",
                provider_id="minimax",
            )
        )
        await session.flush()
        service = RecurringWorkflowsService(
            session, temporal_client_adapter=mock_temporal_adapter
        )

        with pytest.raises(RecurringWorkflowValidationError, match="authenticated actor"):
            await _mm3788_create(
                service,
                target=_mm3788_target(
                    target_runtime="omnigent", profile_id="codex_minimax_team"
                ),
                owner_user_id=uuid4(),
            )
        mock_temporal_adapter.create_schedule.assert_not_awaited()


async def test_mm3788_update_definition_rejects_a_cross_runtime_target(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        session.add_all(
            [
                ManagedAgentProviderProfile(
                    profile_id="codex_minimax_team",
                    runtime_id="codex_cli",
                    provider_id="minimax",
                ),
                ManagedAgentProviderProfile(
                    profile_id="claude_minimax_team",
                    runtime_id="claude_code",
                    provider_id="minimax",
                ),
            ]
        )
        await session.flush()
        service = RecurringWorkflowsService(
            session, temporal_client_adapter=mock_temporal_adapter
        )
        owned_target = _mm3788_target(
            target_runtime="claude_code", profile_id="claude_minimax_team"
        )
        definition = await _mm3788_create(
            service, target=owned_target, owner_user_id=uuid4()
        )
        definition_id = definition.id
        stored_target = dict(definition.target)

        with pytest.raises(ProviderProfileRuntimeMismatchError) as excinfo:
            await service.update_definition(
                definition,
                name="Renamed by a rejected edit",
                target=_mm3788_target(
                    target_runtime="claude_code", profile_id="codex_minimax_team"
                ),
                expected_version=definition.version,
            )

        assert excinfo.value.detail["profileId"] == "codex_minimax_team"
        assert excinfo.value.detail["profileRuntime"] == "codex_cli"
        assert excinfo.value.detail["selectedRuntime"] == "claude_code"
        mock_temporal_adapter.update_schedule.assert_not_awaited()
        # The rejected edit left the stored definition untouched.
        await session.rollback()
        reloaded = await session.get(
            RecurringWorkflowDefinition,
            definition_id,
            populate_existing=True,
        )
        assert reloaded.target == stored_target
        assert reloaded.name == "MM-3788 schedule"


async def test_mm3788_update_definition_accepts_a_target_owned_by_its_runtime(
    tmp_path: Path, mock_temporal_adapter
) -> None:
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id="claude_minimax_team",
                runtime_id="claude_code",
                provider_id="minimax",
            )
        )
        await session.flush()
        service = RecurringWorkflowsService(
            session, temporal_client_adapter=mock_temporal_adapter
        )
        definition = await _mm3788_create(
            service,
            target=_mm3788_target(
                target_runtime="claude_code", profile_id="claude_minimax_team"
            ),
            owner_user_id=uuid4(),
        )

        updated = await service.update_definition(
            definition,
            target=_mm3788_target(
                target_runtime="claude_code",
                profile_id="claude_minimax_team",
                profile_key="profileId",
                in_runtime_block=False,
            ),
            expected_version=definition.version,
        )

        parameters = updated.target["initialParameters"]
        assert parameters["profileId"] == "claude_minimax_team"
        mock_temporal_adapter.update_schedule.assert_awaited_once()

# ---- #3833: schedules pin their runtime-provider target ----


@lru_cache
def _schedule_plan(digest_char: str):
    from moonmind.omnigent.harness_platform.planner import compile_execution_plan
    from tests.unit.omnigent.test_plan_and_realizer_dispatch import _codex_plan_inputs

    inputs = _codex_plan_inputs()
    inputs["model_qualified_id"] = f"schedule-fixture-{digest_char}"
    inputs["resolved_skills"] = inputs["resolved_skills"].model_copy(
        update={"resolvedSkillSetRef": "artifact:art_skills"}
    )
    return compile_execution_plan(**inputs)


def _schedule_plan_binding(digest_char: str) -> dict[str, object]:
    plan = _schedule_plan(digest_char)
    return {
        "planRef": plan.planRef,
        "planDigest": "sha256:" + plan.planRef.rsplit(":", 1)[-1],
        "planArtifactRef": "artifact:art_plan",
        "taskInputSnapshotRef": "artifact:art_task_input",
        "taskInputSnapshotDigest": "sha256:" + "a" * 64,
    }


def _rollout_record(target_id: str) -> dict[str, object]:
    return {
        "policyVersion": "moonmind.omnigent-runtime-provider-rollout/v1",
        "policyGeneration": 1,
        "combinationKey": (
            "omnigent-runtime-provider-combination:sha256:" + "b" * 64
        ),
        "targetId": target_id,
        "pathClass": "generic_omnigent",
        "state": "new_work_default",
        "ruleGeneration": 1,
        "reasonCode": "rollout_new_work_default",
    }


def _stub_compiled_plan(
    monkeypatch: pytest.MonkeyPatch,
    *,
    binding: dict[str, object],
    rollout: dict[str, object] | None,
):
    from api_service.services import omnigent_execution_plan_service
    from moonmind.schemas.agent_runtime_models import OmnigentExecutionPlanBinding

    compiled = _CompiledPlan(
        envelope=SimpleNamespace(payload=SimpleNamespace()),
        binding=OmnigentExecutionPlanBinding.model_validate(binding),
        artifact_refs=("artifact:art_plan",),
        resolved_skillset_ref="artifact:art_skills",
        runtime_provider_rollout=dict(rollout) if rollout is not None else None,
    )
    compile_mock = AsyncMock(return_value=compiled)
    monkeypatch.setattr(
        omnigent_execution_plan_service,
        "compile_and_persist_execution_plan",
        compile_mock,
    )
    return compile_mock


def _pinned_schedule_service(
    monkeypatch: pytest.MonkeyPatch,
    *,
    target: dict[str, object],
):
    target["initialParameters"]["agentProfileSnapshot"] = target["agentProfileSnapshot"]
    session = AsyncMock(spec=AsyncSession)
    artifacts = {
        artifact_id: TemporalArtifact(
            artifact_id=artifact_id,
            created_by_principal="system",
            sha256="a" * 64,
            status=TemporalArtifactStatus.COMPLETE,
            hard_deleted_at=None,
        )
        for artifact_id in ("art_plan", "art_task_input", "art_skills")
    }

    from api_service.services.omnigent_execution_plan_service import (
        json_artifact_digest,
    )

    artifacts["art_plan"].sha256 = json_artifact_digest(
        _schedule_plan("1").model_dump(mode="json", by_alias=True)
    ).removeprefix("sha256:")

    async def execute(statement):
        artifact_id = statement.compile().params.get("artifact_id_1")
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(first=lambda: artifacts.get(artifact_id))
        )

    session.execute = AsyncMock(side_effect=execute)

    async def get_record(model, record_id):
        from api_service.db.models import OmnigentExecutionPlanRecord, TemporalArtifact

        if model is TemporalArtifact:
            return artifacts.get(record_id)
        if model is OmnigentExecutionPlanRecord:
            plan = _schedule_plan("1")
            if record_id != plan.planRef:
                return None
            return OmnigentExecutionPlanRecord(
                schema_version=plan.schemaVersion,
                plan_ref=plan.planRef,
                payload_json=plan.payload.model_dump(mode="json", by_alias=True),
            )
        return SimpleNamespace(profile_id="codex_openai_oauth")

    session.get = AsyncMock(side_effect=get_record)
    service = RecurringWorkflowsService(session, artifact_service=object())
    # This compiler double does not publish bytes. Keep its publication boundary
    # explicit while the real persisted-plan authority checks remain exercised.
    async def retain_compiled(target, **_kwargs):
        binding = target["initialParameters"]["omnigentExecutionPlan"]
        assert binding["planArtifactRef"] == "artifact:art_plan"
        return "art_plan"

    service._retain_target_artifacts = retain_compiled

    definition = SimpleNamespace(
        id=uuid4(),
        owner_user_id=None,
        target=target,
        version=4,
        updated_at=None,
    )
    return service, definition


@pytest.mark.parametrize("invalid_authority", ["missing", "principal", "digest"])
async def test_schedule_refresh_rejects_unverifiable_original_principal(
    monkeypatch: pytest.MonkeyPatch, invalid_authority: str
) -> None:
    compile_plan = _stub_compiled_plan(
        monkeypatch,
        binding=_schedule_plan_binding("2"),
        rollout=_rollout_record("codex.generic-omnigent"),
    )
    initial_parameters = {
        "targetRuntime": "omnigent",
        "omnigentExecutionPlan": _schedule_plan_binding("1"),
    }
    target = {
        "initialParameters": initial_parameters,
        "agentProfileSnapshot": {"providerProfileRef": "codex_openai_oauth"},
    }
    service, definition = _pinned_schedule_service(monkeypatch, target=target)
    record = (
        None
        if invalid_authority == "missing"
        else SimpleNamespace(
            created_by_principal="" if invalid_authority == "principal" else "user-1",
            sha256="b" * 64 if invalid_authority == "digest" else "a" * 64,
        )
    )
    service._session.get.side_effect = [
        SimpleNamespace(profile_id="codex_openai_oauth"),
        record,
    ]

    with pytest.raises(RecurringWorkflowValidationError, match="principal authority"):
        await service._refresh_omnigent_execution_plan_target(
            definition, target=target, initial_parameters=initial_parameters
        )

    compile_plan.assert_not_awaited()
    assert definition.version == 4
    assert initial_parameters["omnigentExecutionPlan"] == _schedule_plan_binding("1")


async def test_schedule_records_its_runtime_provider_target_on_first_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_compiled_plan(
        monkeypatch,
        binding=_schedule_plan_binding("2"),
        rollout=_rollout_record("codex.generic-omnigent"),
    )
    initial_parameters = {
        "targetRuntime": "omnigent",
        "omnigentExecutionPlan": _schedule_plan_binding("1"),
    }
    target = {
        "initialParameters": initial_parameters,
        "agentProfileSnapshot": {"providerProfileRef": "codex_openai_oauth"},
    }
    service, definition = _pinned_schedule_service(monkeypatch, target=target)

    changed = await service._refresh_omnigent_execution_plan_target(
        definition, target=target, initial_parameters=initial_parameters
    )

    assert changed is True
    assert definition.target["runtimeProviderTarget"]["targetId"] == (
        "codex.generic-omnigent"
    )
    assert "runtimeProviderTargetUpdatePolicy" not in definition.target
    # Advancing the schedule's authority advances its revision.
    assert definition.version == 5


async def test_unauthored_schedule_follows_a_changed_installed_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh occurrence uses the installed target without recreating the schedule."""

    _stub_compiled_plan(
        monkeypatch,
        binding=_schedule_plan_binding("2"),
        rollout=_rollout_record("codex.generic-omnigent"),
    )
    initial_parameters = {
        "targetRuntime": "omnigent",
        "omnigentExecutionPlan": _schedule_plan_binding("1"),
    }
    target = {
        "initialParameters": initial_parameters,
        "agentProfileSnapshot": {"providerProfileRef": "codex_openai_oauth"},
        "runtimeProviderTarget": _rollout_record(
            "codex.legacy-profile-bound-omnigent"
        ),
    }
    service, definition = _pinned_schedule_service(monkeypatch, target=target)
    definition_id = definition.id

    changed = await service._refresh_omnigent_execution_plan_target(
        definition, target=target, initial_parameters=initial_parameters
    )

    assert changed is True
    assert definition.id == definition_id
    assert definition.target["runtimeProviderTarget"]["targetId"] == (
        "codex.generic-omnigent"
    )
    assert definition.target["initialParameters"]["targetRuntime"] == "omnigent"
    assert definition.target["agentProfileSnapshot"] == {
        "providerProfileRef": "codex_openai_oauth"
    }
    assert definition.version == 5


async def test_stored_retired_pin_does_not_block_the_installed_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A legacy ``pinned`` value is history, not authority over new occurrences."""

    _stub_compiled_plan(
        monkeypatch,
        binding=_schedule_plan_binding("2"),
        rollout=_rollout_record("codex.generic-omnigent"),
    )
    initial_parameters = {
        "targetRuntime": "omnigent",
        "omnigentExecutionPlan": _schedule_plan_binding("1"),
    }
    target = {
        "initialParameters": initial_parameters,
        "agentProfileSnapshot": {"providerProfileRef": "codex_openai_oauth"},
        "runtimeProviderTarget": _rollout_record(
            "codex.legacy-profile-bound-omnigent"
        ),
        "runtimeProviderTargetUpdatePolicy": "pinned",
    }
    service, definition = _pinned_schedule_service(monkeypatch, target=target)

    changed = await service._refresh_omnigent_execution_plan_target(
        definition, target=target, initial_parameters=initial_parameters
    )

    assert changed is True
    assert definition.target["runtimeProviderTarget"]["targetId"] == (
        "codex.generic-omnigent"
    )
    assert "runtimeProviderTargetUpdatePolicy" not in definition.target
    assert definition.version == 5


@pytest.mark.parametrize("lost_ack", [False, True])
@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("final_evidence", ["started", "pending", "unavailable"])
async def test_manual_request_persists_before_rpc_and_resumes_observation_without_retrigger(
    tmp_path, mock_temporal_adapter, lost_ack, historical, final_evidence
):
    async with recurring_db(tmp_path) as maker:
        async with maker() as session:
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            definition = await service.create_definition(
                name="Recovery",
                description="",
                enabled=True,
                schedule_type="cron",
                cron="0 6 * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=uuid4(),
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {"task": {"instructions": "Work"}},
                },
                policy={},
            )
            service._ensure_schedule_action_current = AsyncMock()
            request_id = uuid4()

            async def trigger(**kwargs):
                async with maker() as other:
                    recorded = await other.get(RecurringWorkflowRun, request_id)
                    assert (
                        recorded.outcome == RecurringWorkflowRunOutcome.PENDING_DISPATCH
                    )
                    assert recorded.temporal_workflow_id is None
                    assert kwargs["scheduled_at"].replace(
                        tzinfo=UTC
                    ) == recorded.scheduled_for.replace(tzinfo=UTC)
                if lost_ack:
                    raise ConnectionError("accepted, response lost")
                return ScheduleTriggerResult()

            mock_temporal_adapter.trigger_schedule.side_effect = trigger
            run = await service.create_manual_run(definition, request_id=request_id)
            assert run.outcome == RecurringWorkflowRunOutcome.PENDING_DISPATCH
            assert (
                await service.create_manual_run(definition, request_id=request_id)
            ).id == run.id
            mock_temporal_adapter.trigger_schedule.assert_awaited_once()
            if historical:
                run.outcome = RecurringWorkflowRunOutcome.ENQUEUED
                run.dispatch_after = None
                await session.commit()
        # A new process/session owns only observation of the recorded identity.
        async with maker() as session:
            observer = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            mock_temporal_adapter.observe_schedule_trigger = AsyncMock(
                return_value=ScheduleTriggerResult(
                    workflow_id="started-workflow",
                    run_id="exact-run",
                    disposition="started",
                )
            )
            if historical:
                mock_temporal_adapter.observe_schedule_trigger.return_value = (
                    ScheduleTriggerResult()
                )
                assert await observer.reconcile_manual_runs() == 1
                uncertain = await session.get(RecurringWorkflowRun, request_id)
                assert uncertain.outcome == RecurringWorkflowRunOutcome.PENDING_DISPATCH
                uncertain.dispatch_after = datetime.now(UTC) - timedelta(seconds=1)
                await session.commit()
                mock_temporal_adapter.observe_schedule_trigger.return_value = (
                    ScheduleTriggerResult(
                        workflow_id="started-workflow",
                        run_id="exact-run",
                        disposition="started",
                    )
                )
            run = await session.get(RecurringWorkflowRun, request_id)
            run.created_at = datetime.now(UTC) - timedelta(minutes=6)
            await session.commit()
            if final_evidence == "pending":
                mock_temporal_adapter.observe_schedule_trigger.return_value = (
                    ScheduleTriggerResult()
                )
            elif final_evidence == "unavailable":
                mock_temporal_adapter.observe_schedule_trigger.side_effect = (
                    ConnectionError("offline")
                )
            assert await observer.reconcile_manual_runs() == 1
            run = await session.get(RecurringWorkflowRun, request_id)
            if final_evidence == "started":
                assert run.outcome == RecurringWorkflowRunOutcome.ENQUEUED
                assert run.temporal_run_id == "exact-run"
            else:
                assert run.outcome == RecurringWorkflowRunOutcome.DISPATCH_ERROR
                assert "Check schedule history before retrying" in run.message
                assert run.temporal_run_id is None
                assert run.dispatch_after is None
                assert await observer.reconcile_manual_runs() == 0
            mock_temporal_adapter.trigger_schedule.assert_awaited_once()


@pytest.mark.parametrize("ack_lost", [False, True])
async def test_review_ready_successor_restart_never_retriggers_recorded_request(
    tmp_path,
    mock_temporal_adapter,
    ack_lost,
):
    async with recurring_db(tmp_path) as maker:
        async with maker() as session:
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            definition = await service.create_definition(
                name="Independent issues",
                description="",
                enabled=True,
                schedule_type="cron",
                cron="*/40 * * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=uuid4(),
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {"task": {"instructions": "Work"}},
                },
                policy={},
            )
            definition.target = {
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {
                    "task": {
                        "steps": [
                            {
                                "tool": {
                                    "id": "github.load_issue_preset_brief",
                                    "inputs": {
                                        "issueSearch": "repo:org/repo is:open",
                                        "repository": "org/repo",
                                    },
                                }
                            }
                        ]
                    },
                },
            }
            await session.commit()
            service._ensure_schedule_action_current = AsyncMock()
            if ack_lost:
                mock_temporal_adapter.trigger_schedule.side_effect = ConnectionError(
                    "response lost"
                )
                mock_temporal_adapter.observe_schedule_trigger = AsyncMock(
                    return_value=ScheduleTriggerResult()
                )
            else:
                mock_temporal_adapter.trigger_schedule.return_value = (
                    ScheduleTriggerResult(
                        disposition="started",
                        workflow_id="successor",
                        run_id="successor-run",
                    )
                )
            owner = f"mm:{definition.id}-2026-10-29T01:00:00Z"
            mock_temporal_adapter.recurring_native_owner_ids = AsyncMock(return_value=[owner])
            mock_temporal_adapter.recurring_issue_owner = AsyncMock(side_effect=lambda identity: {
                "state": "running", "root": True, "workflowId": identity,
                "runId": "parent-run" if identity == owner else "successor-run",
                "startedAt": datetime(2026, 10, 29, 1, tzinfo=UTC),
                "reviewReady": identity == owner,
            })
            kwargs = dict(
                definition_id=definition.id,
                workflow_id=owner,
                run_id="parent-run",
                ordinal=0,
            )
            result = await service.start_review_ready_successor(**kwargs)
            request_id = result["requestId"]
            assert result["status"] == ("pending_dispatch" if ack_lost else "enqueued")
            assert mock_temporal_adapter.trigger_schedule.await_args.kwargs[
                "review_ready_owner"
            ] == (owner, "parent-run")
        # A new process/session recovers the original journal row. Response
        # loss never authorizes another trigger, including after restart.
        async with maker() as session:
            restarted = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            restarted._ensure_schedule_action_current = AsyncMock()
            replayed = await restarted.start_review_ready_successor(**kwargs)
            assert replayed["requestId"] == request_id
            mock_temporal_adapter.trigger_schedule.assert_awaited_once()
            # A later observation has a different idempotency key. Neither
            # a live untracked successor nor an unknown accepted trigger
            # frees another slot after the service process restarts.
            later = await restarted.start_review_ready_successor(**{**kwargs, "ordinal": 1})
            assert later["status"] == "skipped"
            mock_temporal_adapter.trigger_schedule.assert_awaited_once()
            if ack_lost:
                mock_temporal_adapter.observe_schedule_trigger.return_value = (
                    ScheduleTriggerResult(
                        disposition="started",
                        workflow_id="successor",
                        run_id="successor-run",
                    )
                )
                assert await restarted.reconcile_manual_runs() == 1
                reconciled = await restarted.start_review_ready_successor(**kwargs)
                assert reconciled["status"] == "enqueued"
                assert reconciled["workflowId"] == "successor"
                mock_temporal_adapter.trigger_schedule.assert_awaited_once()


@pytest.mark.parametrize("enabled, search", [(False, True), (True, False)])
async def test_review_ready_successor_preserves_explicit_and_disabled_schedules(
    enabled, search
):
    definition = SimpleNamespace(
        enabled=enabled,
        target={
            "initialParameters": {
                "task": {
                    "steps": [
                        {
                            "tool": {
                                "id": "github.load_issue_preset_brief",
                                "inputs": (
                                    {"issueSearch": ""}
                                    if search
                                    else {"issueNumber": 1}
                                ),
                            }
                        },
                    ]
                }
            }
        },
    )
    service = RecurringWorkflowsService(None, temporal_client_adapter=MagicMock())
    service.get_definition = AsyncMock(return_value=definition)
    service.create_manual_run = AsyncMock()
    assert await service.start_review_ready_successor(
        definition_id=uuid4(), workflow_id="owner", run_id="run", ordinal=0
    ) == {"status": "not_applicable"}
    service.create_manual_run.assert_not_awaited()


@pytest.mark.parametrize("task_key", ["task", "workflow"])
async def test_review_ready_successor_understands_admitted_workflow_inputs(task_key):
    definition_id = uuid4()
    definition = SimpleNamespace(
        enabled=True,
        target={
            "initialParameters": {
                task_key: {
                    "steps": [
                        {
                            "tool": {
                                "id": "github.load_issue_preset_brief",
                                "inputs": {"issueSearch": ""},
                            }
                        },
                    ]
                }
            }
        },
    )
    service = RecurringWorkflowsService(None, temporal_client_adapter=MagicMock())
    service.get_definition = AsyncMock(return_value=definition)
    service.create_manual_run = AsyncMock(
        return_value=SimpleNamespace(
            id=uuid4(),
            outcome=RecurringWorkflowRunOutcome.ENQUEUED,
            temporal_workflow_id="successor",
            temporal_run_id="successor-run",
        )
    )
    definition.id = definition_id
    identity = f"mm:{definition_id}-time"
    service._session = MagicMock()
    service._session.get = AsyncMock(return_value=None)
    service._session.commit = AsyncMock()
    service._lock_issue_definition = AsyncMock()
    service._recurring_issue_owners = AsyncMock(return_value=({identity: {
        "state": "running", "root": True, "runId": "run", "reviewReady": True,
    }}, []))
    service._register_recurring_issue_owner = AsyncMock()
    result = await service.start_review_ready_successor(
        definition_id=definition_id,
        workflow_id=f"mm:{definition_id}-time",
        run_id="run",
        ordinal=0,
    )
    assert result["status"] == "enqueued"
    service.create_manual_run.assert_awaited_once()


async def test_bounded_owner_observation_retires_old_history_in_committed_batches(
    tmp_path, mock_temporal_adapter,
):
    async with recurring_db(tmp_path) as maker:
        definition_id = uuid4()
        async with maker() as session:
            definition = RecurringWorkflowDefinition(
                id=definition_id, name="Old issue schedule", cron="* * * * *",
                timezone="UTC", target={}, policy={},
            )
            session.add(definition)
            for index in range(101):
                session.add(RecurringWorkflowRun(
                    definition_id=definition_id,
                    scheduled_for=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=index),
                    outcome=RecurringWorkflowRunOutcome.ENQUEUED,
                    temporal_workflow_id=f"old-{index}", temporal_run_id=f"run-{index}",
                ))
            await session.commit()
            mock_temporal_adapter.recurring_native_owner_ids = AsyncMock(return_value=[])
            mock_temporal_adapter.recurring_issue_owner = AsyncMock(return_value={"state": "terminal"})
            service = RecurringWorkflowsService(session, temporal_client_adapter=mock_temporal_adapter)
            owners, unknown = await service._recurring_issue_owners(definition)
            assert not owners
            assert len(unknown) == 1  # The uninspected tail is still reserved.
            assert mock_temporal_adapter.recurring_issue_owner.await_count == 100
            await session.commit()
        async with maker() as session:
            service = RecurringWorkflowsService(session, temporal_client_adapter=mock_temporal_adapter)
            definition = await service.get_definition(definition_id)
            assert await service._recurring_issue_owners(definition) == ({}, [])
            assert mock_temporal_adapter.recurring_issue_owner.await_count == 101
            await session.commit()
            rows = (await session.execute(select(RecurringWorkflowRun))).scalars().all()
            assert all(row.terminal_observed_at for row in rows)
            assert all(row.outcome == RecurringWorkflowRunOutcome.ENQUEUED for row in rows)


def _retrieval_retirement_target(location, field, value):
    from copy import deepcopy

    parameters = {"targetRuntime": "codex", "task": {"instructions": "Run nightly"}}
    if location == "parameters":
        parameters[field] = deepcopy(value)
    else:
        parameters.setdefault(location, {"instructions": "Run nightly"})[field] = (
            deepcopy(value)
        )
    return {"workflowType": "MoonMind.UserWorkflow", "initialParameters": parameters}


@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize("location", ["parameters", "task", "workflow"])
@pytest.mark.parametrize(
    "field,value",
    [
        ("rag", {"collections": ["docs"]}),
        ("followUpRetrieval", {"enabled": True}),
        ("follow_up_retrieval", {"collections": ["docs"]}),
    ],
)
async def test_schedule_authoring_rejects_retired_retrieval_before_side_effects(
    tmp_path, mock_temporal_adapter, operation, location, field, value
):
    from copy import deepcopy

    async with recurring_db(tmp_path) as sessions, sessions() as session:
        service = RecurringWorkflowsService(
            session, temporal_client_adapter=mock_temporal_adapter
        )
        target = _retrieval_retirement_target(location, field, value)
        original = deepcopy(target)
        if operation == "update":
            definition = await _mm3788_create(
                service,
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {"task": {"instructions": "Original task"}},
                },
                owner_user_id=None,
            )
            stored_target = deepcopy(definition.target)
            old_name = definition.name
            old_version = definition.version
            mock_temporal_adapter.reset_mock()
            action = service.update_definition(
                definition, target=target, name="Rejected edit"
            )
        else:
            action = _mm3788_create(service, target=target, owner_user_id=None)

        with pytest.raises(RecurringWorkflowValidationError, match="retired"):
            await action

        assert target == original
        mock_temporal_adapter.create_schedule.assert_not_called()
        mock_temporal_adapter.update_schedule.assert_not_called()
        mock_temporal_adapter.pause_schedule.assert_not_called()
        mock_temporal_adapter.unpause_schedule.assert_not_called()
        await session.flush()
        if operation == "update":
            await session.refresh(definition)
            assert definition.target == stored_target
            assert definition.name == old_name
            assert definition.version == old_version
        else:
            assert (
                await session.execute(select(RecurringWorkflowDefinition))
            ).scalars().all() == []


@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize("location", ["parameters", "task", "workflow"])
async def test_schedule_authoring_drops_absent_retrieval_and_preserves_input(
    tmp_path, mock_temporal_adapter, operation, location
):
    from copy import deepcopy

    async with recurring_db(tmp_path) as sessions, sessions() as session:
        service = RecurringWorkflowsService(
            session, temporal_client_adapter=mock_temporal_adapter
        )
        target = _retrieval_retirement_target(location, "rag", {})
        container = (
            target["initialParameters"]
            if location == "parameters"
            else target["initialParameters"][location]
        )
        container["followUpRetrieval"] = {"enabled": False}
        container["follow_up_retrieval"] = None
        original = deepcopy(target)
        if operation == "update":
            definition = await _mm3788_create(
                service,
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {"task": {"instructions": "Original task"}},
                },
                owner_user_id=None,
            )
            definition = await service.update_definition(definition, target=target)
        else:
            definition = await _mm3788_create(
                service, target=target, owner_user_id=None
            )

        await session.refresh(definition)
        stored = (
            definition.target["initialParameters"]
            if location == "parameters"
            else definition.target["initialParameters"][location]
        )
        assert not {"rag", "followUpRetrieval", "follow_up_retrieval"}.intersection(
            stored
        )
        assert target == original
        expected = deepcopy(original)
        expected_container = (
            expected["initialParameters"]
            if location == "parameters"
            else expected["initialParameters"][location]
        )
        for key in ("rag", "followUpRetrieval", "follow_up_retrieval"):
            expected_container.pop(key)
        assert definition.target == expected


async def test_removed_runtime_schedule_is_paused_and_keeps_saved_work(
    tmp_path, mock_temporal_adapter
):
    """#4644: reuse schedule reconciliation; stop repeated unsupported starts."""
    from copy import deepcopy

    async with recurring_db(tmp_path) as maker:
        async with maker() as session:
            target = {
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {
                    "workflow": {
                        "instructions": "Preserve task",
                        "runtime": {
                            "mode": "codex_cloud",
                            "model": "old-model",
                            "effort": "high",
                        },
                    }
                },
            }
            saved = deepcopy(target)
            definition = RecurringWorkflowDefinition(
                id=uuid4(),
                name="Old Cloud schedule",
                description="Saved",
                enabled=True,
                schedule_type="cron",
                cron="0 * * * *",
                timezone="UTC",
                version=1,
                target=target,
                policy={},
                temporal_schedule_id="mm-schedule:old-cloud",
            )
            session.add(definition)
            await session.commit()
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            assert await service.reconcile_schedules() == 1
            mock_temporal_adapter.pause_schedule.assert_awaited_once_with(
                definition_id=definition.id
            )
            mock_temporal_adapter.create_schedule.assert_not_called()
            mock_temporal_adapter.update_schedule.assert_not_called()
            assert definition.target == saved
            assert definition.enabled is False
            mock_temporal_adapter.reset_mock()
            mock_temporal_adapter.describe_schedule.return_value = SimpleNamespace(
                schedule=SimpleNamespace(state=SimpleNamespace(paused=True))
            )
            assert await service.reconcile_schedules() == 0
            mock_temporal_adapter.pause_schedule.assert_not_called()


async def test_retained_openclaw_schedule_recovers_without_retiring_saved_work(
    tmp_path, mock_temporal_adapter
):
    from copy import deepcopy

    async with recurring_db(tmp_path) as maker:
        async with maker() as session:
            target = {
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {
                    "workflow": {
                        "instructions": "Preserve gateway task",
                        "runtime": {"mode": "openclaw"},
                    }
                },
            }
            saved = deepcopy(target)
            definition = RecurringWorkflowDefinition(
                id=uuid4(),
                name="Retained OpenClaw schedule",
                enabled=True,
                schedule_type="cron",
                cron="0 * * * *",
                timezone="UTC",
                version=1,
                target=target,
                policy={},
                temporal_schedule_id="mm-schedule:retained-openclaw",
            )
            session.add(definition)
            await session.commit()
            mock_temporal_adapter.describe_schedule.side_effect = ScheduleNotFoundError()
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            assert await service.reconcile_schedules() == 1
            mock_temporal_adapter.pause_schedule.assert_not_called()
            mock_temporal_adapter.create_schedule.assert_awaited_once()
            assert definition.enabled is True
            assert definition.target == saved
            submitted = mock_temporal_adapter.create_schedule.call_args.kwargs
            submitted_runtime = submitted["workflow_input"]["initial_parameters"][
                "workflow"
            ]["runtime"]["mode"]
            assert submitted_runtime == "openclaw"


@pytest.mark.parametrize("selection", ["recorded", "pending", "not_applicable"])
async def test_schedule_actions_record_provider_profile_projection_4640(
    tmp_path: Path, mock_temporal_adapter, selection: str
) -> None:
    """Every durable schedule writer supplies both stores from admitted input."""
    from moonmind.workflows.executions.provider_profile_projection import (
        PROVIDER_PROFILE_MEMO_KEY,
        PROVIDER_PROFILE_SEARCH_ATTRIBUTE,
        build_provider_profile_projection,
    )
    from moonmind.workflows.temporal.schedule_errors import ScheduleAlreadyExistsError

    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        parameters = {}
        labels = {"work": "Work account", "secondary": "Other provider"}
        if selection != "not_applicable":
            parameters["targetRuntime"] = "codex_cli"
        if selection == "recorded":
            session.add_all(
                [
                    ManagedAgentProviderProfile(
                        profile_id="work",
                        runtime_id="codex_cli",
                        provider_id="openai",
                        account_label="Work account",
                        provider_label="Ignored provider",
                    ),
                    ManagedAgentProviderProfile(
                        profile_id="secondary",
                        runtime_id="codex_cli",
                        provider_id="openai",
                        provider_label="Other provider",
                    ),
                ]
            )
            await session.flush()
            parameters.update(
                {
                    "profileId": "work",
                    "task": {
                        "steps": [
                            {"runtime": {"providerProfileRef": "work"}},
                            {"runtime": {"providerProfileRef": "secondary"}},
                            {"runtime": {"providerProfileRef": "deleted-profile"}},
                        ]
                    },
                }
            )
        service = RecurringWorkflowsService(
            session, temporal_client_adapter=mock_temporal_adapter
        )
        definition = await _mm3788_create(
            service,
            owner_user_id=None,
            target={
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": parameters,
            },
        )
        expected_summary, expected_value = build_provider_profile_projection(
            parameters, labels=labels
        )
        assert expected_summary["selectionState"] == selection

        def assert_projection(kwargs):
            from moonmind.omnigent.git_identity import resolve_git_identity
            name, email = resolve_git_identity()
            identity = {"name": name, "email": email}
            assert kwargs["memo"] == {
                "definitionId": str(definition.id),
                PROVIDER_PROFILE_MEMO_KEY: expected_summary,
                "publicationGitIdentityAdmission": {"schemaVersion": "v1", "identity": identity},
            }
            assert kwargs["workflow_input"]["initial_parameters"]["_publicationGitIdentity"] == identity
            assert kwargs["search_attributes"] == {
                "mm_owner_type": "system",
                "mm_owner_id": "system",
                PROVIDER_PROFILE_SEARCH_ATTRIBUTE: expected_value,
            }

        assert_projection(mock_temporal_adapter.create_schedule.await_args.kwargs)
        await service.update_definition(definition, name="Renamed schedule")
        metadata_update = mock_temporal_adapter.update_schedule.await_args.kwargs
        assert "workflow_input" not in metadata_update
        assert metadata_update["memo"] == {PROVIDER_PROFILE_MEMO_KEY: expected_summary}
        assert metadata_update["search_attributes"] == {
            PROVIDER_PROFILE_SEARCH_ATTRIBUTE: expected_value
        }
        # A changed target still writes a complete admitted action projection.
        await service.update_definition(
            definition,
            target={
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {**parameters, "title": "Changed target"},
            },
        )
        assert_projection(mock_temporal_adapter.update_schedule.await_args.kwargs)
        # Recreate and its create-conflict recovery must carry the same projection.
        from api_service.services.recurring_workflows_service import _normalize_policy

        policy = _normalize_policy({}, global_max_backfill=3)
        await service._recreate_temporal_schedule(definition, policy)
        assert_projection(mock_temporal_adapter.create_schedule.await_args.kwargs)
        mock_temporal_adapter.create_schedule.side_effect = ScheduleAlreadyExistsError(
            "exists"
        )
        await service._recreate_temporal_schedule(definition, policy)
        assert_projection(mock_temporal_adapter.update_schedule.await_args.kwargs)


@pytest.mark.parametrize("entrypoint", ["reconcile", "ensure_current"])
@pytest.mark.parametrize("missing_store", ["memo", "search", "both"])
async def test_existing_schedule_missing_profile_projection_is_repaired_4640(
    tmp_path: Path, mock_temporal_adapter, entrypoint: str, missing_store: str
) -> None:
    """Upgrade future occurrences without backfilling any already-started run."""
    from moonmind.workflows.executions.provider_profile_projection import (
        PROVIDER_PROFILE_MEMO_KEY,
        PROVIDER_PROFILE_SEARCH_ATTRIBUTE,
        provider_profile_state_token,
    )

    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        service = RecurringWorkflowsService(
            session, temporal_client_adapter=mock_temporal_adapter
        )
        definition = await _mm3788_create(
            service,
            owner_user_id=None,
            target={
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {"targetRuntime": "codex_cli"},
            },
        )
        workflow_type, workflow_input = service._workflow_bundle_for_definition(
            definition
        )
        from moonmind.workflows.temporal.client import _build_typed_search_attributes

        current = mock_temporal_adapter.create_schedule.await_args.kwargs
        memo = dict(current["memo"])
        search = dict(current["search_attributes"])
        if missing_store in {"memo", "both"}:
            memo.pop(PROVIDER_PROFILE_MEMO_KEY)
        if missing_store in {"search", "both"}:
            search.pop(PROVIDER_PROFILE_SEARCH_ATTRIBUTE)
        mock_temporal_adapter.describe_schedule.return_value = SimpleNamespace(
            schedule=SimpleNamespace(
                spec=SimpleNamespace(
                    cron_expressions=[definition.cron],
                    time_zone_name="UTC",
                    jitter=timedelta(0),
                ),
                policy=SimpleNamespace(
                    overlap=SimpleNamespace(name="SKIP"),
                    catchup_window=timedelta(minutes=15),
                ),
                state=SimpleNamespace(paused=False, note=definition.name),
                action=SimpleNamespace(
                    workflow=workflow_type,
                    id=make_scheduled_workflow_id_base(definition.id),
                    args=[workflow_input],
                    task_queue="mm.workflow.user.v2",
                    memo=memo,
                    typed_search_attributes=_build_typed_search_attributes(
                        {key: [value] for key, value in search.items()}
                    ),
                ),
            )
        )
        mock_temporal_adapter.update_schedule.reset_mock()
        if entrypoint == "reconcile":
            assert await service.reconcile_schedules() == 1
        else:
            await service._ensure_schedule_action_current(definition)
        mock_temporal_adapter.update_schedule.assert_awaited_once()
        updated = mock_temporal_adapter.update_schedule.await_args.kwargs
        assert updated["memo"][PROVIDER_PROFILE_MEMO_KEY]["selectionState"] == "pending"
        assert updated["search_attributes"][
            PROVIDER_PROFILE_SEARCH_ATTRIBUTE
        ] == provider_profile_state_token("pending")
        assert updated["workflow_input"] == workflow_input


async def test_schedule_dispatch_observes_committed_definition(
    tmp_path: Path, mock_temporal_adapter,
) -> None:
    """Temporal consumers must not race uncommitted admission or edits."""
    async with recurring_db(tmp_path) as session_maker:
        async def assert_created(**kwargs):
            async with session_maker() as observer:
                stored = await observer.get(
                    RecurringWorkflowDefinition, kwargs["definition_id"]
                )
                assert stored is not None, "schedule dispatched before admission commit"
                assert stored.version == 1

        mock_temporal_adapter.create_schedule.side_effect = assert_created
        async with session_maker() as session:
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            definition = await _mm3935_plan_less_schedule(session, service)

            async def assert_disabled(**kwargs):
                async with session_maker() as observer:
                    stored = await observer.get(
                        RecurringWorkflowDefinition, kwargs["definition_id"]
                    )
                    assert stored.enabled is False
                    assert stored.version == 2

            mock_temporal_adapter.pause_schedule.side_effect = assert_disabled
            await service.update_definition(definition, enabled=False)


async def test_schedule_dispatch_failure_retains_reconcilable_admission(
    tmp_path: Path, mock_temporal_adapter,
) -> None:
    """An uncertain external result retains its one durable schedule identity."""
    async with recurring_db(tmp_path) as session_maker:
        mock_temporal_adapter.create_schedule.side_effect = RuntimeError("lost response")
        async with session_maker() as session:
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            with pytest.raises(RecurringWorkflowValidationError, match="lost response") as error:
                await _mm3935_plan_less_schedule(session, service)
            assert error.value.code == "schedule_synchronization_pending"
            await session.rollback()
        async with session_maker() as session:
            definitions = (await session.execute(select(RecurringWorkflowDefinition))).scalars().all()
            assert len(definitions) == 1
            definition = definitions[0]
            assert error.value.definition_id == definition.id
            assert definition.temporal_schedule_id == f"mm-schedule:{definition.id}"
            mock_temporal_adapter.create_schedule.side_effect = None
            mock_temporal_adapter.describe_schedule.side_effect = ScheduleNotFoundError("missing")
            service = RecurringWorkflowsService(session, temporal_client_adapter=mock_temporal_adapter)
            assert await service.reconcile_schedules() == 1
            assert mock_temporal_adapter.create_schedule.await_args.kwargs["definition_id"] == definition.id


async def test_disabled_schedule_reconciliation_does_not_recreate_or_starve(
    tmp_path: Path, mock_temporal_adapter,
) -> None:
    async with recurring_db(tmp_path) as maker:
        async with maker() as session:
            ids = [uuid4() for _ in range(3)]
            for definition_id in ids:
                session.add(RecurringWorkflowDefinition(
                    id=definition_id, name="Disabled", cron="* * * * *",
                    timezone="UTC", enabled=False,
                    target={"workflowType": "MoonMind.ManifestIngest"}, policy={},
                    temporal_schedule_id=f"mm-schedule:{definition_id}",
                ))
            await session.commit()
            mock_temporal_adapter.pause_schedule.side_effect = ScheduleNotFoundError("missing")
            service = RecurringWorkflowsService(session, temporal_client_adapter=mock_temporal_adapter)
            await service.reconcile_schedules(limit=1)
            assert {call.kwargs["definition_id"] for call in mock_temporal_adapter.pause_schedule.await_args_list} == set(ids)
            mock_temporal_adapter.create_schedule.assert_not_awaited()
            mock_temporal_adapter.update_schedule.assert_not_awaited()


async def test_reconcile_adopts_enabled_definitions_without_a_schedule(
    tmp_path: Path,
    mock_temporal_adapter,
) -> None:
    """Definitions saved before Temporal schedules existed get one on reconcile."""
    supported = {
        "workflowType": "MoonMind.UserWorkflow",
        "initialParameters": {"task": {"instructions": "Queue job"}},
    }
    async with recurring_db(tmp_path) as maker:
        async with maker() as session:
            unscheduled, unsupported, disabled = uuid4(), uuid4(), uuid4()
            for definition_id, enabled, target in (
                (unscheduled, True, supported),
                (unsupported, True, {"kind": "queue_task"}),
                (disabled, False, supported),
            ):
                session.add(
                    RecurringWorkflowDefinition(
                        id=definition_id,
                        name="Pre-schedule",
                        cron="0 6 * * *",
                        timezone="UTC",
                        enabled=enabled,
                        target=target,
                        policy={},
                        temporal_schedule_id=None,
                    )
                )
            await session.commit()
            mock_temporal_adapter.describe_schedule.side_effect = ScheduleNotFoundError(
                "missing"
            )
            mock_temporal_adapter.pause_schedule.side_effect = ScheduleNotFoundError(
                "missing"
            )
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )

            assert await service.reconcile_schedules() == 2

            assert [
                awaited.kwargs["definition_id"]
                for awaited in mock_temporal_adapter.create_schedule.await_args_list
            ] == [unscheduled]
        async with maker() as session:
            adopted = await session.get(RecurringWorkflowDefinition, unscheduled)
            assert adopted.temporal_schedule_id == f"mm-schedule:{unscheduled}"
            # An unsupported saved target is paused, not given a schedule. It
            # keeps its deterministic identity so later sweeps can still pause
            # an orphan schedule.
            refused = await session.get(RecurringWorkflowDefinition, unsupported)
            assert refused.enabled is False
            assert refused.temporal_schedule_id == f"mm-schedule:{unsupported}"
            untouched = await session.get(RecurringWorkflowDefinition, disabled)
            assert untouched.temporal_schedule_id is None


async def test_reconcile_retries_a_failed_orphan_pause_after_disabling(
    tmp_path: Path,
    mock_temporal_adapter,
) -> None:
    """Disabling an unsupported target cannot drop its orphan from the sweep."""
    async with recurring_db(tmp_path) as maker:
        async with maker() as session:
            definition_id = uuid4()
            session.add(
                RecurringWorkflowDefinition(
                    id=definition_id,
                    name="Pre-schedule",
                    cron="0 6 * * *",
                    timezone="UTC",
                    enabled=True,
                    target={"kind": "queue_task"},
                    policy={},
                    temporal_schedule_id=None,
                )
            )
            await session.commit()
            mock_temporal_adapter.pause_schedule.side_effect = ScheduleOperationError(
                "temporal unavailable"
            )
            service = RecurringWorkflowsService(
                session, temporal_client_adapter=mock_temporal_adapter
            )
            assert await service.reconcile_schedules() == 0

            mock_temporal_adapter.pause_schedule.side_effect = None
            mock_temporal_adapter.pause_schedule.reset_mock()
            mock_temporal_adapter.describe_schedule.return_value = SimpleNamespace(
                schedule=SimpleNamespace(state=SimpleNamespace(paused=False))
            )
            assert await service.reconcile_schedules() == 1

            mock_temporal_adapter.pause_schedule.assert_awaited_once_with(
                definition_id=definition_id
            )
            mock_temporal_adapter.create_schedule.assert_not_awaited()


async def test_runtime_summary_reports_an_unscheduled_definition(
    tmp_path: Path,
    mock_temporal_adapter,
) -> None:
    async with recurring_db(tmp_path) as maker, maker() as session:
        definition = RecurringWorkflowDefinition(
            id=uuid4(),
            name="Pre-schedule",
            cron="0 6 * * *",
            timezone="UTC",
            enabled=True,
            target={},
            policy={},
            temporal_schedule_id=None,
            next_run_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        service = RecurringWorkflowsService(
            session, temporal_client_adapter=mock_temporal_adapter
        )

        summary = await service.runtime_summary_for_definition(definition)

        assert summary.next_run_at is None
        assert "no Temporal schedule" in summary.last_dispatch_error
        mock_temporal_adapter.describe_schedule.assert_not_awaited()


async def test_occurrence_processing_denial_preserves_actionable_diagnostic(monkeypatch):
    from api_service.services import omnigent_execution_plan_service as plans
    from moonmind.workflows.temporal.artifacts import TemporalArtifactAuthorizationError

    message = "Model delivery is disabled for this assessment; retained evidence remains available."
    readmit = AsyncMock(side_effect=TemporalArtifactAuthorizationError(message))
    monkeypatch.setattr(plans, "readmit_frozen_execution_plan", readmit)
    service = RecurringWorkflowsService(None, artifact_service=SimpleNamespace())
    with pytest.raises(RecurringWorkflowValidationError, match="Model delivery is disabled"):
        await service.admit_occurrence_execution_plan(workflow_id="scheduled-assessment", initial_parameters={})
    readmit.assert_awaited_once()


class _ControlledScheduleAdapter:
    """In-memory Temporal Schedules that can fail before or after accepting.

    ``before_accept`` raises without recording the schedule; ``after_accept``
    records it and then loses the acknowledgment, as a timed-out RPC would.
    """

    def __init__(self, *create_failures: str) -> None:
        self.create_failures = list(create_failures)
        self.schedules: dict[str, dict[str, object]] = {}
        self.create_schedule = AsyncMock(side_effect=self._create)
        self.update_schedule = AsyncMock(side_effect=self._update)
        self.resolve_workflow_task_queue = MagicMock(return_value="mm.workflow.user.v2")

    async def _create(self, *, definition_id, **kwargs):
        from moonmind.workflows.temporal.schedule_errors import (
            ScheduleAlreadyExistsError,
        )

        failure = self.create_failures.pop(0) if self.create_failures else None
        if failure == "before_accept":
            raise ScheduleOperationError("Temporal frontend unavailable")
        schedule_id = f"mm-schedule:{definition_id}"
        if schedule_id in self.schedules:
            raise ScheduleAlreadyExistsError(schedule_id)
        self.schedules[schedule_id] = dict(kwargs)
        if failure == "after_accept":
            raise ScheduleOperationError("deadline exceeded awaiting acknowledgment")
        return schedule_id

    async def _update(self, *, definition_id, **kwargs):
        schedule_id = f"mm-schedule:{definition_id}"
        if schedule_id not in self.schedules:
            raise ScheduleNotFoundError(schedule_id)
        self.schedules[schedule_id].update(
            {key: value for key, value in kwargs.items() if value is not None}
        )


async def _create_keyed_definition(
    session,
    adapter,
    *,
    key: str = "create:replay",
    digest: str = "sha256:" + "1" * 64,
    instructions: str = "Recurring check.",
):
    service = RecurringWorkflowsService(session, temporal_client_adapter=adapter)
    return await service.create_definition(
        name="Daily replay",
        description=None,
        enabled=True,
        schedule_type="cron",
        cron="0 8 * * *",
        timezone="UTC",
        scope_type="personal",
        scope_ref=None,
        owner_user_id=None,
        target={
            "workflowType": "MoonMind.UserWorkflow",
            "initialParameters": {"task": {"instructions": instructions}},
        },
        policy=None,
        create_idempotency_key=key,
        create_request_digest=digest,
    )


async def _stored_definitions(session_maker):
    async with session_maker() as session:
        return list(
            (await session.execute(select(RecurringWorkflowDefinition))).scalars()
        )


async def test_create_replay_after_lost_response_returns_original_schedule(
    tmp_path: Path,
) -> None:
    """MoonLadderStudios/MoonMind#5664: a lost acknowledgment after dispatch."""

    adapter = _ControlledScheduleAdapter()
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            original = await _create_keyed_definition(session, adapter)
        dispatched = dict(adapter.schedules[f"mm-schedule:{original.id}"])

        async with session_maker() as session:
            replayed = await RecurringWorkflowsService(
                session, temporal_client_adapter=adapter
            ).resume_created_definition(
                idempotency_key="create:replay",
                request_digest="sha256:" + "1" * 64,
            )

        stored = await _stored_definitions(session_maker)

    assert replayed is not None and replayed.id == original.id
    assert [definition.id for definition in stored] == [original.id]
    assert list(adapter.schedules) == [f"mm-schedule:{original.id}"]
    assert adapter.schedules[f"mm-schedule:{original.id}"]["workflow_input"] == (
        dispatched["workflow_input"]
    )


async def test_create_replay_for_an_unknown_key_creates_nothing(
    tmp_path: Path,
) -> None:
    adapter = _ControlledScheduleAdapter()
    async with recurring_db(tmp_path) as session_maker, session_maker() as session:
        replayed = await RecurringWorkflowsService(
            session, temporal_client_adapter=adapter
        ).resume_created_definition(
            idempotency_key="create:never-saved", request_digest="sha256:" + "1" * 64
        )
    assert replayed is None
    adapter.create_schedule.assert_not_awaited()


@pytest.mark.parametrize("failure", ["before_accept", "after_accept"])
async def test_create_replay_reconciles_a_saved_definition_after_temporal_failure(
    tmp_path: Path, failure: str
) -> None:
    """A committed definition whose Temporal call failed or lost its ack."""

    from api_service.services.recurring_workflows_service import (
        RecurringScheduleSyncPendingError,
    )

    adapter = _ControlledScheduleAdapter(failure)
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            with pytest.raises(RecurringScheduleSyncPendingError) as pending:
                await _create_keyed_definition(session, adapter)
        definition_id = pending.value.definition_id
        assert pending.value.code == "schedule_synchronization_pending"
        assert str(definition_id) in str(pending.value)
        first_input = adapter.create_schedule.await_args.kwargs["workflow_input"]
        assert len(adapter.schedules) == (1 if failure == "after_accept" else 0)

        async with session_maker() as session:
            replayed = await RecurringWorkflowsService(
                session, temporal_client_adapter=adapter
            ).resume_created_definition(
                idempotency_key="create:replay",
                request_digest="sha256:" + "1" * 64,
            )

        stored = await _stored_definitions(session_maker)

    assert replayed is not None and replayed.id == definition_id
    assert [definition.id for definition in stored] == [definition_id]
    assert list(adapter.schedules) == [f"mm-schedule:{definition_id}"]
    assert adapter.schedules[f"mm-schedule:{definition_id}"]["workflow_input"] == (
        first_input
    )
    if failure == "after_accept":
        assert (
            adapter.update_schedule.await_args.kwargs["preserve_existing_admission"]
            is True
        )
    else:
        adapter.update_schedule.assert_not_awaited()


async def test_create_replay_reports_a_saved_definition_while_temporal_is_still_down(
    tmp_path: Path,
) -> None:
    from api_service.services.recurring_workflows_service import (
        RecurringScheduleSyncPendingError,
    )

    adapter = _ControlledScheduleAdapter("before_accept", "before_accept")
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            with pytest.raises(RecurringScheduleSyncPendingError) as first:
                await _create_keyed_definition(session, adapter)
        async with session_maker() as session:
            with pytest.raises(RecurringScheduleSyncPendingError) as retry:
                await RecurringWorkflowsService(
                    session, temporal_client_adapter=adapter
                ).resume_created_definition(
                    idempotency_key="create:replay",
                    request_digest="sha256:" + "1" * 64,
                )
        stored = await _stored_definitions(session_maker)

    assert retry.value.definition_id == first.value.definition_id
    assert [definition.id for definition in stored] == [first.value.definition_id]
    assert adapter.schedules == {}


async def test_racing_creates_with_one_key_keep_one_definition(
    tmp_path: Path,
) -> None:
    """A loser that passed the early lookup adopts the committed winner."""

    adapter = _ControlledScheduleAdapter()
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as winner_session:
            winner = await _create_keyed_definition(winner_session, adapter)
        async with session_maker() as loser_session:
            loser = await _create_keyed_definition(loser_session, adapter)
        stored = await _stored_definitions(session_maker)

    assert loser.id == winner.id
    assert [definition.id for definition in stored] == [winner.id]
    assert list(adapter.schedules) == [f"mm-schedule:{winner.id}"]


async def test_concurrent_creates_with_one_key_keep_one_definition(
    tmp_path: Path,
) -> None:
    import asyncio

    adapter = _ControlledScheduleAdapter()
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as first, session_maker() as second:
            created = await asyncio.gather(
                _create_keyed_definition(first, adapter),
                _create_keyed_definition(second, adapter),
            )
        stored = await _stored_definitions(session_maker)

    assert {definition.id for definition in created} == {stored[0].id}
    assert len(stored) == 1
    assert list(adapter.schedules) == [f"mm-schedule:{stored[0].id}"]


async def test_create_key_reused_with_different_inputs_is_rejected(
    tmp_path: Path,
) -> None:
    from api_service.services.recurring_workflows_service import (
        RecurringWorkflowCreateConflictError,
    )

    adapter = _ControlledScheduleAdapter()
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            original = await _create_keyed_definition(session, adapter)
        adapter.create_schedule.reset_mock()
        adapter.update_schedule.reset_mock()

        async with session_maker() as session:
            with pytest.raises(RecurringWorkflowCreateConflictError) as replay:
                await RecurringWorkflowsService(
                    session, temporal_client_adapter=adapter
                ).resume_created_definition(
                    idempotency_key="create:replay",
                    request_digest="sha256:" + "2" * 64,
                )
        async with session_maker() as session:
            with pytest.raises(RecurringWorkflowCreateConflictError):
                await _create_keyed_definition(
                    session,
                    adapter,
                    digest="sha256:" + "2" * 64,
                    instructions="A different recurring check.",
                )
        stored = await _stored_definitions(session_maker)

    assert replay.value.code == "idempotency_key_conflict"
    assert [definition.id for definition in stored] == [original.id]
    assert stored[0].target["initialParameters"]["task"]["instructions"] == (
        "Recurring check."
    )
    adapter.create_schedule.assert_not_awaited()
    adapter.update_schedule.assert_not_awaited()


async def test_create_replay_keeps_the_saved_target_after_defaults_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recovery neither re-resolves nor depends on today's runtime default."""

    from api_service.services.recurring_workflows_service import (
        RecurringScheduleSyncPendingError,
    )
    from moonmind.config.settings import settings

    adapter = _ControlledScheduleAdapter("before_accept")
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            with pytest.raises(RecurringScheduleSyncPendingError) as pending:
                await _create_keyed_definition(session, adapter)
        accepted_input = adapter.create_schedule.await_args.kwargs["workflow_input"]

        # The saved default changes and its profile can no longer be resolved.
        monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
        resolver = AsyncMock(side_effect=RuntimeError("default profile removed"))
        monkeypatch.setattr(
            "api_service.services.recurring_workflows_service."
            "resolve_default_agent_profile_snapshot",
            resolver,
        )
        async with session_maker() as session:
            replayed = await RecurringWorkflowsService(
                session, temporal_client_adapter=adapter
            ).resume_created_definition(
                idempotency_key="create:replay",
                request_digest="sha256:" + "1" * 64,
            )

    assert replayed is not None and replayed.id == pending.value.definition_id
    resolver.assert_not_awaited()
    schedule = adapter.schedules[f"mm-schedule:{replayed.id}"]
    assert schedule["workflow_input"] == accepted_input
    assert "targetRuntime" not in replayed.target["initialParameters"]


async def test_create_dispatch_accepts_a_schedule_a_replay_created_first(
    tmp_path: Path,
) -> None:
    """Only this definition's saved target can own its deterministic schedule."""

    from moonmind.workflows.temporal.schedule_errors import (
        ScheduleAlreadyExistsError,
    )

    adapter = _ControlledScheduleAdapter()
    adapter.create_schedule.side_effect = ScheduleAlreadyExistsError("exists")
    async with recurring_db(tmp_path) as session_maker:
        async with session_maker() as session:
            definition = await _create_keyed_definition(session, adapter)
        stored = await _stored_definitions(session_maker)

    assert [row.id for row in stored] == [definition.id]
    adapter.create_schedule.assert_awaited_once()

@pytest.mark.asyncio
async def test_provider_wait_coalesces_and_recovers_on_same_profile(tmp_path, monkeypatch):
    """Readiness decisions persist across service instances and retry identities."""
    from api_service.services import provider_profile_readiness, recurring_workflows_service
    from moonmind.security.resource_owner import OPERATOR_OWNER_ID

    profile = SimpleNamespace(owner_id=OPERATOR_OWNER_ID, enabled=False)
    lookup = AsyncMock(return_value=profile)
    monkeypatch.setattr(recurring_workflows_service, "load_own_profile", lookup)
    monkeypatch.setattr(provider_profile_readiness, "provider_profile_launch_ready", lambda row, **kw: row.enabled)
    monkeypatch.setattr(provider_profile_readiness, "provider_profile_readiness_reason", lambda row, **kw: "ready" if row.enabled else "auth_expired")
    monkeypatch.setattr("api_service.services.provider_profile_service.managed_secret_statuses_by_owner", AsyncMock(return_value={}))
    parameters = {"agentProfileSnapshot": {"providerProfileRef": "codex"}}
    start = datetime(2026, 12, 20, tzinfo=UTC)
    async with recurring_db(tmp_path) as sessions:
        async with sessions() as session:
            definition = RecurringWorkflowDefinition(
                id=uuid4(), name="Scheduled coding", cron="*/5 * * * *", timezone="UTC",
                owner_id=OPERATOR_OWNER_ID, enabled=True, target={"initialParameters": parameters}, policy={}
            )
            session.add(definition)
            await session.commit()
            definition_id = definition.id
        for tick in range(12):
            async with sessions() as session:
                decision = await RecurringWorkflowsService(session)._scheduled_provider_readiness(
                    definition_id=definition_id, scheduled_for=start + timedelta(minutes=5*tick), parameters=parameters
                )
                assert decision == "auth_expired"
                await session.commit()
        async with sessions() as session:
            row = await session.get(RecurringWorkflowDefinition, definition_id)
            assert row.provider_readiness_wait["count"] == 12
            assert row.provider_readiness_wait["since"] == start.isoformat()
            assert row.last_dispatch_status == "deferred"
            history = await RecurringWorkflowsService(session).list_runs(definition_id=definition_id)
            assert len(history) == 1
            assert history[0].outcome == RecurringWorkflowRunOutcome.SKIPPED
            assert history[0].dispatch_attempts == 0
        # Explicit Run Now and user pause are separate from scheduler readiness.
        from api_service.db.models import RecurringWorkflowRunTrigger
        from api_service.services.recurring_workflows_service import RecurringWorkflowAuthorizationError
        from moonmind.security.acting_owner import acting_owner
        async with sessions() as session:
            row = await session.get(RecurringWorkflowDefinition, definition_id)
            row.enabled = False
            manual_time = start + timedelta(minutes=57)
            session.add(RecurringWorkflowRun(
                definition_id=definition_id, scheduled_for=manual_time,
                trigger=RecurringWorkflowRunTrigger.MANUAL,
                outcome=RecurringWorkflowRunOutcome.PENDING_DISPATCH,
            ))
            await session.commit()
            service = RecurringWorkflowsService(session)
            assert await service._scheduled_provider_readiness(
                definition_id=definition_id, scheduled_for=manual_time, parameters=parameters
            ) is None
            assert await service._scheduled_provider_readiness(
                definition_id=definition_id, scheduled_for=start + timedelta(minutes=58), parameters=parameters
            ) == "schedule_paused"
            with acting_owner(str(uuid4())), pytest.raises(RecurringWorkflowAuthorizationError):
                await service._scheduled_provider_readiness(
                    definition_id=definition_id, scheduled_for=start + timedelta(minutes=59), parameters=parameters
                )
            assert row.provider_readiness_wait["count"] == 12
            row.enabled = True
            await session.commit()
        profile.enabled = True
        async with sessions() as session:
            service = RecurringWorkflowsService(session)
            assert await service._scheduled_provider_readiness(
                definition_id=definition_id, scheduled_for=start + timedelta(minutes=55), parameters=parameters
            ) == "auth_expired"  # retry of a deferred occurrence stays deferred
            assert await service._scheduled_provider_readiness(
                definition_id=definition_id, scheduled_for=start + timedelta(minutes=60), parameters=parameters
            ) is None
            await session.commit()
        async with sessions() as session:
            row = await session.get(RecurringWorkflowDefinition, definition_id)
            assert row.enabled
            assert row.last_dispatch_status == "enqueued"
            assert not row.provider_readiness_wait["waiting"]
            assert row.provider_readiness_wait["count"] == 12
    assert {call.args[-1] for call in lookup.await_args_list} == {"codex"}

@pytest.mark.asyncio
@pytest.mark.parametrize("runtime,provider", [("codex_cli", "openai"), ("claude_code", "anthropic")])
async def test_native_occurrence_activity_reads_actual_oauth_readiness(tmp_path, monkeypatch, runtime, provider):
    from dataclasses import replace
    from temporalio.testing import ActivityEnvironment
    from api_service.db import base
    from api_service.db.models import ProviderCredentialSource, ProviderProfileAuthState, ProviderProfileDisabledReason, ProviderProfileAuthMethod, RuntimeMaterializationMode
    from api_service.services import provider_profile_service, omnigent_execution_plan_service
    from api_service.services.provider_profile_readiness import provider_profile_launch_ready
    from moonmind.security.acting_owner import acting_owner
    from moonmind.security.resource_owner import OPERATOR_OWNER_ID
    from moonmind.workflows.temporal.activities import omnigent_activities
    from moonmind.workflows.temporal.artifacts import TemporalArtifactService, LocalTemporalArtifactStore

    profile_ref = f"{runtime}-oauth"
    parameters = {"agentProfileSnapshot": {"providerProfileRef": profile_ref}, "omnigentExecutionPlan": {"planRef": "retained-plan"}}
    start = datetime(2026, 12, 20, tzinfo=UTC)
    expected = {"disposition": "recorded", "reason": "retained plan"}
    compiler = AsyncMock(return_value=expected)
    link = AsyncMock()
    monkeypatch.setattr(omnigent_execution_plan_service, "readmit_frozen_execution_plan", compiler)
    monkeypatch.setattr(omnigent_activities, "_link_execution_plan_inputs", link)
    monkeypatch.setattr(TemporalArtifactService, "readmit_scheduled_inputs", AsyncMock(return_value={"initial_parameters": parameters}))
    monkeypatch.setattr(TemporalArtifactService, "_build_store_from_settings", staticmethod(lambda: LocalTemporalArtifactStore(tmp_path / "artifacts")))
    async with recurring_db(tmp_path) as sessions:
        monkeypatch.setattr(base, "async_session_maker", sessions)
        async with sessions() as session:
            definition = RecurringWorkflowDefinition(
                id=uuid4(), name="Scheduled coding", cron="*/5 * * * *", timezone="UTC",
                owner_id=OPERATOR_OWNER_ID, enabled=True, target={"initialParameters": parameters}, policy={}
            )
            profile = ManagedAgentProviderProfile(
                profile_id=profile_ref, capacity_scope_ref=f"provider-profile:{profile_ref}",
                runtime_id=runtime, provider_id=provider, credential_source=ProviderCredentialSource.OAUTH_VOLUME,
                runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME,
                volume_ref="retained-credential-volume", volume_mount_path="/home/app/.codex" if runtime == "codex_cli" else "/home/app/.claude",
                enabled=False, auth_state=ProviderProfileAuthState.VALIDATION_FAILED,
                disabled_reason=ProviderProfileDisabledReason.AUTH_INVALID, max_parallel_runs=1,
                command_behavior={"auth_readiness": {"launch_ready": False}},
            )
            session.add_all([definition, profile]); await session.commit()
            definition_id = definition.id
            assert not provider_profile_launch_ready(profile)

        async def tick(when):
            wf_id = f"mm:{definition_id}-{when.isoformat().replace('+00:00', 'Z')}"
            env = ActivityEnvironment()
            env.info = replace(env.info, workflow_id=wf_id, workflow_run_id=str(uuid4()))
            with acting_owner(OPERATOR_OWNER_ID):
                return await env.run(omnigent_activities.omnigent_admit_scheduled_occurrence_plan_activity, {
                    "workflowId": wf_id, "initialParameters": parameters, "scheduledFor": when.isoformat(),
                })
        for i in range(12):
            assert await tick(start + timedelta(minutes=5*i)) == {"disposition": "deferred", "reason": "auth_invalid"}
        compiler.assert_not_awaited(); link.assert_not_awaited()
        async with sessions() as session:
            profile = await session.get(ManagedAgentProviderProfile, profile_ref)
            profile.enabled = True
            profile.auth_state = ProviderProfileAuthState.CONNECTED
            profile.disabled_reason = None
            profile.last_auth_method = ProviderProfileAuthMethod.OAUTH_VOLUME
            provider_profile_service.apply_oauth_connected_state(profile, mapping=provider_profile_service.get_first_party_oauth_profile(runtime, provider), validated_at=start)
            await session.commit()
            assert provider_profile_launch_ready(profile)
        assert await tick(start + timedelta(minutes=60)) == expected
        compiler.assert_awaited_once(); link.assert_awaited_once()
        async with sessions() as session:
            definition = await session.get(RecurringWorkflowDefinition, definition_id)
            assert definition.provider_readiness_wait["count"] == 12
            assert definition.provider_readiness_wait["waiting"] is False
            assert definition.enabled and definition.cron == "*/5 * * * *"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event, reason",
    [
        ({"observation": "unavailable"}, "observation_unavailable"),
        ({"observation": "confirmed", "providerErrorClass": "rate_limit"}, "quota_wait"),
        ({"observation": "confirmed", "providerErrorClass": "capacity"}, "capacity_wait"),
    ],
)
async def test_native_occurrence_recovers_ready_api_key_despite_old_probe(
    tmp_path, monkeypatch, event, reason
):
    from dataclasses import replace
    from temporalio.testing import ActivityEnvironment
    from api_service.db import base
    from api_service.db.models import ProviderCredentialSource, ProviderProfileAuthState, RuntimeMaterializationMode
    from api_service.services import omnigent_execution_plan_service
    from api_service.services.provider_profile_readiness import (
        provider_profile_launch_ready, provider_profile_readiness_reason,
    )
    from moonmind.provider_profiles.isolation_policy import derive_isolation_policy
    from moonmind.security.acting_owner import acting_owner
    from moonmind.security.resource_owner import OPERATOR_OWNER_ID
    from moonmind.workflows.temporal.activities import omnigent_activities
    from moonmind.workflows.temporal.artifacts import TemporalArtifactService, LocalTemporalArtifactStore

    profile_ref = "codex-api-key"
    parameters = {
        "agentProfileSnapshot": {"providerProfileRef": profile_ref},
        "omnigentExecutionPlan": {"planRef": "retained-plan"},
    }
    start = datetime(2026, 12, 20, tzinfo=UTC)
    expected = {"disposition": "recorded", "reason": "retained plan"}
    compiler = AsyncMock(return_value=expected)
    link = AsyncMock()
    monkeypatch.setattr(omnigent_execution_plan_service, "readmit_frozen_execution_plan", compiler)
    monkeypatch.setattr(omnigent_activities, "_link_execution_plan_inputs", link)
    monkeypatch.setattr(TemporalArtifactService, "readmit_scheduled_inputs", AsyncMock(return_value={"initial_parameters": parameters}))
    monkeypatch.setattr(TemporalArtifactService, "_build_store_from_settings", staticmethod(lambda: LocalTemporalArtifactStore(tmp_path / "artifacts")))
    async with recurring_db(tmp_path) as sessions:
        monkeypatch.setattr(base, "async_session_maker", sessions)
        async with sessions() as session:
            definition = RecurringWorkflowDefinition(
                id=uuid4(), name="API-key scheduled coding", cron="*/5 * * * *", timezone="UTC",
                owner_id=OPERATOR_OWNER_ID, enabled=True,
                target={"initialParameters": parameters}, policy={},
            )
            isolation = derive_isolation_policy(
                runtime_id="codex_cli", provider_id="openai", authentication_method="api_key",
                credential_source="secret_ref", runtime_materialization_mode="api_key_env",
            )
            assert isolation is not None
            profile = ManagedAgentProviderProfile(
                profile_id=profile_ref, capacity_scope_ref=f"provider-profile:{profile_ref}",
                runtime_id="codex_cli", provider_id="openai",
                credential_source=ProviderCredentialSource.SECRET_REF,
                runtime_materialization_mode=RuntimeMaterializationMode.API_KEY_ENV,
                secret_refs={"openai_api_key": "env://OPENAI_API_KEY"},
                env_template={"OPENAI_API_KEY": {"from_secret_ref": "openai_api_key"}},
                clear_env_keys=list(isolation.keys),
                enabled=True, auth_state=ProviderProfileAuthState.CONNECTED,
                max_parallel_runs=1, cooldown_after_429_seconds=30,
                command_behavior={"auth_readiness": {"launch_ready": False, "providerFailure": event}},
            )
            session.add_all([definition, profile])
            await session.commit()
            definition_id = definition.id
            assert not provider_profile_launch_ready(profile)
            assert provider_profile_readiness_reason(profile) == reason

        async def tick(when):
            wf_id = f"mm:{definition_id}-{when.isoformat().replace('+00:00', 'Z')}"
            env = ActivityEnvironment()
            env.info = replace(env.info, workflow_id=wf_id, workflow_run_id=str(uuid4()))
            with acting_owner(OPERATOR_OWNER_ID):
                return await env.run(omnigent_activities.omnigent_admit_scheduled_occurrence_plan_activity, {
                    "workflowId": wf_id, "initialParameters": parameters, "scheduledFor": when.isoformat(),
                })

        assert await tick(start) == {"disposition": "deferred", "reason": reason}
        compiler.assert_not_awaited()
        link.assert_not_awaited()
        async with sessions() as session:
            profile = await session.get(ManagedAgentProviderProfile, profile_ref)
            # A stale probe can coexist with current launch authority. No
            # credential reconnection or later OAuth validation may be available
            # for this API-key profile.
            profile.command_behavior = {"auth_readiness": {"launch_ready": True, "providerFailure": event}}
            await session.commit()
            assert provider_profile_launch_ready(profile)
            assert provider_profile_readiness_reason(profile, launch_ready=True) == reason

        assert await tick(start + timedelta(minutes=5)) == expected
        compiler.assert_awaited_once()
        link.assert_awaited_once()
        async with sessions() as session:
            definition = await session.get(RecurringWorkflowDefinition, definition_id)
            assert definition.provider_readiness_wait["count"] == 1
            assert definition.provider_readiness_wait["waiting"] is False
            assert definition.enabled
