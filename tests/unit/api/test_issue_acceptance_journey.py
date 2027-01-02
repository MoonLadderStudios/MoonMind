"""Production preset -> portable evidence -> gate -> continuation -> issue effect.

Only the external GitHub HTTP boundary is replaced. Commit/tree responses come
from real Git refs and acceptance evidence comes from executed fixture tests.
"""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timezone
import json
import subprocess
import sys
from unittest.mock import AsyncMock
from urllib.parse import unquote

import httpx
import pytest
from tests.support.issue_claims import issue_claim_store  # noqa: F401

from api_service.services.presets.catalog import PresetCatalogService
from moonmind.workflows.adapters.github_service import GitHubService
from moonmind.workflows.temporal.remediation_loop import (
    RemediationLoopSpec,
    RemediationLoopState,
    decide_remediation_continuation,
)
from moonmind.workflows.temporal.story_output_tools import (
    update_github_issue_status,
    update_jira_issue_status,
)
from moonmind.workflows.temporal.workflows import run as run_module
from tests.unit.api.test_presets_service import template_db
from tests.unit.workflows.skills import test_acceptance_contract as acceptance_helpers

ROOT = acceptance_helpers.ROOT
candidate = acceptance_helpers.candidate
git = acceptance_helpers.git
portable = acceptance_helpers.portable


class ArtifactStore:
    def __init__(self, payloads):
        self.payloads = payloads
        self.reads = []

    async def read(self, *, artifact_id, **_):
        self.reads.append(artifact_id)
        return None, json.dumps(self.payloads[artifact_id]).encode()


@pytest.fixture
def pull_request(candidate):
    repo, _, _ = candidate
    return {
        "number": 2,
        "html_url": "https://github.com/example/repo/pull/2",
        "title": "EX-1: Return42",
        "body": "Closes example/repo#1. Implements EX-1.",
        "state": "open",
        "draft": False,
        "merged": False,
        "merge_commit_sha": None,
        "head": {"sha": git(repo, "rev-parse", "HEAD"), "ref": "feature", "repo": {"full_name": "example/repo"}},
        "base": {"ref": "release", "repo": {"full_name": "example/repo"}},
    }


@pytest.fixture
def github_boundary(candidate, pull_request, monkeypatch):
    repo, _, _ = candidate
    state = {
        "number": 1,
        "title": "Return 42",
        "body": "Return 42.",
        "state": "open",
        "labels": [],
        "html_url": "https://github.com/example/repo/issues/1",
    }
    requests = []

    def handle(request):
        path = unquote(request.url.path)
        requests.append((request.method, path))
        data = json.loads(request.content) if request.content else {}
        if path == "/repos/example/repo":
            return httpx.Response(200, json={"default_branch": "release"})
        if path == "/repos/example/repo/pulls/2":
            return httpx.Response(200, json=pull_request)
        if "/compare/" in path:
            base, head = path.split("/compare/", 1)[1].split("...", 1)
            if base == git(repo, "rev-parse", head):
                status = "identical"
            else:
                ancestor = subprocess.run(
                    ["git", "-C", str(repo), "merge-base", "--is-ancestor", base, head]
                )
                status = "ahead" if ancestor.returncode == 0 else "diverged"
            return httpx.Response(200, json={"status": status})
        if "/commits/" in path:
            ref = path.split("/commits/", 1)[1]
            known = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", ref],
                capture_output=True,
            )
            if known.returncode:
                return httpx.Response(404, json={"message": "No commit found for SHA"})
            return httpx.Response(
                200,
                json={
                    "sha": git(repo, "rev-parse", ref),
                    "commit": {
                        "tree": {"sha": git(repo, "rev-parse", ref + "^{tree}")}
                    },
                },
            )
        if path.endswith("/comments"):
            return httpx.Response(
                200, json=[] if request.method == "GET" else {"id": 1}
            )
        if path.endswith("/labels") and request.method == "POST":
            state["labels"].extend({"name": label} for label in data["labels"])
            return httpx.Response(200, json=state["labels"])
        if "/labels/" in path:
            return httpx.Response(200, json={"name": path.rsplit("/", 1)[-1]})
        if path.endswith("/issues/1"):
            if request.method == "PATCH":
                state.update(data)
            return httpx.Response(200, json=state)
        raise AssertionError(f"Unexpected provider request: {request.method} {path}")

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original_client(
            transport=httpx.MockTransport(handle), **kwargs
        ),
    )

    async def token(*_, **__):
        return "test-credential", None

    monkeypatch.setattr(GitHubService, "resolve_github_token", staticmethod(token))
    # Repository readers select the admitted run's connection; this fixture's
    # runs author none, so the unrecorded default uses the deployment token.
    from moonmind.workflows.temporal.runtime import managed_api_key_resolve

    async def admitted_access(_workflow_id):
        return "", False

    async def unrecorded_default(_connection_ref, *, repository=None):
        return None

    monkeypatch.setattr(
        managed_api_key_resolve, "load_admitted_repository_access", admitted_access
    )
    monkeypatch.setattr(
        managed_api_key_resolve,
        "load_repository_connection_for_launch",
        unrecorded_default,
    )
    monkeypatch.setenv("GITHUB_TOKEN", "test-credential")
    return state, requests


@pytest.mark.asyncio
@pytest.mark.parametrize("target_input", [None, "", "refs/heads/release"])
@pytest.mark.parametrize(
    "initial_verdict", ["FULLY_IMPLEMENTED", "PARTIALLY_IMPLEMENTED", "BLOCKED"]
)
async def test_expanded_preset_requires_pr_for_candidate_and_closes_verified_target(
    candidate, github_boundary, tmp_path, monkeypatch, target_input, initial_verdict
):
    repo, current, report = candidate
    state, requests = github_boundary
    # This journey covers the optional verification gate, which is off by default.
    inputs = {
        "github_issue": {"repository": "example/repo", "number": 1},
        "constraints": "Preserve the callable interface.",
        "run_verify": True,
    }
    if target_input is not None:
        inputs["completion_target_ref"] = target_input
    async with template_db(tmp_path) as sessions:
        async with sessions() as session:
            catalog = PresetCatalogService(session)
            await catalog.sync_seed_templates(
                seed_dir=ROOT / "api_service/data/presets"
            )
            expanded = await catalog.expand_template(
                slug="github-issue-implement",
                inputs=inputs,
                context={},
            )
    steps = expanded["steps"]
    assert steps[1]["skill"]["id"] == "moonspec-assess"
    assert steps[5]["skill"]["args"]["completion_target_ref"] == (target_input or "")
    spec = RemediationLoopSpec.model_validate(
        steps[6]["annotations"]["remediationLoop"]
    )
    assert spec.verification_tool.inputs["completion_target_ref"] == (
        target_input or ""
    )
    assert spec.verification_tool.inputs["constraints"] == inputs["constraints"]
    assert steps[5]["skill"]["args"]["constraints"] == inputs["constraints"]
    parent = run_module.MoonMindRunWorkflow()
    parent._repo = "example/repo"
    monkeypatch.setattr(run_module.workflow, "patched", lambda _: True)
    monkeypatch.setattr(run_module.workflow, "now", lambda: datetime.now(timezone.utc))
    parent._record_assessment_context(
        {"assessmentVerdict": initial_verdict, "assessmentArtifactRef": "initial"}
    )
    assert parent._issue_implement_pr_required() is (initial_verdict != "BLOCKED")
    initial = parent._moonspec_verify_gate_result({"verdict": "FULLY_IMPLEMENTED"})
    assert initial.verdict == "NO_DETERMINATION"
    gate = parent._moonspec_verify_gate_result(report)
    decision = decide_remediation_continuation(
        spec=spec,
        state=RemediationLoopState(
            loopId=spec.loop_id,
            phase="initial_verification_evaluating",
            consumedBudgets={},
        ),
        verdict=gate.verdict,
        gate_result_ref="artifact://objective",
    )
    assert decision.next_phase == "accepted"
    parent._publish_context["moonSpecGate"] = gate.to_payload()
    assert parent._issue_implement_pr_required(), (
        "Accepted candidate still needs its PR"
    )
    # Later output cannot rewrite the initial observation or its artifact.
    parent._record_assessment_context(
        {"assessmentVerdict": "FULLY_IMPLEMENTED", "assessmentArtifactRef": "later"}
    )
    assert parent._assessment_context["assessmentArtifactRef"] == "initial"
    assert parent._assessment_context["assessmentVerdict"] == initial_verdict
    store = ArtifactStore({"objective": report})
    final_inputs = dict(
        steps[-1]["tool"]["inputs"],
        previousOutputs={"moonSpecVerifyArtifactRef": "objective"},
    )
    result = await update_github_issue_status(
        final_inputs, {"temporal_artifact_service": store}
    )
    assert result.status == "FAILED"
    assert state["state"] == "open"
    assert not any(method != "GET" for method, _ in requests)
    assert store.reads == ["objective"]
    # Land identical content as a squash-shaped commit on the real target ref.
    squash = git(
        repo,
        "commit-tree",
        git(repo, "rev-parse", "HEAD^{tree}"),
        "-p",
        "release",
        "-m",
        "squash",
    )
    git(repo, "update-ref", "refs/heads/release", squash)
    current.update(portable.capture(repo, "example/repo", "release", target_mode=True))
    assert portable.reuse(report, current)["completionEligible"]
    # Rebinding target observation keeps the original tested subject/evidence.
    report["validatedRefs"]["acceptance"]["completionTarget"] = current[
        "completionTarget"
    ]
    parent._publish_context["moonSpecGate"] = report
    assert not parent._issue_implement_pr_required()
    result = await update_github_issue_status(
        final_inputs, {"temporal_artifact_service": store}
    )
    assert result.status == "COMPLETED", result.outputs
    assert state["state"] == "closed"
    assert result.outputs["sideEffect"]["operation"] == "github.issue.close"
    assert requests.count(("PATCH", "/repos/example/repo/issues/1")) == 1


@pytest.mark.asyncio
async def test_source_mismatch_expiry_and_unreadable_durable_proof_withhold_completion(
    candidate, github_boundary
):
    _, _, report = candidate
    state, requests = github_boundary
    for defect in ("source", "expiry", "missing-ref"):
        candidate_report = copy.deepcopy(report)
        if defect == "source":
            candidate_report["validatedRefs"]["acceptance"]["scope"]["sourceRef"] = (
                "example/repo#2"
            )
        if defect == "expiry":
            candidate_report["validatedRefs"]["acceptance"]["freshness"][
                "validUntil"
            ] = "2000-01-01T00:00:00Z"
        store = ArtifactStore(
            {} if defect == "missing-ref" else {"proof": candidate_report}
        )
        result = await update_github_issue_status(
            {
                "repository": "example/repo",
                "issueNumber": 1,
                "mode": "finalize_after_pr_or_done",
                "previousOutputs": {
                    "moonSpecVerifyArtifactRef": "proof",
                    "moonSpecVerify": report,
                    "assessmentVerdict": "FULLY_IMPLEMENTED",
                },
            },
            {"temporal_artifact_service": store},
        )
        assert result.status == "FAILED"
        assert result.outputs["remainingEvidence"]
    assert state["state"] == "open"
    assert not requests


@pytest.mark.asyncio
async def test_jira_finalizer_uses_same_live_target_contract(
    candidate, github_boundary
):
    repo, current, report = candidate
    report["validatedRefs"]["acceptance"]["scope"]["sourceRef"] = "EX-1"
    calls = []

    class Jira:
        async def get_issue(self, request):
            return {
                "key": "EX-1",
                "fields": {"status": {"name": "Done" if calls else "In Progress"}},
            }

        async def get_transitions(self, request):
            return {
                "transitions": [
                    {"id": "finish", "name": "Finish", "to": {"name": "Done"}}
                ]
            }

        async def transition_issue(self, request):
            calls.append(request.transition_id)
            return {}

    inputs = {
        "issueKey": "EX-1",
        "repository": "example/repo",
        "mode": "finalize_after_pr_or_done",
        "verificationPayload": report,
    }
    blocked = await update_jira_issue_status(inputs, jira_service_factory=Jira)
    assert blocked.status == "FAILED" and not calls
    git(repo, "update-ref", "refs/heads/release", git(repo, "rev-parse", "HEAD"))
    current.update(portable.capture(repo, "example/repo", "release", target_mode=True))
    report["validatedRefs"]["acceptance"]["completionTarget"] = current[
        "completionTarget"
    ]
    completed = await update_jira_issue_status(inputs, jira_service_factory=Jira)
    assert completed.status == "COMPLETED", completed.outputs
    assert completed.outputs["sideEffect"]["operation"] == "jira.transition"
    assert completed.outputs["sideEffect"]["target"] == "EX-1"
    unchanged = await update_jira_issue_status(inputs, jira_service_factory=Jira)
    assert unchanged.outputs["decision"] == "already_satisfied"
    assert "sideEffect" not in unchanged.outputs
    assert calls == ["finish"]


@pytest.mark.asyncio
async def test_unavailable_mandatory_check_preserves_independent_checks_without_completion(
    candidate, github_boundary, tmp_path, monkeypatch
):
    _, _, report = candidate
    state, requests = github_boundary
    # Independent implementation checks actually ran in the fixture. A required
    # additional command is unavailable; neither that nor absent deployment
    # approval waives it or causes a production mutation.
    assert (tmp_path / "AC-1.json").is_file()
    with pytest.raises(FileNotFoundError):
        subprocess.run([str(tmp_path / "unavailable-required-check")], check=True)
    report["validatedRefs"]["acceptance"]["scope"]["requirementIds"].append("AC-3")
    parent = run_module.MoonMindRunWorkflow()
    monkeypatch.setattr(run_module.workflow, "patched", lambda _: True)
    monkeypatch.setattr(run_module.workflow, "now", lambda: datetime.now(timezone.utc))
    parent._assessment_context = {"assessmentVerdict": "PARTIALLY_IMPLEMENTED"}
    gate = parent._moonspec_verify_gate_result(report)
    assert gate.verdict == "NO_DETERMINATION"
    assert "mandatory requirement evidence" in gate.downgrade_reason
    blocked = await update_github_issue_status(
        {
            "repository": "example/repo",
            "issueNumber": 1,
            "mode": "finalize_after_pr_or_done",
            "verificationPayload": report,
        }
    )
    assert blocked.status == "FAILED" and blocked.outputs["remainingEvidence"]
    assert state["state"] == "open" and not requests


@pytest.mark.asyncio
@pytest.mark.parametrize("require_verification", [True, False])
@pytest.mark.parametrize("defect", [None, "url", "repository", "head", "branch", "issue", "closed", "draft"])
async def test_jira_review_validates_actual_pr_handoff(
    candidate, pull_request, github_boundary, require_verification, defect,
):
    _, _, report = candidate
    report["validatedRefs"]["acceptance"]["scope"]["sourceRef"] = "EX-1"
    transitions = []

    class Jira:
        async def get_issue(self, request):
            return {"fields": {"status": {"name": "Review" if transitions else "In Progress"}}}

        async def get_transitions(self, request):
            return {"transitions": [{"id": "review", "to": {"name": "Review"}}]}

        async def transition_issue(self, request):
            transitions.append(request.transition_id)
            return {}

    inputs = {
        "issueKey": "EX-1", "repository": "example/repo",
        "mode": "finalize_after_pr_or_done", "requireVerification": require_verification,
        "pullRequestUrl": pull_request["html_url"], "verificationPayload": report,
        "previousOutputs": {"publishContext": {
            "headSha": pull_request["head"]["sha"], "branch": "feature",
        }},
    }
    if defect == "url":
        inputs["pullRequestUrl"] = "arbitrary text"
    elif defect == "repository":
        inputs["pullRequestUrl"] = "https://github.com/example/other/pull/2"
    elif defect == "head":
        pull_request["head"]["sha"] = "0" * 40
    elif defect == "branch":
        pull_request["head"]["ref"] = "other"
    elif defect == "issue":
        pull_request["title"] = "EX-10"
        pull_request["body"] = "Implements EX-10"
    elif defect == "closed":
        pull_request["state"] = "closed"
    elif defect == "draft":
        pull_request["draft"] = True
    result = await update_jira_issue_status(inputs, jira_service_factory=Jira)
    assert result.status == ("FAILED" if defect else "COMPLETED"), result.outputs
    assert transitions == ([] if defect else ["review"])


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["content", "expiry", "source", "invalid", "missing-head"])
async def test_jira_review_rejects_stale_or_incomplete_candidate_proof(
    candidate, pull_request, github_boundary, defect,
):
    _, _, report = candidate
    binding = report["validatedRefs"]["acceptance"]
    binding["scope"]["sourceRef"] = "EX-1"
    inputs = {
        "issueKey": "EX-1", "repository": "example/repo",
        "mode": "finalize_after_pr_or_done", "requireVerification": True,
        "pullRequestUrl": pull_request["html_url"], "verificationPayload": report,
        "previousOutputs": {"publishContext": {
            "headSha": pull_request["head"]["sha"], "branch": "feature",
        }},
    }
    if defect == "content":
        binding["subject"]["contentDigest"] = "git-tree:" + "0" * 40
    elif defect == "expiry":
        binding["freshness"]["validUntil"] = "2000-01-01T00:00:00Z"
    elif defect == "source":
        binding["scope"]["sourceRef"] = "EX-10"
    elif defect == "invalid":
        report["invalid"] = True
    else:
        inputs.pop("previousOutputs")
        inputs.pop("verificationPayload")
        inputs["requireVerification"] = False

    def no_jira():
        raise AssertionError("Unvalidated evidence must never reach Jira")

    result = await update_jira_issue_status(inputs, jira_service_factory=no_jira)
    assert result.status == "FAILED" and result.outputs["remainingEvidence"]


@pytest.mark.asyncio
# "origin/release" is the remote-tracking name a workspace records as its
# publish base; "advanced" is a later merge landing on the target after ours.
@pytest.mark.parametrize("target", [None, "release", "origin/release"])
@pytest.mark.parametrize("defect", [None, "advanced", "open", "head", "issue", "target", "configured-target", "number", "moved", "missing", "unverified", "unverified-moved", "promised"])
async def test_post_merge_activity_validates_real_merge_before_github_completion(
    candidate, pull_request, github_boundary, monkeypatch, target, defect,
):
    from moonmind.schemas.temporal_models import MergeAutomationStartInput
    from moonmind.workflows.temporal.activity_runtime import TemporalIntegrationActivities
    from moonmind.workflows.temporal.runtime import managed_api_key_resolve
    from moonmind.workflows.temporal.workflows import merge_automation as merge_module

    repo, _, _ = candidate
    issue, requests = github_boundary
    # Actual squash-shaped landing retains tested content but a different SHA.
    squash = git(repo, "commit-tree", git(repo, "rev-parse", "HEAD^{tree}"), "-p", "release", "-m", "merge fixture")
    git(repo, "update-ref", "refs/heads/release", squash)
    pull_request.update(state="closed", merged=True, merge_commit_sha=squash)
    parent = run_module.MoonMindRunWorkflow()
    parent._repo = "example/repo"
    parent._publish_context.update(branch="feature", baseRef=target)
    monkeypatch.setattr(run_module.workflow, "patched", lambda _: True)
    # This historical fixture has no frozen execution-plan repository snapshot;
    # the acquisition owner therefore delegates to its recorded default binding.
    monkeypatch.setattr(
        managed_api_key_resolve,
        "acquire_admitted_repository_use",
        AsyncMock(return_value=(None, None)),
    )
    completion_target = "refs/heads/feature" if defect == "configured-target" else "refs/heads/release" if target == "release" else ""
    payload = parent._build_merge_gate_start_payload(
        parameters={"publishMode": "pr", "mergeAutomation": {"enabled": True},
                    "workflow": {"inputs": {"github_issue": {"repository": "example/repo", "number": 1},
                                            "completion_target_ref": completion_target}}},
        pull_request_url=pull_request["html_url"], head_sha=pull_request["head"]["sha"],
        parent_workflow_id="mm:acceptance", parent_run_id="run-1",
    )
    gate = merge_module.MoonMindMergeAutomationWorkflow()
    gate._input = MergeAutomationStartInput.model_validate(payload)
    monkeypatch.setattr(gate, "_publish_visibility", lambda: None)
    if defect == "open":
        pull_request.update(state="open", merged=False)
    elif defect == "head":
        pull_request["head"]["sha"] = "0" * 40
    elif defect == "issue":
        pull_request["body"] = "Closes example/repo#10"
    elif defect == "target":
        pull_request["base"]["ref"] = "other"
    elif defect == "promised":
        pull_request["body"] += "\nMoonMind publishes the current Unverified criteria."
    elif defect in {"unverified", "unverified-moved"}:
        pull_request["body"] = (
            "Refs example/repo#1\n<!-- moonmind:unverified:start -->\n"
            "## Unverified criteria\n- Native playback not run.\n"
            "<!-- moonmind:unverified:end -->"
        )
        if defect == "unverified-moved":
            git(repo, "update-ref", "refs/heads/release", git(repo, "rev-parse", "HEAD"))
    elif defect == "number":
        gate._input.pull_request.number = 3
    elif defect == "moved":
        git(repo, "update-ref", "refs/heads/release", git(repo, "rev-parse", "HEAD"))
    elif defect == "advanced":
        later = git(repo, "commit-tree", git(repo, "rev-parse", "HEAD^{tree}"), "-p", squash, "-m", "later merge")
        git(repo, "update-ref", "refs/heads/release", later)
    succeeds = defect in {None, "advanced"}

    async def dispatch(name, activity_payload, **kwargs):
        assert name == "merge_automation.complete_post_merge_github"
        assert activity_payload["pullRequest"]["headSha"] == payload["pullRequest"]["headSha"]
        assert activity_payload["postMergeGithub"].get("completionTargetRef", "") == completion_target
        if defect == "missing":
            activity_payload.pop("pullRequest")
        return await TemporalIntegrationActivities.merge_automation_complete_post_merge_github(
            object(), activity_payload,
        )

    monkeypatch.setattr(merge_module.workflow, "execute_activity", dispatch)
    completed = await gate._complete_post_merge_github(resolver_disposition="merged")
    assert completed is succeeds, gate._post_merge_github_result
    assert issue["state"] == ("closed" if succeeds else "open")
    assert any(method != "GET" for method, _ in requests) is succeeds
    if defect == "unverified":
        # The issue stays incomplete, but the merge into the requested target
        # was confirmed. Losing the target or a promised report is an error.
        assert gate._summary_payload()["status"] == "merged"
        assert gate._post_merge_github_result["status"] == "verification_blocked"
        assert "Native playback not run." in gate._post_merge_github_result["remainingEvidence"]
    elif not succeeds:
        assert gate._summary_payload()["status"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("proof", ["verified", "unverified", "omitted", "defect"])
async def test_already_landed_no_code_result_reaches_truthful_verification(
    candidate, pull_request, github_boundary, monkeypatch, proof
):
    """Already-landed code needs no new commit, but completion needs all proof."""
    repo, current, report = candidate
    issue, requests = github_boundary
    squash = git(repo, "commit-tree", git(repo, "rev-parse", "HEAD^{tree}"),
                 "-p", "release", "-m", "previously merged implementation")
    git(repo, "update-ref", "refs/heads/release", squash)
    pull_request.update(state="closed", merged=True, merge_commit_sha=squash)
    git(repo, "checkout", "release")
    before = git(repo, "rev-parse", "HEAD")
    current.update(portable.capture(repo, "example/repo", "release", target_mode=True))
    binding = report["validatedRefs"]["acceptance"]
    binding["completionTarget"] = current["completionTarget"]
    if proof in {"unverified", "defect"}:
        binding["evidence"][1] = {
            "requirementId": "AC-2",
            "status": "UNVERIFIED",
            "unverified": {
                "reason": "Protected live integration cannot execute in this runtime.",
                "verifiableBy": "The authorized protected-workflow runner",
            },
        }
    elif proof == "omitted":
        binding["evidence"].pop()
    parent = run_module.MoonMindRunWorkflow()
    parent._repo = "example/repo"
    monkeypatch.setattr(run_module.workflow, "patched", lambda _: True)
    monkeypatch.setattr(run_module.workflow, "now", lambda: datetime.now(timezone.utc))
    parent._record_no_commit_publish_evidence({"push_status": "no_commits"})
    assert parent._has_no_commit_publish_evidence()
    # A no-code transport outcome or an agent's advisory booleans is not proof.
    assert parent._target_acceptance_evidence() is None
    if proof == "defect":
        failed = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", "import app; assert app.value() == 0"],
            cwd=repo, capture_output=True, text=True, check=False,
        )
        assert failed.returncode != 0
        binding["evidence"][0]["status"] = "FAILED"
        report.update(verdict="ADDITIONAL_WORK_NEEDED", recommendedNextAction="stop")
    gate = parent._moonspec_verify_gate_result(report)
    parent._publish_context["moonSpecGate"] = gate.to_payload()
    # An explicitly Unverified row is truthful delivery evidence, not a
    # discovered implementation defect. The advisory verdict in this legacy
    # fixture cannot supply target acceptance when a required row is omitted.
    assert (gate.verdict == "FULLY_IMPLEMENTED") is (proof != "defect")
    assert (parent._target_acceptance_evidence() is not None) is (proof in {"verified", "unverified"})
    store = ArtifactStore({"current-verification": report})
    result = await update_github_issue_status(
        {
            "repository": "example/repo", "issueNumber": 1,
            "mode": "finalize_after_pr_or_done",
            "previousOutputs": {
                "moonSpecVerifyArtifactRef": "current-verification",
                "push_status": "no_commits",
                "repositoryCodeChangeRequired": False,
                "completionProven": True,
            },
        },
        {"temporal_artifact_service": store},
    )
    assert result.status == ("COMPLETED" if proof == "verified" else "FAILED")
    assert issue["state"] == ("closed" if proof == "verified" else "open")
    assert requests.count(("PATCH", "/repos/example/repo/issues/1")) == (1 if proof == "verified" else 0)
    if proof != "verified":
        assert not any(method != "GET" for method, _ in requests)
    if proof == "unverified":
        assert result.outputs["decision"] == "blocked"
        assert "Unverified acceptance criteria remain: AC-2" in result.outputs["remainingEvidence"]
        assert binding["evidence"][1]["status"] == "UNVERIFIED"
    assert git(repo, "rev-parse", "HEAD") == before
    assert git(repo, "status", "--porcelain") == ""
