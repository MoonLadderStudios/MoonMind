from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.db import base as db_base
from api_service.db.models import Base, Preset
from api_service.main import startup_event
from api_service.services.presets.catalog import PresetCatalogService

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]

@pytest.mark.asyncio
async def test_startup_seeds_default_task_templates(provider_env_keys, tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path}/test.db"
    db_base.DATABASE_URL = db_url
    db_base.engine = create_async_engine(db_url, future=True)
    db_base.async_session_maker = sessionmaker(
        db_base.engine, class_=AsyncSession, expire_on_commit=False
    )
    async with db_base.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    with (patch("api_service.main._initialize_operator_admission"),):
        await startup_event()

    async with db_base.async_session_maker() as session:
        for retired_slug in (
            "moonspec-orchestrate",
            "jira-orchestrate",
            "jira-breakdown-orchestrate",
            "github-issue-orchestrate",
            "github-issue-breakdown-orchestrate",
            "document-update-orchestrate",
        ):
            result = await session.execute(
                select(Preset).where(Preset.slug == retired_slug)
            )
            assert result.scalar_one_or_none() is None, retired_slug

        result = await session.execute(
            select(Preset)
            .where(
                Preset.slug == "jira-breakdown",
                Preset.scope_type.is_(None),
                Preset.scope_ref.is_(None),
            )

        )
        jira_template = result.scalar_one_or_none()
        assert jira_template is not None
        assert jira_template.title == "Breakdown and Jira Create"
        assert "jira_board_id" not in {
            item["name"] for item in jira_template.inputs_schema
        }
        assert [
            (step.get("skill") or step.get("tool"))["id"]
            for step in jira_template.steps
        ] == [
            "jira.load_preset_brief",
            "moonspec-breakdown",
            "story.create_jira_issues",
        ]
        jira_create_step = jira_template.steps[2]
        assert "Selected Jira board" not in jira_create_step["instructions"]
        assert "boardId" not in jira_create_step["storyOutput"]["jira"]

        result = await session.execute(
            select(Preset)
            .where(
                Preset.slug == "jira-implement",
                Preset.scope_type.is_(None),
                Preset.scope_ref.is_(None),
            )

        )
        jira_implement_template = result.scalar_one_or_none()
        assert jira_implement_template is not None
        implement_annotations = (
            jira_implement_template.annotations or {}
        )
        assert implement_annotations["inputSchema"]["required"] == ["jira_issue"]
        assert implement_annotations["inputSchema"]["properties"]["jira_issue"][
            "required"
        ] == ["key"]
        assert (
            implement_annotations["uiSchema"]["jira_issue"]["widget"]
            == "jira.issue-picker"
        )
        assert (
            implement_annotations["uiSchema"]["jira_issue"]["allowManualKeyEntry"]
            is True
        )
        assert (
            implement_annotations["inputSchema"]["properties"]["run_verify"]["type"]
            == "boolean"
        )
        assert (
            implement_annotations["inputSchema"]["properties"]["run_verify"]["default"]
            is False
        )
        assert implement_annotations["defaults"]["run_verify"] is False
        assert (
            implement_annotations.get("postMergeJiraCompletion") == "done_category"
        )
        raw_jira_implement_steps = jira_implement_template.steps
        assert raw_jira_implement_steps[1]["kind"] == "include"
        assert raw_jira_implement_steps[1]["slug"] == "issue-implement-assessment"
        assert raw_jira_implement_steps[4]["kind"] == "include"
        assert raw_jira_implement_steps[4]["slug"] == "issue-implement-work-pr"

        expanded_implement = await PresetCatalogService(session).expand_template(
            slug="jira-implement",
            inputs={
                "jira_issue": {"key": "MM-999"},
                "constraints": "",
                "run_verify": True,
            },
            context={"repository": "MoonLadderStudios/MoonMind"},
        )
        expanded_steps = expanded_implement["steps"]
        jira_implement_steps = [
            (step.get("skill") or step.get("tool"))["id"]
            for step in expanded_steps
        ]
        assert jira_implement_steps[0] == "jira.load_preset_brief"
        assert jira_implement_steps[1] == "moonspec-assess"
        assert jira_implement_steps[2] == "jira.check_blockers"
        assert jira_implement_steps[3] == "jira.update_issue_status"
        assert jira_implement_steps[-1] == "jira.update_issue_status"
        assert len(jira_implement_steps) == 9
        implement_step_titles = [step["title"] for step in expanded_steps]
        assert implement_step_titles[0] == "Load Jira preset brief"
        assert implement_step_titles[1] == "Assess existing implementation state"
        assert implement_step_titles[2] == "Check Jira blockers before implementation"
        assert implement_step_titles[3] == "Move Jira issue to In Progress"
        assert "Implement the issue" in implement_step_titles
        assert "Verify implementation" in implement_step_titles
        assert "Remediation loop controller" in implement_step_titles
        assert "Create pull request" in implement_step_titles
        assert implement_step_titles[-1] == "Finalize Jira status"
        implement_brief_step = expanded_steps[0]
        assert implement_brief_step["type"] == "tool"
        assert implement_brief_step["tool"]["id"] == "jira.load_preset_brief"
        assert implement_brief_step["tool"]["inputs"] == {
            "issueKey": "MM-999",
            "artifactPath": "artifacts/jira-implement-brief.json",
            "constraints": "",
        }
        implement_assessment_step = expanded_steps[1]
        assert implement_assessment_step["title"] == "Assess existing implementation state"
        implement_blocker_step = expanded_steps[2]
        assert implement_blocker_step["type"] == "tool"
        assert implement_blocker_step["tool"]["id"] == "jira.check_blockers"
        assert implement_blocker_step["tool"]["inputs"] == {
            "targetIssueKey": "MM-999",
            "assessmentArtifactPath": "artifacts/jira-implement-assessment.json",
            "blockerPreflight": {
                "targetIssueKey": "MM-999",
                "linkType": "Blocks",
            },
        }
        assert (
            "deterministic trusted Jira blocker preflight"
            in implement_blocker_step["instructions"]
        )
        assert (
            "FULLY_IMPLEMENTED" in implement_blocker_step["instructions"]
        )
        assert implement_assessment_step["skill"]["id"] == "moonspec-assess"
        assert implement_assessment_step["skill"]["args"] == {
            "issue_provider": "jira",
            "issue_ref": "MM-999",
            "completion_target_ref": "",
            "brief_artifact_path": "artifacts/jira-implement-brief.json",
            "assessment_artifact_path": "artifacts/jira-implement-assessment.json",
        }
        assert "immutable initial inspection" in " ".join(
            implement_assessment_step["instructions"].split()
        )
        assert "Follow the portable Skill" in implement_assessment_step["instructions"]
        assert (
            "artifacts/jira-implement-assessment.json"
            in implement_assessment_step["instructions"]
        )
        assert (
            "artifacts/jira-implement-brief.json"
            in implement_assessment_step["instructions"]
        )
        implement_in_progress_step = expanded_steps[3]
        assert implement_in_progress_step["title"] == "Move Jira issue to In Progress"
        assert implement_in_progress_step["type"] == "tool"
        assert implement_in_progress_step["tool"]["id"] == "jira.update_issue_status"
        assert implement_in_progress_step["tool"]["inputs"] == {
            "issueKey": "MM-999",
            "targetStatus": "In Progress",
            "assessmentArtifactPath": "artifacts/jira-implement-assessment.json",
        }
        assert (
            "FULLY_IMPLEMENTED" in implement_in_progress_step["instructions"]
        )
        assert (
            "skip the In Progress transition"
            in implement_in_progress_step["instructions"]
        )
        implement_step = next(
            step
            for step in expanded_steps
            if step["title"] == "Implement the issue"
        )
        assert "FULLY_IMPLEMENTED" in implement_step["instructions"]
        assert "PARTIALLY_IMPLEMENTED" in implement_step["instructions"]
        assert (
            "artifacts/jira-implement-assessment.json"
            in implement_step["instructions"]
        )
        implement_pr_step = next(
            step
            for step in expanded_steps
            if step["title"] == "Create pull request"
        )
        verify_step = next(
            step
            for step in expanded_steps
            if step["title"] == "Verify implementation"
        )
        assert verify_step["skill"]["id"] == "moonspec-verify"
        assert verify_step["skill"]["args"] == {
            "completion_target_ref": "",
            "constraints": "",
            "verification_target": "issue_brief",
            "issue_provider": "jira",
            "issue_ref": "MM-999",
            "brief_artifact_path": "artifacts/jira-implement-brief.json",
            "assessment_artifact_path": "artifacts/jira-implement-assessment.json",
            "verify_artifact_path": "artifacts/jira-implement-verify.json",
        }
        assert "verification target issue_brief" in verify_step["instructions"]
        assert "artifacts/jira-implement-verify.json" in verify_step["instructions"]
        remediation_step = next(
            step
            for step in expanded_steps
            if step["title"] == "Remediation loop controller"
        )
        assert remediation_step["annotations"]["issueImplementRole"] == (
            "moonspec-remediation-loop"
        )
        remediation_loop = remediation_step["annotations"]["remediationLoop"]
        assert remediation_loop["kind"] == "remediation_loop"
        assert remediation_loop["budgets"]["hardMaxAttempts"] == "6"
        assert remediation_loop["workspacePolicy"] == "continue_from_loop_head"
        assert remediation_loop["remediationTool"]["inputs"][
            "brief_artifact_path"
        ] == "artifacts/jira-implement-brief.json"
        assert remediation_loop["verificationTool"]["inputs"][
            "verify_artifact_path"
        ] == "artifacts/jira-implement-verify.json"
        assert remediation_loop["verificationTool"]["inputs"][
            "assessment_artifact_path"
        ] == "artifacts/jira-implement-assessment.json"
        assert "Run the selected moonspec-verify Skill" in (
            remediation_loop["verificationTool"]["inputs"]["instructions"]
        )
        assert "artifacts/jira-implement-verify.json" in (
            remediation_loop["verificationTool"]["inputs"]["instructions"]
        )
        assert "controlling post-remediation moonspec-verify verdict is FULLY_IMPLEMENTED" in (
            implement_pr_step["instructions"]
        )
        assert "artifacts/jira-implement-verify.json" in implement_pr_step[
            "instructions"
        ]
        assert "merge automation" in implement_pr_step["instructions"]
        assert "Done automatically" in implement_pr_step["instructions"]
        assert "artifacts/jira-implement-pr.json" in implement_pr_step["instructions"]
        assert "FULLY_IMPLEMENTED" in implement_pr_step["instructions"]
        implement_finalize_step = expanded_steps[-1]
        assert implement_finalize_step["title"] == "Finalize Jira status"
        assert implement_finalize_step["type"] == "tool"
        assert implement_finalize_step["tool"]["id"] == "jira.update_issue_status"
        assert implement_finalize_step["tool"]["inputs"] == {
            "issueKey": "MM-999",
            "repository": "MoonLadderStudios/MoonMind",
            "mode": "finalize_after_pr_or_done",
            "completionTargetRef": "",
            "assessmentArtifactPath": "artifacts/jira-implement-assessment.json",
            "pullRequestArtifactPath": "artifacts/jira-implement-pr.json",
            "verificationArtifactPath": "artifacts/jira-implement-verify.json",
            "requireVerification": True,
        }
        assert "re-reads the completion target" in implement_finalize_step["instructions"]
        assert "with its confirmed PR" in implement_finalize_step["instructions"]

        expanded_without_verify = await PresetCatalogService(session).expand_template(
            slug="jira-implement",
            inputs={"jira_issue": {"key": "MM-999"}, "constraints": ""},
            context={"repository": "MoonLadderStudios/MoonMind"},
        )
        no_verify_titles = [
            step["title"] for step in expanded_without_verify["steps"]
        ]
        no_verify_skill_ids = [
            (step.get("skill") or step.get("tool"))["id"]
            for step in expanded_without_verify["steps"]
        ]
        # Verification is off unless requested, which drops remediation; an
        # issue assessed as already implemented still gets its one
        # verification before it can close.
        no_verify_verify_step = next(
            step
            for step in expanded_without_verify["steps"]
            if step["title"] == "Verify implementation"
        )
        assert no_verify_verify_step["annotations"]["requiresAssessmentVerdict"] == (
            "FULLY_IMPLEMENTED"
        )
        assert no_verify_skill_ids.count("moonspec-verify") == 1
        assert "Verify remediation attempt 6 of 6" not in no_verify_titles
        assert "Remediate verification gaps — attempt 1 of 6" not in no_verify_titles
        assert "Remediation loop controller" not in no_verify_titles
        assert "Implement the issue" in no_verify_titles
        assert "Create pull request" in no_verify_titles
        no_verify_pr_step = next(
            step
            for step in expanded_without_verify["steps"]
            if step["title"] == "Create pull request"
        )
        assert "The verification and remediation pass is off" in (
            no_verify_pr_step["instructions"]
        )
        assert "moonspec-verify verdict is FULLY_IMPLEMENTED in" not in (
            no_verify_pr_step["instructions"]
        )
        no_verify_finalize_step = expanded_without_verify["steps"][-1]
        assert no_verify_finalize_step["title"] == "Finalize Jira status"
        assert no_verify_finalize_step["tool"]["inputs"]["requireVerification"] is False
        assert "Missing evidence returns bounded verification work" in (
            no_verify_finalize_step["instructions"]
        )

        result = await session.execute(
            select(Preset)
            .where(
                Preset.slug == "jira-breakdown-implement",
                Preset.scope_type.is_(None),
                Preset.scope_ref.is_(None),
            )

        )
        implement_composite_template = result.scalar_one_or_none()
        assert implement_composite_template is not None
        assert implement_composite_template.title == "Breakdown and Jira Implement"
        assert "jira_board_id" not in {
            item["name"] for item in implement_composite_template.inputs_schema
        }
        assert "run_verify" in {
            item["name"] for item in implement_composite_template.inputs_schema
        }
        assert [
            (step.get("skill") or step.get("tool"))["id"]
            for step in implement_composite_template.steps
        ] == [
            "jira.load_preset_brief",
            "moonspec-breakdown",
            "story-reconcile-implementation",
            "story.create_jira_issues",
            "story.create_jira_implement_tasks",
        ]
        implement_downstream_step = (
            implement_composite_template.steps[4]
        )
        implement_jira_step = implement_composite_template.steps[3]
        assert "Selected Jira board ID" not in implement_jira_step["instructions"]
        assert "boardId" not in implement_jira_step["storyOutput"]["jira"]
        assert (
            "Create one Jira Implement workflow execution"
            in implement_downstream_step["instructions"]
        )
        assert "dependsOn" in implement_downstream_step["instructions"]
        assert implement_downstream_step["jiraOrchestration"]["task"]["publish"] == {
            "mode": "pr",
            "mergeAutomation": {
                "enabled": "{{ inputs.publish_mode == 'pr_with_merge_automation' }}"
            },
        }
        assert implement_downstream_step["jiraOrchestration"]["task"]["inputs"] == {
            "run_verify": "{{ inputs.run_verify }}"
        }

        for slug, title, downstream_skill in (
            (
                "github-issue-breakdown-implement",
                "Breakdown and GitHub Issue Implement",
                "story.create_github_issue_implement_workflows",
            ),
        ):
            result = await session.execute(
                select(Preset)
                .where(
                    Preset.slug == slug,
                    Preset.scope_type.is_(None),
                    Preset.scope_ref.is_(None),
                )
            )
            github_breakdown_template = result.scalar_one_or_none()
            assert github_breakdown_template is not None
            assert github_breakdown_template.title == title
            assert "run_verify" in {
                item["name"] for item in github_breakdown_template.inputs_schema
            }
            publish_mode_input = next(
                item
                for item in github_breakdown_template.inputs_schema
                if item["name"] == "publish_mode"
            )
            assert "pr_with_merge_automation" in publish_mode_input["options"]
            assert [
                (step.get("skill") or step.get("tool"))["id"]
                for step in github_breakdown_template.steps
            ] == [
                "moonspec-breakdown",
                "story-reconcile-implementation",
                "story.create_github_issues",
                downstream_skill,
            ]
            github_create_step = github_breakdown_template.steps[2]
            assert github_create_step["storyOutput"]["github"] == {
                "repository": "{{ inputs.github_repository }}",
                "sourceIssueKey": "{{ inputs.source_issue_key }}",
            }
            github_downstream_step = github_breakdown_template.steps[3]
            assert "workflow execution" in github_downstream_step["instructions"]
            assert "Create workflow dependencies with dependsOn" in (
                github_downstream_step["instructions"]
            )
            expected_publish = {
                "mode": (
                    "{{ 'pr' if inputs.publish_mode == "
                    "'pr_with_merge_automation' else inputs.publish_mode }}"
                ),
                "mergeAutomation": {
                    "enabled": (
                        "{{ inputs.publish_mode == "
                        "'pr_with_merge_automation' }}"
                    )
                },
            }
            assert (
                github_downstream_step["githubOrchestration"]["task"]["publish"]
                == expected_publish
            )
            assert github_downstream_step["githubOrchestration"]["task"]["inputs"] == {
                "run_verify": "{{ inputs.run_verify }}"
            }
            assert github_downstream_step["githubOrchestration"]["traceability"] == {
                "sourceIssueKey": "{{ inputs.source_issue_key }}"
            }

        expanded_github_implement = await PresetCatalogService(
            session
        ).expand_template(
            slug="github-issue-breakdown-implement",
            inputs={
                "feature_request": "Implement the requested GitHub issue.",
                "github_repository": "MoonLadderStudios/MoonMind",
                "publish_mode": "pr_with_merge_automation",
                "run_verify": True,
                "source_issue_key": "",
            },
            context={
                "repository": "MoonLadderStudios/MoonMind",
                "targetRuntime": "codex_cli",
            },
        )
        assert expanded_github_implement["steps"][3]["githubOrchestration"]["task"][
            "publish"
        ] == {"mode": "pr", "mergeAutomation": {"enabled": True}}

        result = await session.execute(
            select(Preset)
            .where(
                Preset.slug == "document-author",
                Preset.scope_type.is_(None),
                Preset.scope_ref.is_(None),
            )

        )
        doc_author_template = result.scalar_one_or_none()
        assert doc_author_template is not None
        assert doc_author_template.annotations["sourceIssueKey"] == "MM-931"
        assert doc_author_template.annotations["sourceReference"] == "MM-927"
        assert len(doc_author_template.steps) == 1
        assert doc_author_template.steps[0]["type"] == "skill"
        assert doc_author_template.steps[0]["skill"]["id"] == "document-author"
        assert "Do not create spec.md" in doc_author_template.steps[0]["instructions"]

        result = await session.execute(
            select(Preset)
            .where(
                Preset.slug == "batch-workflows",
                Preset.scope_type.is_(None),
                Preset.scope_ref.is_(None),
            )

        )
        batch_template = result.scalar_one_or_none()
        assert batch_template is not None
        assert batch_template.title == "Batch Jira Workflows"
        batch_annotations = batch_template.annotations or {}
        assert batch_annotations["runtimeInheritance"] == "caller"
        assert batch_annotations["workflowPublish"] == {"mode": "none"}
        batch_schema = batch_annotations["inputSchema"]
        assert batch_schema["required"] == [
            "jira_project_key",
            "jira_status",
            "run_ref",
        ]
        assert batch_schema["properties"]["run_ref"]["enum"] == [
            "skill:jira-verify",
            "preset:jira-implement",
        ]
        assert batch_schema["properties"]["run_verify"]["default"] is False
        assert "source_kind" not in batch_schema["properties"]
        assert "target_preset_slug" not in batch_schema["properties"]
        assert "target_preset_version" not in batch_schema["properties"]
        assert batch_annotations["uiSchema"]["run_ref"]["widget"] == "select"
        assert batch_annotations["uiSchema"]["constraints"]["widget"] == "textarea"
        assert batch_annotations["uiSchema"]["run_verify"]["widget"] == "checkbox"
        # The parent publishes nothing, but its children own the repository
        # work, so the child publish default follows the selected run.
        assert batch_annotations["uiSchema"]["publish_mode"]["defaultFrom"] == {
            "field": "run_ref",
            "map": {
                "skill:jira-verify": "none",
                "preset:jira-implement": "pr",
            },
        }
        assert batch_annotations["bindings"]["skill:jira-verify"][
            "jira_issue_key"
        ] == "{{ target.jiraIssue.key }}"
        assert batch_annotations["bindings"]["preset:jira-implement"][
            "jira_issue_key"
        ] == "{{ target.jiraIssue.key }}"
        assert batch_annotations["bindings"]["preset:jira-implement"][
            "run_verify"
        ] == "{{ shared.run_verify }}"
        assert "preset:jira-orchestrate" not in batch_annotations["bindings"]
        assert all("github" not in key for key in batch_annotations["bindings"])
        batch_steps = batch_template.steps
        assert len(batch_steps) == 1
        assert batch_steps[0]["skill"]["id"] == "batch-workflows"
        assert "publish" not in batch_steps[0]
        assert batch_steps[0]["batchOrchestration"]["runtime"]["inherit"] == "caller"
        assert batch_steps[0]["batchOrchestration"]["source"]["kind"] == "jira_status"
        assert (
            batch_steps[0]["batchOrchestration"]["publish"]["mode"]
            == "{{ inputs.publish_mode }}"
        )
        assert (
            batch_steps[0]["batchOrchestration"]["target"]["runRef"]
            == "{{ inputs.run_ref }}"
        )
        assert (
            batch_steps[0]["batchOrchestration"]["sharedInputs"]["run_verify"]
            == "{{ inputs.run_verify }}"
        )

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "slug",
    [
        "speckit-orchestrate",
        "moonspec-orchestrate",
        "jira-orchestrate",
        "jira-breakdown-orchestrate",
        "github-issue-orchestrate",
        "github-issue-breakdown-orchestrate",
        "document-update-orchestrate",
    ],
)
@pytest.mark.parametrize(
    ("seed_source", "expected_active"),
    [("previous-install/retired-preset.yaml", False), (None, True), ("", True)],
)
async def test_startup_deactivates_only_deployment_owned_legacy_presets(
    provider_env_keys, tmp_path, slug, seed_source, expected_active
):
    db_url = f"sqlite+aiosqlite:///{tmp_path}/test.db"
    db_base.DATABASE_URL = db_url
    db_base.engine = create_async_engine(db_url, future=True)
    db_base.async_session_maker = sessionmaker(
        db_base.engine, class_=AsyncSession, expire_on_commit=False
    )
    async with db_base.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with db_base.async_session_maker() as session:
        legacy_template = Preset(
            slug=slug,
            scope_type=None,
            scope_ref=None,
            title="Retired Preset",
            description="Legacy preset",
            seed_source=seed_source,
            tags=[],
            required_capabilities=[],
            is_active=True,
        )
        session.add(legacy_template)
        await session.commit()

    # Exercise the real catalog startup while keeping unrelated workflow
    # scheduling off external Temporal services.
    with (
        patch("api_service.main._initialize_operator_admission"),
        patch("api_service.main.ensure_provider_profile_managers_started"),
        patch("api_service.main.ensure_managed_session_reconcile_schedule_started"),
        patch(
            "api_service.main.ensure_managed_runtime_workspace_cleanup_schedule_started"
        ),
        patch("api_service.main.ensure_omnigent_oauth_host_janitor_schedule_started"),
        patch("api_service.main.ensure_recurring_workflow_schedules_reconciled"),
    ):
        await startup_event()

    async with db_base.async_session_maker() as session:
        result = await session.execute(
            select(Preset).where(
                Preset.slug == slug,
                Preset.scope_type.is_(None),
                Preset.scope_ref.is_(None),
            )
        )
        template = result.scalar_one_or_none()
        assert template is not None
        assert template.is_active is expected_active
        assert template.seed_source == seed_source
