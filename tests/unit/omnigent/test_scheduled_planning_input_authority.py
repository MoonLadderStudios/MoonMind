"""A Temporal-started occurrence can consume its immutable authored inputs."""

import hashlib
import json
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import select

from api_service.db import base as db_base
from api_service.db.models import (
    ManagedAgentProviderProfile,
    TemporalArtifact,
    TemporalArtifactLink,
)
from api_service.services import omnigent_execution_plan_service as plan_service
from api_service.services.recurring_workflows_service import RecurringWorkflowsService
from moonmind.omnigent.bridge_artifacts import link_verified_execution_plan_inputs
from moonmind.omnigent.harness_platform.planner import compile_execution_plan
from moonmind.omnigent.harness_platform.stores import DbExecutionPlanStore
from moonmind.schemas.agent_runtime_models import OmnigentExecutionPlanBinding
from moonmind.workflows.temporal.activities import omnigent_activities
from moonmind.workflows.temporal.activity_catalog import (
    TemporalActivityCatalog,
    build_default_activity_catalog,
)
from moonmind.workflows.temporal.activity_runtime import (
    TemporalPlanActivities,
    build_activity_bindings,
)
from moonmind.workflows.temporal.artifacts import (
    TemporalArtifactActivities,
    TemporalArtifactAuthorizationError,
    TemporalArtifactError,
    TemporalArtifactRepository,
    TemporalArtifactService,
)
from moonmind.workflows.temporal.worker_runtime import _build_runtime_planner
from moonmind.workflows.temporal.workflows import run as run_module
from tests.artifact_access import access_for_test
from tests.unit.omnigent import test_admitted_input_authority as authority_fixtures
from tests.unit.omnigent.test_admitted_input_authority import _put, _skill_set
from tests.unit.omnigent.test_plan_and_realizer_dispatch import _codex_plan_inputs

pytestmark = pytest.mark.asyncio
OWNER = "00000000-0000-0000-0000-000000000000"
DEFINITION = UUID("a81dd46f-d6a2-4b70-96bf-7943dba4b846")
WORKFLOW = f"mm:{DEFINITION}-2026-10-23T20:48:17Z"
RUN = "scheduled-run"
artifacts = authority_fixtures.artifacts
auth_mode = authority_fixtures.auth_mode


async def _schedule(sessions, *, include_parameter_input=True, omit_pointer=None):
    """Use the schedule action producer and durable plan/artifact stores."""
    input_id = await _put(
        sessions,
        b'{"instructions":"Inspect the repository"}',
        owner=OWNER,
        workflow_id=None,
        link_type="",
        content_type="application/json",
    )
    plan_id = await _put(
        sessions,
        b'{"saved":"plan"}',
        owner=OWNER,
        workflow_id=None,
        link_type="",
        content_type="application/json",
    )
    target = {
        "workflowType": "MoonMind.UserWorkflow",
        "inputArtifactRef": input_id,
        "planArtifactRef": plan_id,
        "initialParameters": {
            "targetRuntime": "omnigent",
            "inputArtifactRef": input_id,
            "repository": "MoonLadderStudios/Tactics",
            "task": {"tool": {"type": "skill", "name": "auto"}},
        },
    }
    if not include_parameter_input:
        target["initialParameters"].pop("inputArtifactRef")
    if omit_pointer:
        target.pop(omit_pointer)
    frozen = json.dumps(
        {
            "snapshotVersion": "original-task-input/v1",
            "source": {"kind": "schedule", "definitionId": str(DEFINITION)},
            "target": target,
        }
    ).encode()
    snapshot_id = await _put(
        sessions,
        frozen,
        owner=OWNER,
        workflow_id=None,
        link_type="",
        content_type="application/json",
        metadata={"artifact_class": "original_task_input_snapshot"},
    )
    skills = await _skill_set(sessions, tag="scheduled", owner=OWNER, workflow_id=None)
    inputs = _codex_plan_inputs()
    inputs["resolved_skills"] = {
        "resolvedSkillSetRef": f"artifact:{skills.manifest_id}",
        "resolvedSkillSetDigest": skills.manifest_digest,
        "skillDeliveryRef": "skill-delivery:sha256:" + "b" * 64,
    }
    digest = "sha256:" + hashlib.sha256(frozen).hexdigest()
    inputs["execution_authority"] = {
        "authoredRequestRef": f"artifact:{snapshot_id}",
        "authoredRequestDigest": digest,
        "taskInputSnapshotRef": f"artifact:{snapshot_id}",
        "taskInputSnapshotDigest": digest,
        **{
            key: "policy:retained"
            for key in (
                "repositoryIntentRef",
                "continuationPolicyRef",
                "remediationPolicyRef",
                "checkpointPolicyRef",
                "publicationPolicyRef",
                "timingPolicyRef",
                "failurePolicyRef",
            )
        },
    }
    plan = await DbExecutionPlanStore(sessions).persist(
        compile_execution_plan(**inputs)
    )
    plan_bytes = json.dumps(
        plan.model_dump(mode="json", by_alias=True),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    envelope_id = await _put(
        sessions,
        plan_bytes,
        owner=OWNER,
        workflow_id=None,
        link_type="",
        content_type="application/json",
        metadata={"artifact_class": "omnigent.execution_plan"},
    )
    binding = OmnigentExecutionPlanBinding(
        planRef=plan.planRef,
        planDigest=plan.planRef.removeprefix("omnigent-execution-plan:"),
        planArtifactRef=f"artifact:{envelope_id}",
        taskInputSnapshotRef=f"artifact:{snapshot_id}",
        taskInputSnapshotDigest=digest,
    )
    target["initialParameters"]["omnigentExecutionPlan"] = binding.model_dump(
        mode="json", by_alias=True
    )
    _, action = RecurringWorkflowsService(None)._workflow_bundle_for_target(
        definition_id=DEFINITION,
        name="Codex Tactics Search",
        owner_user_id=None,
        target_payload=target,
    )
    return SimpleNamespace(
        action=action,
        input_id=input_id,
        plan_id=plan_id,
        snapshot_id=snapshot_id,
        binding=binding,
        skills=skills,
        compile_inputs=inputs,
    )


def _activity_context(monkeypatch, sessions, *, start):
    monkeypatch.setattr(db_base, "async_session_maker", sessions)
    monkeypatch.setattr(omnigent_activities.activity, "in_activity", lambda: True)
    monkeypatch.setattr(
        omnigent_activities.activity,
        "info",
        lambda: SimpleNamespace(
            workflow_id=WORKFLOW,
            workflow_run_id=RUN,
            namespace="default",
        ),
    )

    async def top_level_run():
        return SimpleNamespace(parent_id=None, search_attributes={})

    monkeypatch.setattr(
        omnigent_activities.activity,
        "client",
        lambda: SimpleNamespace(
            get_workflow_handle=lambda _: SimpleNamespace(describe=top_level_run)
        ),
    )

    from copy import deepcopy

    from moonmind.workflows.temporal.client import TemporalClientAdapter

    # This is the immutable start transport, not the Activity's mutable plan
    # parameters. Legacy actions have no revision root and gain no raw grant.
    original = deepcopy(start)

    async def original_start(self, workflow_id, *, run_id):
        assert workflow_id == WORKFLOW and run_id == RUN
        return deepcopy(original)

    async def client(self):
        return SimpleNamespace(namespace="default")

    monkeypatch.setattr(
        TemporalClientAdapter, "read_scheduled_workflow_start_input", original_start
    )
    monkeypatch.setattr(TemporalClientAdapter, "get_client", client)


async def _admit(action, *, workflow_id=WORKFLOW, admission="scheduled"):
    admit = (
        omnigent_activities.omnigent_admit_step_successor_plan_activity
        if admission == "step-successor"
        else omnigent_activities.omnigent_admit_scheduled_occurrence_plan_activity
    )
    return await admit(
        {
            "workflowId": workflow_id,
            "initialParameters": action["initial_parameters"],
        }
    )


async def test_scheduled_admission_reaches_real_planner_and_retained_plan(
    artifacts, monkeypatch
):
    saved = await _schedule(artifacts)
    _activity_context(monkeypatch, artifacts, start=saved.action)
    async with artifacts() as session:
        service = TemporalArtifactService(TemporalArtifactRepository(session))
        with pytest.raises(TemporalArtifactAuthorizationError):
            await service.read(
                artifact_id=saved.input_id,
                access=access_for_test(f"workflow:{WORKFLOW}"),
            )
    await _admit(saved.action)
    await _admit(saved.action)  # Activity retry must reuse the same grants.
    async with artifacts() as session:
        service = TemporalArtifactService(TemporalArtifactRepository(session))
        planner = TemporalPlanActivities(
            artifact_service=service, planner=_build_runtime_planner()
        )
        result = await planner.plan_generate(
            principal=f"workflow:{WORKFLOW}",
            inputs_ref=saved.action["input_artifact_ref"],
            parameters=saved.action["initial_parameters"],
        )
        assert result.plan_ref.artifact_id
        _, retained = await service.read(
            artifact_id=saved.plan_id, access=access_for_test(f"workflow:{WORKFLOW}")
        )
        assert json.loads(retained) == {"saved": "plan"}
        _, manifest = await service.read(
            artifact_id=saved.skills.manifest_id,
            access=access_for_test(f"workflow:{WORKFLOW}"),
        )
        assert json.loads(manifest)["skills"][0]["content_ref"] == saved.skills.body_id
        _, skill_body = await service.read(
            artifact_id=saved.skills.body_id,
            access=access_for_test(f"workflow:{WORKFLOW}"),
        )
        assert skill_body == saved.skills.body
        with pytest.raises(TemporalArtifactAuthorizationError):
            await service.read(
                artifact_id=saved.input_id, access=access_for_test("workflow:unrelated")
            )
        links = (
            (
                await session.execute(
                    select(TemporalArtifactLink).where(
                        TemporalArtifactLink.artifact_id.in_(
                            [saved.input_id, saved.plan_id]
                        )
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(links) == 2
        assert {(link.workflow_id, link.run_id) for link in links} == {(WORKFLOW, RUN)}


async def test_verified_recovery_keeps_schedule_inputs_with_new_workflow_id(artifacts):
    saved = await _schedule(artifacts)
    recovery_id = "mm:authorized-recovery"
    async with artifacts() as session:
        service = TemporalArtifactService(TemporalArtifactRepository(session))
        with pytest.raises(TemporalArtifactAuthorizationError):
            await service.read(
                artifact_id=saved.input_id,
                access=access_for_test(f"workflow:{recovery_id}"),
            )
    plan = await DbExecutionPlanStore(artifacts).load(saved.binding.plan_ref)
    await link_verified_execution_plan_inputs(
        session_factory=artifacts,
        plan=plan,
        binding=saved.binding,
        workflow_id=recovery_id,
        run_id="recovery-run",
        access=access_for_test("workflow:" + recovery_id),
    )
    async with artifacts() as session:
        service = TemporalArtifactService(TemporalArtifactRepository(session))
        _, body = await service.read(
            artifact_id=saved.input_id,
            access=access_for_test(f"workflow:{recovery_id}"),
        )
        assert json.loads(body)["instructions"] == "Inspect the repository"
        with pytest.raises(TemporalArtifactAuthorizationError):
            await service.read(
                artifact_id=saved.input_id, access=access_for_test("workflow:unrelated")
            )


async def test_scheduled_admission_uses_temporal_identity_without_a_name_convention(
    artifacts, monkeypatch
):
    saved = await _schedule(artifacts)
    _activity_context(monkeypatch, artifacts, start=saved.action)
    workflow_id = "retained:schedule:occurrence"
    monkeypatch.setattr(
        omnigent_activities.activity,
        "info",
        lambda: SimpleNamespace(
            workflow_id=workflow_id,
            workflow_run_id=RUN,
            namespace="default",
        ),
    )
    await _admit(saved.action, workflow_id=workflow_id)
    async with artifacts() as session:
        service = TemporalArtifactService(TemporalArtifactRepository(session))
        _, body = await service.read(
            artifact_id=saved.input_id,
            access=access_for_test(f"workflow:{workflow_id}"),
        )
        assert json.loads(body)["instructions"] == "Inspect the repository"


@pytest.mark.parametrize("admission", ["scheduled", "step-successor"])
@pytest.mark.parametrize("auth_mode", ["oidc", "disabled"])
async def test_fresh_admission_links_new_skillset_before_workflow_consumer(
    artifacts, monkeypatch, admission, auth_mode
):
    saved = await _schedule(artifacts)
    _activity_context(monkeypatch, artifacts, start=saved.action)
    async with artifacts() as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id="codex", runtime_id="codex_cli", provider_id="openai"
            )
        )
        await session.commit()
    parameters = saved.action["initial_parameters"]
    parameters["agentProfileSnapshot"] = {"providerProfileRef": "codex"}
    fresh_skills = await _skill_set(
        artifacts, tag="new-installed-runtime", owner=OWNER, workflow_id=None
    )

    async def compile_installed_runtime(**kwargs):
        # Simulate installed-host selection, retaining the real plan compiler,
        # immutable authority, artifact serialization and durable plan store.
        assert kwargs["binding"] == saved.binding
        inputs = {
            **saved.compile_inputs,
            "resolved_skills": {
                **saved.compile_inputs["resolved_skills"],
                "resolvedSkillSetRef": f"artifact:{fresh_skills.manifest_id}",
                "resolvedSkillSetDigest": fresh_skills.manifest_digest,
            },
        }
        plan = await DbExecutionPlanStore(artifacts).persist(
            compile_execution_plan(**inputs)
        )
        body = json.dumps(
            plan.model_dump(mode="json", by_alias=True),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
        plan_id = await _put(
            artifacts,
            body,
            owner=OWNER,
            workflow_id=None,
            link_type="",
            metadata={"artifact_class": "omnigent.execution_plan"},
        )
        binding = saved.binding.model_copy(
            update={
                "plan_ref": plan.planRef,
                "plan_digest": plan.planRef.removeprefix("omnigent-execution-plan:"),
                "plan_artifact_ref": f"artifact:{plan_id}",
            }
        )
        return plan_service.PersistedOmnigentExecutionPlan(
            artifact_access=kwargs["access"],
            envelope=plan,
            binding=binding,
            artifact_refs=(plan_id,),
            resolved_skillset_ref=fresh_skills.manifest_id,
            resolved_skillset_digest=fresh_skills.manifest_digest,
        )

    monkeypatch.setattr(
        plan_service, "compile_frozen_execution_plan", compile_installed_runtime
    )
    admitted = await _admit(saved.action, admission=admission)
    assert admitted["disposition"] == "admitted"
    await _admit(saved.action, admission=admission)  # Lost Activity acknowledgements.
    workflow = run_module.MoonMindRunWorkflow()
    workflow._original_input_payload = {"initial_parameters": dict(parameters)}
    workflow._adopt_admitted_execution_plan(parameters, admitted, subject=admission)
    assert parameters["resolvedSkillsetRef"] == fresh_skills.manifest_id
    assert parameters["omnigentExecutionPlan"] != saved.binding.model_dump(
        mode="json", by_alias=True
    )
    monkeypatch.setattr(
        run_module.workflow, "info", lambda: SimpleNamespace(workflow_id=WORKFLOW)
    )
    monkeypatch.setattr(run_module.workflow, "patched", lambda _: True)
    async with artifacts() as session:
        service = TemporalArtifactService(TemporalArtifactRepository(session))
        catalog = build_default_activity_catalog()
        selected = TemporalActivityCatalog(
            activities=tuple(
                a for a in catalog.activities if a.activity_type == "artifact.read"
            ),
            fleets=catalog.fleets,
        )
        (binding,) = build_activity_bindings(
            selected, artifact_activities=TemporalArtifactActivities(service)
        )
        reads = []

        async def execute(name, request, **kwargs):
            reads.append(request.artifact_ref)
            assert name == "artifact.read"
            return await binding.handler(request)

        monkeypatch.setattr(run_module, "execute_typed_activity", execute)
        result = await workflow._resolve_agent_node_skillset_ref(
            task_skills=None,
            node_inputs={"selectedSkill": "admitted-skill"},
            node_id="assess",
            existing_skillset_ref=parameters["resolvedSkillsetRef"],
        )
        assert result == fresh_skills.manifest_id
        assert len(reads) == 1
        planner = TemporalPlanActivities(
            artifact_service=service, planner=_build_runtime_planner()
        )
        assert (
            await planner.plan_generate(
                principal=f"workflow:{WORKFLOW}",
                inputs_ref=saved.input_id,
                parameters=parameters,
            )
        ).plan_ref.artifact_id
        _, body = await service.read(
            artifact_id=fresh_skills.body_id,
            access=access_for_test(f"workflow:{WORKFLOW}"),
        )
        assert body == fresh_skills.body
        for artifact_id in (fresh_skills.manifest_id, fresh_skills.body_id):
            with pytest.raises(TemporalArtifactAuthorizationError):
                await service.read(
                    artifact_id=artifact_id,
                    access=access_for_test("workflow:unrelated"),
                )
            artifact = await session.get(TemporalArtifact, artifact_id)
            assert artifact.created_by_principal == OWNER
            links = await service._repository.list_links(artifact_id)
            assert len(links) == 1
            assert (links[0].namespace, links[0].workflow_id, links[0].run_id) == (
                "default",
                WORKFLOW,
                RUN,
            )


async def test_step_successor_rejects_a_different_workflow_before_compiling(
    artifacts, monkeypatch
):
    from unittest.mock import AsyncMock

    saved = await _schedule(artifacts)
    _activity_context(monkeypatch, artifacts, start=saved.action)
    readmit = AsyncMock(return_value={"disposition": "recorded"})
    monkeypatch.setattr(plan_service, "readmit_frozen_execution_plan", readmit)

    with pytest.raises(ValueError, match="workflow identity"):
        await _admit(saved.action, workflow_id="unrelated", admission="step-successor")
    readmit.assert_not_awaited()


@pytest.mark.parametrize("missing_plan", [False, True])
async def test_successor_cannot_return_a_plan_without_verified_input_grants(
    artifacts, monkeypatch, missing_plan
):
    from copy import deepcopy
    from unittest.mock import AsyncMock

    from moonmind.omnigent import bridge_artifacts

    saved = await _schedule(artifacts)
    _activity_context(monkeypatch, artifacts, start=saved.action)
    parameters = deepcopy(saved.action["initial_parameters"])
    monkeypatch.setattr(
        plan_service,
        "readmit_frozen_execution_plan",
        AsyncMock(
            return_value={
                "disposition": "admitted",
                "omnigentExecutionPlan": saved.binding.model_dump(
                    mode="json", by_alias=True
                ),
                "resolvedSkillsetRef": saved.skills.manifest_id,
            }
        ),
    )
    if missing_plan:
        monkeypatch.setattr(DbExecutionPlanStore, "load", AsyncMock(return_value=None))
    else:
        monkeypatch.setattr(
            bridge_artifacts,
            "link_verified_execution_plan_inputs",
            AsyncMock(side_effect=TemporalArtifactError("input linkage failed")),
        )

    with pytest.raises(
        (ValueError, TemporalArtifactError), match="unavailable|linkage failed"
    ):
        await _admit(saved.action, admission="step-successor")
    assert saved.action["initial_parameters"] == parameters
    async with artifacts() as session:
        assert not (await session.scalars(select(TemporalArtifactLink))).all()


@pytest.mark.parametrize(
    "corruption",
    [
        "body",
        "binding",
        "wrong-input",
        "wrong-workflow",
        "unreadable",
        "plan-pointer",
        "definition",
    ],
)
async def test_scheduled_admission_refuses_changed_authority(
    artifacts, monkeypatch, corruption
):
    saved = await _schedule(artifacts)
    _activity_context(monkeypatch, artifacts, start=saved.action)
    if corruption == "body":
        async with artifacts() as session:
            service = TemporalArtifactService(TemporalArtifactRepository(session))
            artifact = await session.get(TemporalArtifact, saved.snapshot_id)
            # Corrupt the original bytes while leaving their recorded digest intact.
            service._store.read_path(artifact.storage_key).write_bytes(b"{}")
    elif corruption == "binding":
        saved.action["initial_parameters"]["omnigentExecutionPlan"][
            "taskInputSnapshotDigest"
        ] = ("sha256:" + "f" * 64)
    elif corruption == "wrong-input":
        saved.action["initial_parameters"]["inputArtifactRef"] = "art_unrelated"
    elif corruption == "unreadable":
        async with artifacts() as session:
            artifact = await session.get(TemporalArtifact, saved.snapshot_id)
            from api_service.db.models import TemporalArtifactStatus

            artifact.status = TemporalArtifactStatus.DELETED
            await session.commit()
    elif corruption == "plan-pointer":
        saved.action["initial_parameters"]["omnigentExecutionPlan"][
            "planArtifactRef"
        ] = saved.input_id
    elif corruption == "definition":
        saved.action["initial_parameters"]["system"]["recurrence"][
            "definitionId"
        ] = "another-definition"
    else:
        monkeypatch.setattr(
            omnigent_activities.activity,
            "info",
            lambda: SimpleNamespace(
                workflow_id="workflow:unrelated",
                workflow_run_id=RUN,
                namespace="default",
            ),
        )
    with pytest.raises(
        (ValueError, RuntimeError, TemporalArtifactError),
        match="authority|snapshot|workflow|input",
    ):
        await _admit(saved.action)
    async with artifacts() as session:
        links = (
            (
                await session.execute(
                    select(TemporalArtifactLink).where(
                        TemporalArtifactLink.artifact_id == saved.input_id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert links == []


@pytest.mark.parametrize("target", ["input", "manifest"])
@pytest.mark.parametrize("protection", ["quarantined", "restricted"])
async def test_admission_does_not_bypass_protected_raw_inputs(
    artifacts, monkeypatch, target, protection
):
    saved = await _schedule(artifacts)
    _activity_context(monkeypatch, artifacts, start=saved.action)
    artifact_id = saved.input_id if target == "input" else saved.skills.manifest_id
    await authority_fixtures._protect(artifacts, artifact_id, protection)
    if target == "input" and protection == "restricted":
        # A retained legacy start has no raw admission receipt. It may retain
        # metadata planning rights, but cannot gain raw source access.
        from moonmind.workflows.temporal.client import TemporalClientAdapter
        async def original_start(self, workflow_id, *, run_id):
            return saved.action
        async def client(self):
            return SimpleNamespace(namespace="default")
        monkeypatch.setattr(TemporalClientAdapter, "read_scheduled_workflow_start_input", original_start)
        monkeypatch.setattr(TemporalClientAdapter, "get_client", client)
        await _admit(saved.action)
    else:
        with pytest.raises(
            (RuntimeError, TemporalArtifactError), match="quarantined|restricted"
        ):
            await _admit(saved.action)
    async with artifacts() as session:
        service = TemporalArtifactService(TemporalArtifactRepository(session))
        # Rejected inputs never acquire grants; an admitted restricted root
        # still enforces the execution's raw-byte policy at the reader.
        admitted = target == "input" and protection == "restricted"
        if not admitted:
            assert not (
                await session.scalars(
                    select(TemporalArtifactLink).where(
                        TemporalArtifactLink.workflow_id == WORKFLOW
                    )
                )
            ).all()
        with pytest.raises(
            TemporalArtifactAuthorizationError,
            match="restricted" if admitted else "cannot read",
        ):
            await TemporalArtifactActivities(service).artifact_read(
                {
                    "principal": f"workflow:{WORKFLOW}",
                    "artifact_ref": artifact_id,
                }
            )


async def test_recorded_scope_survives_creator_provenance_change(
    artifacts, monkeypatch
):
    saved = await _schedule(artifacts)
    _activity_context(monkeypatch, artifacts, start=saved.action)
    async with artifacts() as session:
        artifact = await session.get(TemporalArtifact, saved.snapshot_id)
        artifact.created_by_principal = "workflow:unrelated"
        await session.commit()
    await _admit(saved.action)
    async with artifacts() as session:
        service = TemporalArtifactService(TemporalArtifactRepository(session))
        assert (
            await service.read(
                artifact_id=saved.input_id,
                access=access_for_test(f"workflow:{WORKFLOW}"),
            )
        )[1]
        with pytest.raises(TemporalArtifactAuthorizationError):
            await service.read(
                artifact_id=saved.snapshot_id,
                access=access_for_test("workflow:unrelated"),
            )


async def test_initial_plan_admission_delegates_selected_restricted_inputs(artifacts):
    from api_service.db.models import TemporalArtifactRedactionLevel

    saved = await _schedule(artifacts)
    async with artifacts() as session:
        for ref in (saved.input_id, saved.plan_id):
            artifact = await session.get(TemporalArtifact, ref)
            artifact.redaction_level = TemporalArtifactRedactionLevel.RESTRICTED
        await session.commit()
    plan = await DbExecutionPlanStore(artifacts).load(saved.binding.plan_ref)
    await link_verified_execution_plan_inputs(
        session_factory=artifacts,
        plan=plan,
        binding=saved.binding,
        workflow_id="mm:admitted-direct-inputs",
        run_id="run",
        access=access_for_test(OWNER),
    )
    async with artifacts() as session:
        service = TemporalArtifactService(TemporalArtifactRepository(session))
        for ref in (saved.input_id, saved.plan_id):
            await service.read(
                artifact_id=ref,
                access=access_for_test("workflow:mm:admitted-direct-inputs"),
            )
        with pytest.raises(TemporalArtifactAuthorizationError):
            await service.read(
                artifact_id=saved.input_id, access=access_for_test("workflow:foreign")
            )


async def _saved_plan_revision(artifacts, pointer, *, omit_pointer=None):
    from api_service.db.models import TemporalArtifactRedactionLevel

    saved = await _schedule(
        artifacts,
        include_parameter_input=pointer == "parameter-input",
        omit_pointer=omit_pointer,
    )
    selected = saved.plan_id if pointer == "top-plan" else saved.input_id
    target = {
        "workflowType": "MoonMind.UserWorkflow",
        "inputArtifactRef": saved.input_id,
        "planArtifactRef": saved.plan_id,
        "initialParameters": saved.action["initial_parameters"],
    }
    if omit_pointer:
        target.pop(omit_pointer)
    async with artifacts() as session:
        artifact = await session.get(TemporalArtifact, selected)
        artifact.redaction_level = TemporalArtifactRedactionLevel.RESTRICTED
        await session.commit()
        owner = RecurringWorkflowsService(session)
        root = await owner._retain_target_artifacts(
            target, definition_id=DEFINITION, access=access_for_test(OWNER)
        )
        _, action = owner._workflow_bundle_for_target(
            definition_id=DEFINITION,
            name="Saved",
            owner_user_id=None,
            target_payload=target,
            input_artifact_root_id=root,
        )
        await session.commit()
    return saved, action, root, selected


@pytest.mark.parametrize("pointer", ["parameter-input", "top-input", "top-plan"])
async def test_saved_plan_revision_delegates_restricted_input_to_actual_occurrence(
    artifacts, monkeypatch, pointer
):
    saved, action, _root, selected = await _saved_plan_revision(artifacts, pointer)
    _activity_context(monkeypatch, artifacts, start=action)
    await _admit(action)
    await _admit(action)
    async with artifacts() as session:
        service = TemporalArtifactService(TemporalArtifactRepository(session))
        _, body = await service.read(
            artifact_id=saved.input_id, access=access_for_test(f"workflow:{WORKFLOW}")
        )
        assert json.loads(body)["instructions"] == "Inspect the repository"
        _, plan_body = await service.read(
            artifact_id=saved.plan_id, access=access_for_test(f"workflow:{WORKFLOW}")
        )
        assert json.loads(plan_body) == {"saved": "plan"}
        result = await TemporalPlanActivities(
            artifact_service=service, planner=_build_runtime_planner()
        ).plan_generate(
            principal=f"workflow:{WORKFLOW}",
            inputs_ref=action["input_artifact_ref"],
            parameters=action["initial_parameters"],
        )
        assert result.plan_ref.artifact_id
        with pytest.raises(TemporalArtifactAuthorizationError):
            await service.read(
                artifact_id=selected, access=access_for_test("workflow:unrelated")
            )


@pytest.mark.parametrize("omitted", ["inputArtifactRef", "planArtifactRef"])
async def test_saved_revision_does_not_readmit_omitted_top_level_pointer(
    artifacts, monkeypatch, omitted
):
    pointer = "top-plan" if omitted == "inputArtifactRef" else "top-input"
    saved, action, _root, selected = await _saved_plan_revision(
        artifacts, pointer, omit_pointer=omitted
    )
    _activity_context(monkeypatch, artifacts, start=action)
    await _admit(action)
    async with artifacts() as session:
        service = TemporalArtifactService(TemporalArtifactRepository(session))
        access = access_for_test(f"workflow:{WORKFLOW}")
        assert (await service.read(artifact_id=selected, access=access))[1]
        omitted_ref = saved.input_id if omitted == "inputArtifactRef" else saved.plan_id
        with pytest.raises(TemporalArtifactAuthorizationError):
            await service.read(artifact_id=omitted_ref, access=access)


@pytest.mark.parametrize("pointer", ["top-input", "top-plan"])
@pytest.mark.parametrize(
    "fault",
    [
        "revoked",
        "expired",
        "corrupt",
        "quarantined",
        "unselected",
        "forged-root",
        "revoked-retry",
        "corrupt-retry",
    ],
)
async def test_top_level_schedule_readmission_checks_current_saved_authority(
    artifacts, monkeypatch, pointer, fault
):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import delete

    from moonmind.workflows.temporal.schedule_mapping import scheduled_input_scope

    _saved, action, root, selected = await _saved_plan_revision(artifacts, pointer)
    if fault.endswith("-retry"):
        _activity_context(monkeypatch, artifacts, start=action)
        await _admit(action)
    async with artifacts() as session:
        service = TemporalArtifactService(TemporalArtifactRepository(session))
        item = await session.get(TemporalArtifact, selected)
        if fault.startswith("revoked"):
            await session.execute(
                delete(TemporalArtifactLink).where(
                    TemporalArtifactLink.artifact_id == selected,
                    TemporalArtifactLink.workflow_id
                    == scheduled_input_scope(DEFINITION, root),
                    TemporalArtifactLink.link_type == "input.artifact.raw",
                )
            )
        elif fault == "expired":
            item.expires_at = datetime.now(UTC) - timedelta(days=1)
            (await session.get(TemporalArtifact, root)).expires_at = item.expires_at
        elif fault.startswith("corrupt"):
            service._store.write_bytes(
                item.storage_key, b"Changed source", content_type="application/json"
            )
        elif fault == "quarantined":
            item.metadata_json = {**(item.metadata_json or {}), "quarantine": True}
        await session.commit()
    if fault in {"unselected", "forged-root"}:
        foreign = await _put(
            artifacts,
            b"{}",
            owner=OWNER,
            workflow_id=None,
            link_type="",
            content_type="application/json",
        )
        if fault == "unselected":
            key = (
                "input_artifact_ref" if pointer == "top-input" else "plan_artifact_ref"
            )
            action[key] = foreign
        else:
            action["scheduled_input_artifact_ref"] = foreign
    _activity_context(monkeypatch, artifacts, start=action)
    with pytest.raises((ValueError, TemporalArtifactError)):
        await _admit(action)
    if not fault.endswith("-retry"):
        async with artifacts() as session:
            assert not (
                await session.scalars(
                    select(TemporalArtifactLink).where(
                        TemporalArtifactLink.workflow_id == WORKFLOW,
                        TemporalArtifactLink.link_type == "input.artifact.raw",
                    )
                )
            ).all()
