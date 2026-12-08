"""One security plan from standards choice to one report (MoonLadderStudios/MoonMind#5442).

The operator saves an environment, accepts a pack drafted from their own
policy, and chooses three standards from the catalog as Create offers them:
general best practices for an application, that policy pack and GLI-19. The
planning steps retain a plan with its gap list; the ``security-plan-run``
preset expands it through the one preset compiler into a Create draft, where
the operator decides applicability; one rules-of-engagement review reads the
submitted steps; the planned jobs retain native evidence; and the concluding
``security.assess`` reports once per standard.

Every boundary is production code except three controlled stand-ins: the
planner's draft (a harness response over the planning context), the Trivy
binary and its feed snapshot (the image-job fixture), and the Gitleaks job's
summary, stored as its container-job owner retains it. Each job step's outcome
record is the agent's claim, published as the agent runtime publishes it. The
selected policy pack is linked to each run as its input, as the policy-pack
journey admits it.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime

import pytest

from api_service.services.assessment_engagements import build_assessment_proposal
from api_service.services.framework_catalog import framework_catalog
from api_service.services.policy_pack_drafts import (
    PolicyPackAcceptRequest,
    accept_policy_pack,
)
from api_service.services.settings_catalog import SettingsCatalogService
from moonmind.config.settings import settings
from moonmind.schemas.repository_scanner_models import ImageAssessment
from moonmind.security.assessment_projects import (
    SETTINGS_KEY,
    resolve_assessment_project,
)
from moonmind.security.organisational_evidence import organisational_evidence_refs
from moonmind.security.security_plan_run import JOB_RECORD_LINK
from tests.integration.security import test_image_assessment_jobs as images
from tests.integration.security import test_policy_pack_journey as policy
from tests.integration.security import test_recurring_assessments as recurring
from tests.integration.security import test_security_plan_run_journey as planning
from tests.integration.security.test_security_plan_conclusion_journey import put
from tests.unit.api import test_security_plan_run_preset as run_preset
from tests.unit.security.test_security_plan import ORIGIN

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]
environment = recurring.environment

#: The plan run's workflow. Its container jobs link their evidence to it, as
#: the image-job fixture links every job it runs.
RUN = "assessment"
OPERATOR = policy.OPERATOR
# Image packages and the advisories the feed snapshot matches. The snapshot's
# KEV catalog lists CVE-2024-0001 and its EPSS scores rate CVE-2024-0002 only.
ADVISORIES = {
    "pkg:apk/openssl@3.0.1": ["CVE-2024-0001"],
    "pkg:pypi/requests@2.0.0": ["CVE-2024-0002", "CVE-2024-0003"],
}
SECRETS_REQUIREMENT = "V13.4.1"  # Unintended Information Leakage.
POLICY_REQUIREMENT = "ACME-4.1-1"
APPLICABLE = {
    "applicability": "applicable",
    "applicabilityReason": "The operator applies this requirement to the shop.",
}


def selection(item):
    """A catalog entry as Create's standards picker submits it."""
    if item["source"] != "declared":
        return {"id": item["id"], "edition": item["edition"]}
    return {
        "packId": item["id"],
        **{key: item[key] for key in ("edition", "artifactRef", "revision", "sha256")},
    }


async def saved_environment(env, archive_ref):
    """The shop's saved environment, with its image archive as an artifact."""
    catalog = SettingsCatalogService(session=env.session)
    current = await catalog.effective_value_async(SETTINGS_KEY)
    await catalog.apply_overrides(
        changes={
            SETTINGS_KEY: {
                "projects": [
                    {
                        "id": "shop",
                        "name": "Shop",
                        "purpose": "Synthetic shop",
                        "boundaries": "Synthetic application only",
                        "environments": [
                            {
                                "id": "prod",
                                "name": "Production",
                                "assets": ["shop-app", "app.example.test"],
                                "exclusions": ["shop-legacy"],
                                "originCandidates": [ORIGIN],
                                "artifactRefs": [archive_ref],
                                "repositories": [{"repository": "org/shop"}],
                            }
                        ],
                    }
                ]
            }
        },
        expected_versions={SETTINGS_KEY: current.value_version},
    )


async def accepted_policy_pack(env):
    """The operator's policy drafted, reviewed and registered in the environment."""
    result, doc_ref, _ = await policy.drafted(env)
    request = PolicyPackAcceptRequest.model_validate(
        {
            "draftArtifactRef": result["draftArtifactRef"],
            "draftSha256": result["draftSha256"],
            "review": {
                "reviewedBy": "CISO",
                "reviewedOn": datetime.now(UTC).date().isoformat(),
                "effectiveFrom": datetime.now(UTC).date().isoformat(),
            },
            "projectId": "shop",
            "environmentId": "prod",
        }
    )
    accepted = await accept_policy_pack(
        request, session=env.session, access=OPERATOR, artifacts=env.service
    )
    return accepted, doc_ref


async def environment_snapshot(env):
    value = await SettingsCatalogService(session=env.session).effective_value_async(
        SETTINGS_KEY
    )
    return resolve_assessment_project(
        value.value,
        project_id="shop",
        environment_id="prod",
        version=value.value_version,
    )


def step_inputs(phase, project, standards, **extra):
    """Planning step inputs as the expanded ``security-plan`` preset carries them."""
    return {
        "phase": phase,
        "subjectType": "application",
        "standards": copy.deepcopy(standards),
        "assessmentProject": project.model_dump(mode="json", by_alias=True),
        **extra,
    }


def planner_response(context, *, archive_ref, feed):
    """A controlled planner draft over the planning context.

    Secret scanning evidences one ASVS requirement; the image job is the
    general best practices' known-vulnerability check. Requirements only a
    laboratory or regulator can evidence are planned as external-only, and
    every other requirement is left with a gap.
    """
    project = context["project"]
    rows = []
    for standard in context["standards"]:
        for requirement in standard["requirements"]:
            row = {
                "packId": standard["packId"],
                "edition": standard["edition"],
                "id": requirement["id"],
                "sources": [{"kind": "file", "ref": "README.md"}],
            }
            if requirement["id"] == SECRETS_REQUIREMENT:
                row.update(
                    applicability="applicable",
                    reason="The repository is in scope for secret scanning.",
                    methods=["deterministic_check"],
                    jobIds=["secrets-scan"],
                )
            elif requirement["id"] == POLICY_REQUIREMENT:
                row.update(
                    applicability="applicable",
                    reason="The operator applies this policy requirement.",
                    gaps=[
                        {
                            "kind": "missing_input",
                            "detail": "The latest quarterly access review record.",
                        }
                    ],
                )
            elif "external_only" in requirement["allowedMethods"]:
                row.update(
                    applicability="applicable",
                    reason="Only an outside party can establish this requirement.",
                    methods=["external_only"],
                )
            else:
                row.update(
                    applicability="undetermined",
                    reason="The repository does not settle this requirement.",
                    gaps=[
                        {
                            "kind": "missing_input",
                            "detail": "Operator evidence for this requirement.",
                        }
                    ],
                )
            rows.append(row)
    return {
        "schemaVersion": "security-plan/v1",
        "subject": {
            "type": context["subjectType"],
            "project": {
                key: project[key]
                for key in ("projectId", "environmentId", "sourceVersion", "digest")
            },
            "candidateRef": "org/shop@fixture",
            "systemBoundary": "The shop web application, its repository and image.",
            "scope": {
                "assets": ["shop-app", ORIGIN, archive_ref],
                "exclusions": context["environment"]["exclusions"],
            },
            "sources": [
                {"kind": "environment_field", "ref": "environment.assets"},
                {"kind": "environment_field", "ref": "environment.artifactRefs"},
            ],
        },
        "standards": [
            {
                key: standard[key]
                for key in (
                    "packId",
                    "edition",
                    "revision",
                    "sha256",
                    "period",
                    "artifactRef",
                )
                if key in standard
            }
            for standard in context["standards"]
        ],
        "requirements": rows,
        "jobs": [
            {
                "id": "secrets-scan",
                "kind": "repository-scan",
                "input": {"scanner": "gitleaks", "outputDirectory": "scan"},
                "assets": ["shop-app"],
                "sources": [
                    {"kind": "environment_field", "ref": "environment.repositories"}
                ],
            },
            {
                "id": "image-cves",
                "kind": "image-assessment",
                "input": {
                    "operation": "assess",
                    "target": "archive",
                    "inputArtifactRef": archive_ref,
                    "databaseCacheRef": "scanner-db",
                    "databaseDigest": feed,
                },
                "assets": [archive_ref],
                "sources": [
                    {"kind": "environment_field", "ref": "environment.artifactRefs"}
                ],
            },
        ],
        "openPoints": [
            {
                "kind": "unknown",
                "text": "Which laboratory certified the current release.",
            }
        ],
    }


def gitleaks_summary(admission, plan, native):
    """What the Gitleaks job retains, exactly as its container-job owner does."""
    return {
        "schemaVersion": "repository-scanner/v1",
        "scanner": admission["scanner"],
        "admission": {
            "scanner": admission["scanner"],
            "outputDirectory": admission["outputDirectory"],
            "exclusions": plan["subject"]["scope"].get("exclusions", []),
        },
        "execution": {
            "inputDigest": "0" * 64,
            "assets": ["shop-app"],
            "version": "8.21.2",
            "exits": {"history": 0, "worktree": 0},
            "states": {"history": "succeeded", "worktree": "succeeded"},
        },
        "results": {
            mode: {
                "execution": "succeeded",
                "coverage": "complete",
                "findings": [],
                "examinedAssets": ["shop-app"],
            }
            for mode in native
        },
        "nativeRefs": native,
        "coverage": "complete",
        "limitations": [],
    }


async def job_record(service, identity, job_id, reports):
    """The job step's outcome record, as the agent runtime publishes it."""
    return await put(
        service,
        {
            "schemaVersion": "security-plan-job/v1",
            "planIdentity": identity,
            "jobId": job_id,
            "state": "completed",
            "reason": "The container job retained its native evidence.",
            "containerJobIds": [f"cj-{job_id}"],
            "reportRefs": reports,
        },
        link_type=JOB_RECORD_LINK,
        workflow_id=RUN,
    )


async def admit(service, refs, workflow_id):
    """Admit the operator's selected pack and its sources as run inputs.

    Linked as the policy-pack journey links a selected pack to its assessment.
    """
    for ref in refs:
        await policy.link(service, ref, workflow_id)


async def report_text(service, outputs, workflow_id):
    _, text = await service.read(
        artifact_id=recurring.report_ref(outputs),
        access=recurring.access_for_test(f"workflow:{workflow_id}"),
    )
    return text.decode()


async def test_plan_from_three_standards_runs_reviewed_jobs_into_one_report(
    environment, tmp_path, monkeypatch
):
    env = environment
    service = env.service
    # The preset compiler and the catalog read the same retained artifacts.
    monkeypatch.setattr(settings.workflow, "temporal_artifact_backend", "local_fs")
    monkeypatch.setattr(
        settings.workflow, "temporal_artifact_root", str(env.storage_root)
    )
    harness = images.Harness(env, tmp_path, monkeypatch)
    feeds = images.database(harness.db, ADVISORIES, "feeds", probability="0.25")
    archive_ref = await images.owned_artifact(
        service, images.image_archive(images.VULNERABLE)
    )

    # --- Choose: a saved environment and three standards from the catalog.
    await saved_environment(env, archive_ref)
    accepted, doc_ref = await accepted_policy_pack(env)
    items = (await framework_catalog(env.session, OPERATOR))["items"]
    general = next(i for i in items if i.get("choice") == "general-best-practices")
    declared = next(i for i in items if i["source"] == "declared")
    jurisdiction = next(i for i in items if i["id"] == "gli-19-readiness")
    assert general["id"] == "owasp-asvs-l1"
    assert "known-vulnerabilities" in {c["id"] for c in general["companionChecks"]}
    assert declared["artifactRef"] == accepted["artifactRef"]
    assert all(i["available"] for i in (general, declared, jurisdiction))
    standards = [selection(i) for i in (general, declared, jurisdiction)]
    project = await environment_snapshot(env)
    await admit(service, [accepted["artifactRef"], doc_ref], planning.WORKFLOW)

    # --- Plan: context, the planner's draft, then the validated, retained plan.
    context_outputs = await planning.invoke(
        service, step_inputs("context", project, standards), key="context"
    )
    context = context_outputs["planningContext"]
    assert [s["packId"] for s in context["standards"]] == [
        "owasp-asvs-l1",
        accepted["packId"],
        "gli-19-readiness",
    ]
    draft = planner_response(context, archive_ref=archive_ref, feed=feeds)
    draft_ref = await recurring.put(service, draft, workflow_id=planning.WORKFLOW)
    planned = await planning.invoke(
        service,
        step_inputs(
            "retain",
            project,
            standards,
            previousOutputs={"securityPlanDraftRef": draft_ref},
        ),
        key="retain",
    )
    plan_ref, identity = planned["securityPlanRef"], planned["securityPlanIdentity"]
    plan = await recurring.read(
        service, plan_ref, principal=f"workflow:{planning.WORKFLOW}"
    )
    assert [s.get("artifactRef") for s in plan["standards"]] == [
        None,
        accepted["artifactRef"],
        None,
    ]
    gaps = [gap for row in plan["requirements"] for gap in row.get("gaps", [])]
    assert planned["securityPlanGaps"] == len(gaps) > 0
    external = {
        row["id"]: row["externalParty"]
        for row in plan["requirements"]
        if row.get("methods") == ["external_only"]
    }
    assert external == {
        "GLI-19:1.2.3": "regulator",
        "GLI-19:1.5": "laboratory",
        "GLI-19:6.18": "laboratory",
    }
    plan_text = await report_text(service, planned, planning.WORKFLOW)
    assert "# Security plan" in plan_text and "### Gap list" in plan_text

    # --- Run: the one preset compiler expands the retained plan into a Create
    # draft. The operator decides applicability there (a plan only proposes
    # it), and one rules-of-engagement review binds the submitted steps.
    presets = await run_preset.seeded(env.session, tmp_path)
    expanded = await run_preset.expand(presets, {"plan_ref": plan_ref})
    *job_steps, conclusion = copy.deepcopy(expanded["steps"])
    steps = {
        step["annotations"]["securityPlanJob"]["jobId"]: step for step in job_steps
    }
    assert [step["presetProvenance"]["source"]["slug"] for step in job_steps] == [
        "security-code-supply-chain",
        "security-image-sbom",
    ]
    assert conclusion["tool"]["inputs"]["planRun"] == {
        "planRef": plan_ref,
        "planIdentity": identity,
        "excluded": [],
    }
    assert [p["packId"] for p in conclusion["tool"]["inputs"]["frameworkPacks"]] == [
        s["packId"] for s in plan["standards"]
    ]
    asvs, own_policy, _ = conclusion["tool"]["inputs"]["frameworkPacks"]
    asvs["requirementChoices"] = {SECRETS_REQUIREMENT: APPLICABLE}
    own_policy["requirementChoices"] = {POLICY_REQUIREMENT: APPLICABLE}
    submitted = [*job_steps, conclusion]
    review = build_assessment_proposal(
        {"workflow": {"steps": submitted}}, run_preset.shop_authorization()
    )
    assert run_preset.section(review, "Not covered by this authorization") == [
        "Every launched planned job is within this authorization."
    ]

    # --- Jobs: each planned job runs with exactly its expanded admission.
    admissions = {
        job_id: step["annotations"]["securityAssessment"]["admission"]
        for job_id, step in steps.items()
    }
    image, *_, image_job = await harness.run(
        ImageAssessment.model_validate(admissions["image-cves"]), "image-cves"
    )
    assert image["coverage"] == "complete", image["limitations"]
    image_ref = images.summary_ref(harness, image_job)
    native = {
        mode: await put(service, b"[]", link_type="security.native", workflow_id=RUN)
        for mode in ("history", "worktree")
    }
    secrets_ref = await put(
        service,
        gitleaks_summary(admissions["secrets-scan"], plan, native),
        link_type="output.summary",
        workflow_id=RUN,
    )
    await job_record(service, identity, "secrets-scan", [secrets_ref])
    await job_record(service, identity, "image-cves", [image_ref])

    # --- Conclude: the expanded step, with the reads launch admission delegates.
    refs = organisational_evidence_refs({"steps": submitted})
    assert plan_ref in refs
    await service.delegate_read_access(
        artifact_ids=refs, workflow_id=RUN, access=OPERATOR
    )
    await admit(service, [accepted["artifactRef"], doc_ref], RUN)
    outputs = await recurring.invoke(
        service,
        copy.deepcopy(conclusion["tool"]["inputs"]),
        workflow_id=RUN,
        key="conclude",
    )

    record = await recurring.read(
        service, outputs["securityPlanRunRef"], principal=f"workflow:{RUN}"
    )
    assert record["planIdentity"] == identity
    assert {job["jobId"]: job["state"] for job in record["jobs"]} == {
        "secrets-scan": "completed",
        "image-cves": "completed",
    }, record["jobs"]
    states = {
        (row["packId"], row["requirementId"]): row for row in record["requirements"]
    }
    assert states["owasp-asvs-l1", SECRETS_REQUIREMENT]["state"] == "evidence_collected"
    for requirement_id, party in external.items():
        row = states["gli-19-readiness", requirement_id]
        assert (row["state"], row["closableBy"]) == ("external_only", party)
    assert {
        row["state"]
        for (pack_id, _), row in states.items()
        if pack_id == accepted["packId"]
    } == {"inconclusive"}

    # One report: a conclusion per standard, never a met external requirement.
    report = await recurring.read(
        service, outputs["controlAssessmentRef"], principal=f"workflow:{RUN}"
    )
    packs = {pack["id"]: pack for pack in report["frameworkPacks"]}
    assert list(packs) == ["owasp-asvs-l1", accepted["packId"], "gli-19-readiness"]
    conclusions = {
        (row["requirement"]["frameworkId"], row["requirement"]["id"]): row["conclusion"]
        for row in report["requirements"]
    }
    # Evidence for an applicable requirement still needs its review; zero
    # findings and recorded plans are never a satisfied conclusion.
    assert conclusions["owasp-asvs-l1", SECRETS_REQUIREMENT] == "inconclusive"
    assert conclusions[accepted["packId"], POLICY_REQUIREMENT] == "inconclusive"
    for requirement_id in external:
        assert conclusions["gli-19-readiness", requirement_id] == "not_assessed"
    for pack in packs.values():
        assert pack["conclusionCounts"]["satisfied"] == 0

    # Known CVEs carry the feed snapshot's KEV and EPSS data.
    comparison = await recurring.read(
        service, outputs["comparisonRef"], principal=f"workflow:{RUN}"
    )
    priority = {
        row["finding"]["ruleId"]: row["finding"].get("priority") or {}
        for row in comparison["findings"]
    }
    assert set(priority) == {"CVE-2024-0001", "CVE-2024-0002", "CVE-2024-0003"}
    assert priority["CVE-2024-0001"]["kev"]["dateAdded"]
    assert priority["CVE-2024-0002"]["epss"]["probability"] == 0.25
    assert not priority["CVE-2024-0003"].get("kev")
    assert not priority["CVE-2024-0003"].get("epss")
    # Findings belong to the archive the environment and plan admitted.
    assert {row["finding"]["asset"] for row in comparison["findings"]} == {archive_ref}
    assert image["subject"]["asset"].startswith("image-archive@sha256:")

    text = await report_text(service, outputs, RUN)
    for pack_id in packs:
        assert f"### Framework pack: {pack_id} /" in text
    order = [text.index(f"Rule: {cve}.") for cve in sorted(priority)]
    assert order == sorted(order), "KEV first, then EPSS, then unscored"
    assert "Known exploited (CISA KEV)" in text and "EPSS probability 25.00%" in text
    assert f"CVE-2024-0001 on {archive_ref}" in text  # The Top 10:2025 lens.
    assert "## Plan against actual" in text
    assert "secrets-scan (repository-scan): completed" in text
    assert "image-cves (image-assessment): completed" in text
    for requirement_id, party in external.items():
        assert f"gli-19-readiness {requirement_id}: external_only" in text
        assert f"Closable by: {party}." in text
