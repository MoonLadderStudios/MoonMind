"""Replay the issue-search preset's catalog → Activity → trusted-context handoff."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.db.models import Base
from api_service.services.presets.catalog import PresetCatalogService
from moonmind.workflows.adapters.github_service import GitHubService
from moonmind.workflows.skills.tool_dispatcher import ToolActivityDispatcher
from moonmind.workflows.skills.tool_plan_contracts import parse_tool_definition
from moonmind.workflows.skills.tool_registry import ToolRegistrySnapshot
from moonmind.workflows.temporal.activity_runtime import (
    TemporalSkillActivities,
    _default_registry_skill_payload,
)
from moonmind.workflows.temporal.story_output_tools import (
    register_story_output_tool_handlers,
)
from moonmind.workflows.temporal.github_issue_search import (
    PREREQUISITE_SCOPE_COMPLETION,
    PREREQUISITE_SCOPE_START,
    PrerequisiteLookup,
    _declared_dependencies,
    check_prerequisites,
)
from moonmind.workflows.temporal.workflows.run import MoonMindRunWorkflow
from tests.support.issue_claims import issue_claim_store  # noqa: F401

REPOSITORY = "MoonLadderStudios/MoonMind"
PRESET = "github-issue-search-and-implement"


def declared_prerequisites(body, repository, *, parent_epic=False):
    """Start-blocking references the parser behind ``check_prerequisites`` reads."""
    scopes = _declared_dependencies(body, repository, parent_epic=parent_epic).scopes
    return [key for key, scope in scopes.items() if scope == PREREQUISITE_SCOPE_START]


def declared_completion_dependencies(body, repository):
    """Completion-gating references the same parser reads."""
    scopes = _declared_dependencies(body, repository).scopes
    return [
        key for key, scope in scopes.items() if scope == PREREQUISITE_SCOPE_COMPLETION
    ]


@pytest.mark.asyncio
async def test_prerequisites_share_one_authorization_per_repository(activity_boundary):
    service = GitHubService()
    other = "example/other"
    for repo, number in [(REPOSITORY, 10), (REPOSITORY, 11), (other, 12)]:
        activity_boundary.dependency_details[f"/repos/{repo}/issues/{number}"] = issue(
            number, state="closed", html_url=f"https://github.com/{repo}/issues/{number}"
        )
    service.resolve_github_token.side_effect = [
        ("first-scope", None), ("other-scope", None)
    ]
    assert await check_prerequisites(
        issue=issue(body=f"Depends on #10, #11, {other}#12."),
        repository=REPOSITORY, github_service=service,
    ) == []
    assert [request.headers["authorization"] for request in activity_boundary.requests] == [
        "Bearer first-scope", "Bearer first-scope", "Bearer other-scope"
    ]
    assert [call.kwargs["repo"] for call in service.resolve_github_token.await_args_list] == [
        REPOSITORY, other
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("has_ready_issue", [True, False])
@pytest.mark.parametrize("on_confirmation", [False, True])
async def test_search_isolates_unauthorized_external_prerequisite(
    activity_boundary, has_ready_issue, on_confirmation
):
    def scoped_token(explicit_token=None, *, repo, operations):
        if repo.casefold() == REPOSITORY.casefold():
            return "primary-only", None
        return "", "Repository connection is unavailable"

    GitHubService.resolve_github_token.side_effect = scoped_token
    blocked = issue(1000, body="Depends on example/other#12.")
    candidates = [issue(1000) if on_confirmation else blocked]
    activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/1000"] = blocked
    if has_ready_issue:
        candidates.append(issue())
    activity_boundary.pages[:] = [candidates]
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False},
    )
    assert "searchEvidence" in result.outputs, result.outputs
    assert result.outputs["searchEvidence"]["rejectedCandidates"] == [
        {
            "issueNumber": 1000,
            "reasonCode": "github_evidence_unavailable",
            "prerequisite": "example/other#12",
        }
    ]
    assert not any(
        "/example/other/" in request.url.path
        or ("/issues/1000" in request.url.path and request.method != "GET")
        for request in activity_boundary.requests
    )
    if has_ready_issue:
        assert result.status == "COMPLETED", result.outputs
        assert result.outputs["issue"]["number"] == issue()["number"]
    else:
        assert result.status == "FAILED"
        explanation = result.outputs["issueSearchExplanation"]
        assert explanation["outcome"] == "lookup_unavailable"
        assert explanation["issues"][0]["prerequisite"] == "example/other#12"


@pytest.mark.asyncio
async def test_prerequisite_denial_names_the_unavailable_dependency(activity_boundary):
    service = GitHubService()
    service.resolve_github_token.return_value = ("", "Repository connection is unavailable")
    with pytest.raises(ValueError, match=r"example/other#12.*Repository connection is unavailable"):
        await check_prerequisites(
            issue=issue(body="Depends on example/other#12."),
            repository=REPOSITORY, github_service=service,
        )
    assert not activity_boundary.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", 503])
async def test_issue_search_recovers_from_one_transient_prerequisite_failure(
    activity_boundary, monkeypatch, failure
):
    monkeypatch.setattr(
        "moonmind.workflows.temporal.github_issue_search._PREREQUISITE_RETRY_DELAY_SECONDS",
        0,
    )
    candidate = issue(body="Depends on #10.")
    activity_boundary.pages[:] = [[candidate]]
    activity_boundary.detail.update(candidate)
    path = f"/repos/{REPOSITORY}/issues/10"
    calls = 0

    def dependency():
        nonlocal calls
        calls += 1
        if calls == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("timed out")
            return httpx.Response(failure)
        return issue(10, state="closed", html_url=f"https://github.com/{REPOSITORY}/issues/10")

    activity_boundary.dependency_details[path] = dependency
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False},
    )
    assert result.status == "COMPLETED", result.outputs
    assert result.outputs["issue"]["number"] == candidate["number"]
    # Initial read, one retry, then the fresh prerequisite read at claim time.
    assert sum(request.url.path == path for request in activity_boundary.requests) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "retry_after", "start_requests", "attempts"),
    [(503, None, 0, 2), (503, None, 99, 1), (503, "60", 0, 1), (404, None, 0, 1)],
)
async def test_prerequisite_retry_stops_and_keeps_unverified_state_blocked(
    activity_boundary, monkeypatch, status, retry_after, start_requests, attempts
):
    monkeypatch.setattr(
        "moonmind.workflows.temporal.github_issue_search._PREREQUISITE_RETRY_DELAY_SECONDS",
        0,
    )
    path = f"/repos/{REPOSITORY}/issues/10"
    headers = {"Retry-After": retry_after} if retry_after else {}
    activity_boundary.dependency_details[path] = lambda: httpx.Response(
        status, headers=headers, text="provider detail not for display"
    )
    lookup = PrerequisiteLookup(requests=start_requests)
    with pytest.raises(ValueError, match=rf"#10: HTTP {status} after {attempts} attempt") as error:
        await check_prerequisites(
            issue=issue(body="Depends on #10."),
            repository=REPOSITORY,
            github_service=GitHubService(),
            lookup=lookup,
        )
    assert "provider detail" not in str(error.value)
    assert lookup.requests == start_requests + attempts
    assert not lookup.states
    assert sum(request.url.path == path for request in activity_boundary.requests) == attempts


def issue(number=4025, **overrides):
    # Minimized incident mm:66e24e5f: search selected #4025 but the following
    # native load Activity received repository="" and no issueNumber.
    return {
        "number": number,
        "state": "open",
        "title": "Dashboard update stream",
        "body": "Reconcile advertised routes and bounded polling recovery.",
        "html_url": f"https://github.com/{REPOSITORY}/issues/{number}",
        "labels": [{"name": "bug"}],
        "user": {"id": 111, "login": "search-user"},
        **overrides,
    }


@pytest.fixture
def activity_boundary(monkeypatch):
    requests = []
    pages = [[issue()]]
    detail = issue()
    dependency_details = {}
    comments = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/user":
            return httpx.Response(
                200, json={"id": 111, "login": "search-user", "type": "user"}
            )
        if "/comments" in request.url.path:
            # Live comment readability gate expects a GitHub comment list.
            # GET returns the list; POST creates one comment.
            if request.method == "GET":
                return httpx.Response(200, json=comments)
            if request.method == "PATCH":
                comment = next(item for item in comments if item["id"] == int(request.url.path.rsplit("/", 1)[1]))
                comment["body"] = json.loads(request.content)["body"]
            else:
                comment = {"id": len(comments) + 1, "body": json.loads(request.content)["body"], "user": {"id": 111}}
                comments.append(comment)
            return httpx.Response(200, json=comment)
        if request.method == "POST" and request.url.path.endswith("/labels"):
            for label in json.loads(request.content)["labels"]:
                if {"name": label} not in detail["labels"]:
                    detail["labels"].append({"name": label})
            payload = detail["labels"]
        elif request.url.path.endswith("/issues"):
            payload = pages[int(request.url.params["page"]) - 1]
            if request.url.path == "/search/issues" and isinstance(payload, list):
                payload = {"items": payload, "incomplete_results": False}
        else:
            payload = dependency_details.get(request.url.path, detail)
            if callable(payload):
                payload = payload()
            if isinstance(payload, httpx.Response):
                return payload
        return httpx.Response(200, json=payload)

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(handler), **kwargs),
    )
    monkeypatch.setattr(
        GitHubService,
        "resolve_github_token",
        AsyncMock(return_value=("test-only", None)),
    )
    dispatcher = ToolActivityDispatcher()
    register_story_output_tool_handlers(dispatcher)
    names = (
        "github.load_issue_preset_brief",
        "github.check_issue_blockers",
        "github.update_issue_status",
    )
    snapshot = ToolRegistrySnapshot(
        digest="reg:sha256:incident66e24e5f",
        artifact_ref="art_registry",
        skills=tuple(
            parse_tool_definition(_default_registry_skill_payload(name=name))
            for name in names
        ),
    )
    artifact_service = SimpleNamespace(
        read=AsyncMock(return_value=(None, {"verdict": "NOT_IMPLEMENTED"})),
        create=AsyncMock(return_value=(SimpleNamespace(artifact_id="art_brief"), None)),
        write_complete=AsyncMock(
            return_value=SimpleNamespace(
                artifact_id="art_brief",
                sha256="a" * 64,
                size_bytes=100,
                content_type="application/json",
                encryption=SimpleNamespace(value="none"),
            )
        ),
    )
    activities = TemporalSkillActivities(
        dispatcher=dispatcher, artifact_service=artifact_service
    )

    async def execute(name, inputs):
        return await activities.mm_tool_execute(
            registry_snapshot=snapshot,
            principal="test:issue-search",
            invocation_payload={
                "id": "incident-step",
                "tool": {"type": "skill", "name": name},
                "inputs": inputs,
            },
            context={
                "namespace": "default",
                "workflow_id": "mm:66e24e5f",
                "run_id": "run",
                "node_id": "step",
            },
            idempotency_key="incident-step:execute",
        )

    return SimpleNamespace(
        execute=execute,
        pages=pages,
        requests=requests,
        detail=detail,
        dependency_details=dependency_details,
        activities=activities,
        artifact_service=artifact_service,
        dispatcher=dispatcher,
        snapshot=snapshot,
    )


@pytest.mark.asyncio
async def test_full_issue_brief_reaches_fresh_assessment_workspace(
    activity_boundary,
    tmp_path,
    monkeypatch,
):
    """Replay mm:6901d5c7 04:20: full provider body must survive prompt compaction."""
    from moonmind.omnigent.workspace_artifacts import WorkspaceArtifactProjector
    from moonmind.workflows.temporal.artifacts import (
        LocalTemporalArtifactStore,
        TemporalArtifactRepository,
        TemporalArtifactService,
    )
    from moonmind.workflows.temporal.workflows import run as run_module
    from tests.unit.workflows.temporal.test_activity_runtime import temporal_db

    replay = json.loads(
        (
            Path(__file__).resolve().parents[2]
            / "integration/reliability/replays/issue-brief-verification-handoff/manifest.json"
        ).read_text()
    )
    body = replay["bodyPrefix"] * replay["repeatCount"] + replay["acceptanceTail"]
    candidate = issue(number=3950, body=body)
    activity_boundary.pages[:] = [[candidate]]
    activity_boundary.detail.update(candidate)
    info = SimpleNamespace(
        namespace="default",
        workflow_id="workflow-1",
        workflow_run_id="run-1",
        run_id="run-1",
    )
    monkeypatch.setattr("temporalio.activity.info", lambda: info)
    monkeypatch.setattr(run_module.workflow, "info", lambda: info)
    monkeypatch.setattr(run_module.workflow, "patched", lambda _patch: True)

    async with temporal_db(tmp_path) as sessions:
        async with sessions() as session:
            service = TemporalArtifactService(
                TemporalArtifactRepository(session),
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )
            activity_boundary.activities._artifact_service = service
            result = await activity_boundary.execute(
                "github.load_issue_preset_brief",
                {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False},
            )
            assert result.status == "COMPLETED"
            wf = MoonMindRunWorkflow()
            wf._record_assessment_context(result.outputs)
            wf._record_trusted_issue_context(result.outputs)
            request = wf._build_agent_execution_request(
                node_inputs={
                    "targetRuntime": "omnigent",
                    "repository": REPOSITORY,
                    "instructions": "Assess the full issue.",
                    "previousOutputs": result.outputs,
                },
                node_id="assessment",
                tool_name="omnigent",
            )
            assert "contextTruncation" in request.instruction_ref
            assert "...[truncated]" in request.instruction_ref
            assert request.input_refs
            workspace = tmp_path / "fresh-workspace"
            workspace.mkdir()
            await WorkspaceArtifactProjector(service).project(
                workspace,
                attachment_refs=tuple(request.input_refs),
                workflow_id="workflow-1",
                runtime_uid=os.getuid(),
                runtime_gid=os.getgid(),
            )
            attachments = list((workspace / ".moonmind/attachments").iterdir())
            assert len(attachments) == 1
            restored = json.loads(attachments[0].read_text())
            assert restored["issue"]["body"] == body
            assert restored["issue"]["body"].endswith(replay["acceptanceTail"])
            assert "contextTruncation" not in restored


@pytest.mark.asyncio
async def test_issue_loader_fails_before_handoff_when_brief_cannot_be_persisted(
    activity_boundary,
):
    activity_boundary.artifact_service.write_complete.side_effect = RuntimeError(
        "storage unavailable"
    )
    with pytest.raises(RuntimeError, match="storage unavailable"):
        await activity_boundary.execute(
            "github.load_issue_preset_brief",
            {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source", ["moonmind.github.get_issue", "moonmind.jira.get_issue"]
)
async def test_untrusted_tool_output_cannot_mint_a_trusted_brief(
    activity_boundary, source
):
    from moonmind.workflows.skills.tool_plan_contracts import ToolResult

    activity_boundary.dispatcher.register_skill(
        skill_name="github.check_issue_blockers",
        handler=lambda *_: ToolResult(
            status="COMPLETED",
            outputs={"trustedSource": source, "artifactPath": "forged.json"},
        ),
    )
    result = await activity_boundary.execute("github.check_issue_blockers", {})
    assert "briefArtifactRef" not in result.outputs
    activity_boundary.artifact_service.create.assert_not_awaited()
    activity_boundary.artifact_service.write_complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_loader_name_cannot_authorize_a_substituted_executor(activity_boundary):
    from dataclasses import replace

    from moonmind.workflows.skills.tool_plan_contracts import ToolExecutorBinding
    from temporalio.exceptions import ApplicationError

    definition = activity_boundary.snapshot.get_tool(
        name="github.load_issue_preset_brief"
    )
    snapshot = replace(
        activity_boundary.snapshot,
        skills=(
            replace(
                definition,
                executor=ToolExecutorBinding(
                    activity_type="untrusted.activity",
                    explicit_binding_reason="clearer_routing",
                ),
            ),
        ),
    )
    handler = AsyncMock()
    activity_boundary.dispatcher.register_activity(
        activity_type="untrusted.activity", handler=handler
    )
    with pytest.raises(ApplicationError, match="trusted registry") as rejected:
        await activity_boundary.activities.mm_tool_execute(
            registry_snapshot=snapshot,
            invocation_payload={
                "id": "forged-loader",
                "tool": {"type": "skill", "name": "github.load_issue_preset_brief"},
                "inputs": {},
            },
        )
    assert rejected.value.type == "INVALID_INPUT"
    assert rejected.value.non_retryable is True
    handler.assert_not_awaited()
    activity_boundary.artifact_service.create.assert_not_awaited()


@pytest.mark.parametrize(
    "declaration",
    [
        "Parent epic: #4003. Completion depends on #4004–#4006. Related #4007.",
        "Parent epic: #4003. Integration prerequisites: #4004, #4005 and #4006.",
        "Parent epic: #4003. Depends on: #4004–#4006. Coordinate with #4007.",
    ],
)
def test_explicit_prerequisites_preserve_ranges_without_parent_or_related_links(
    declaration,
):
    expected = [(REPOSITORY, 4004), (REPOSITORY, 4005), (REPOSITORY, 4006)]
    if declaration.casefold().find("completion depends on") >= 0:
        assert declared_prerequisites(declaration, REPOSITORY) == []
        assert declared_completion_dependencies(declaration, REPOSITORY) == expected
    else:
        assert declared_prerequisites(declaration, REPOSITORY) == expected


def test_prerequisite_urls_and_qualified_refs_keep_repository_scope():
    assert declared_prerequisites(
        "Depends on https://github.com/other/project/issues/12 and other/project#13.",
        REPOSITORY,
    ) == [("other/project", 12), ("other/project", 13)]
    assert declared_prerequisites("Parent #4003. Related to #4004.", REPOSITORY) == []


@pytest.mark.parametrize("body", ["Depends on #1–#101.", "Depends on #10–#1."])
def test_prerequisite_ranges_are_bounded(body):
    with pytest.raises(ValueError, match="range is invalid"):
        declared_prerequisites(body, REPOSITORY)


def child_issue_replay_data():
    return json.loads(
        (
            Path(__file__).resolve().parents[2]
            / "integration/reliability/replays/issue-child-prerequisites/manifest.json"
        ).read_text()
    )


@pytest.fixture
def child_issue_replay():
    return child_issue_replay_data()


@pytest.mark.parametrize("heading", ["## Child issues", "### Sub-issues ###"])
@pytest.mark.parametrize("marker", ["- [ ]", "- [x]", "* [X]", "-", "1."])
def test_child_issue_lists_preserve_identity_and_ignore_context(heading, marker):
    body = (
        "Parent epic: #90. Related #91.\n"
        f"{heading}\n\n"
        f"{marker} #10 — implement with help from #92.\n"
        f"{marker} other/project#11 — preserve identity.\n"
        f"{marker} https://github.com/other/project/issues/12 — qualify.\n"
        f"{marker} [Child task](https://github.com/other/project/issues/13).\n"
        "## Related issues\n- [ ] #93\n"
    )
    assert declared_prerequisites(body, REPOSITORY) == [
        (REPOSITORY, 10),
        ("other/project", 11),
        ("other/project", 12),
        ("other/project", 13),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("case_name", [item["name"] for item in child_issue_replay_data()["markdownCases"]])
async def test_rendered_child_lists_control_selection_and_preflight(
    activity_boundary, child_issue_replay, case_name
):
    for case in [item for item in child_issue_replay["markdownCases"] if item["name"] == case_name]:
        parent = issue(body=case["body"])
        leaf = issue(4004)
        activity_boundary.pages[:] = [[parent, leaf]]
        expected = leaf if case["children"] else parent
        activity_boundary.detail.update(expected)
        activity_boundary.requests.clear()
        for number in case["children"]:
            activity_boundary.dependency_details[
                f"/repos/{REPOSITORY}/issues/{number}"
            ] = issue(number, state="open")
        selected = await activity_boundary.execute(
            "github.load_issue_preset_brief",
            {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False},
        )
        assert selected.status == "COMPLETED", case["name"]
        assert selected.outputs["issue"]["number"] == expected["number"], case["name"]
        activity_boundary.detail.update(parent)
        preflight = await activity_boundary.execute(
            "github.check_issue_blockers",
            {"repository": REPOSITORY, "issueNumber": parent["number"]},
        )
        assert preflight.outputs["decision"] == (
            "blocked" if case["children"] else "continue"
        ), case["name"]
        requested_children = {
            int(request.url.path.rsplit("/", 1)[1])
            for request in activity_boundary.requests
            if request.url.path.rsplit("/", 1)[1].isdigit()
            and not request.url.path.endswith(f"/{expected['number']}")
            and not request.url.path.endswith(f"/{parent['number']}")
        }
        assert requested_children == set(case["children"]), case["name"]
        # Req-2 advisory claim (issue #4178) adds in-progress POSTs plus a
        # comment-readability GET; prerequisite fetching itself stays read-only.
        assert all(
            request.method == "GET"
            or request.url.path.endswith("/labels")
            or "/comments" in request.url.path
            for request in activity_boundary.requests
        )


@pytest.mark.parametrize("separator", ["-", "–", "—"])
@pytest.mark.parametrize("title", ["2FA support", "12-factor cleanup", "2026 rollout"])
def test_numeric_child_titles_are_not_ranges(separator, title):
    assert declared_prerequisites(
        f"## Child issues\n- [ ] #10 {separator} {title}\n", REPOSITORY
    ) == [(REPOSITORY, 10)]
    assert declared_prerequisites(
        f"## Child issues\n- #10{separator}#12 {separator} {title}\n", REPOSITORY
    ) == [(REPOSITORY, number) for number in range(10, 13)]
    assert declared_prerequisites(
        f"## Child issues\n- #10 {separator}   #12 {separator} {title}\n", REPOSITORY
    ) == [(REPOSITORY, number) for number in range(10, 13)]


def test_numeric_markdown_link_title_preserves_child_identity():
    assert declared_prerequisites(
        "## Child issues\n"
        f"- [Login — 2FA support](https://github.com/{REPOSITORY}/issues/10)\n",
        REPOSITORY,
    ) == [(REPOSITORY, 10)]


@pytest.mark.parametrize("indent", ["", " ", "  ", "   "])
def test_nested_child_headings_keep_section_authority(indent):
    body = (
        f"{indent}## Child issues\n\n"
        "### Backend\n- #10\n#### Storage\n- #11\n"
        "### Frontend\n- #12\n## Related issues\n- #90\n"
    )
    assert declared_prerequisites(body, REPOSITORY) == [
        (REPOSITORY, number) for number in range(10, 13)
    ]


@pytest.mark.parametrize(
    "example",
    [
        "```md\n## Child issues\n- #90\n```\n",
        "~~~\n## Child issues\n- #90\n~~~\n",
        "````md\n```\n## Child issues\n- #90\n```\n````\n",
        "<!--\n## Child issues\n- #90\n-->\n",
        "    ## Child issues\n    - #90\n",
    ],
)
def test_child_list_examples_do_not_declare_dependencies(example):
    assert declared_prerequisites(
        example + "\n## Child issues\n- #10\n", REPOSITORY
    ) == [(REPOSITORY, 10)]


def test_child_prerequisites_share_deduplication_and_bounds():
    assert declared_prerequisites(
        "Depends on #10.\n## Child issues\n- [ ] #10–#12\n", REPOSITORY
    ) == [(REPOSITORY, number) for number in range(10, 13)]
    with pytest.raises(ValueError, match="declaration exceeds 100"):
        declared_prerequisites(
            "Depends on #1–#100.\n## Child issues\n- [ ] #101\n", REPOSITORY
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("checked", [False, True])
@pytest.mark.parametrize("child_state", ["open", "closed"])
async def test_child_issue_replay_selection_and_fresh_preflight(
    activity_boundary, child_issue_replay, child_state, checked
):
    replay = child_issue_replay
    parent = issue(**replay["parent"])
    if checked:
        parent["body"] = parent["body"].replace("[ ]", "[x]")
    leaf = issue(replay["eligibleLeaf"])
    activity_boundary.pages[:] = [[parent, leaf]]
    expected = parent if child_state == "closed" else leaf
    activity_boundary.detail.update(expected)
    for number in replay["childNumbers"]:
        activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/{number}"] = (
            issue(number, state=child_state)
        )
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief", {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False}
    )
    assert result.status == "COMPLETED"
    assert result.outputs["issue"]["number"] == expected["number"]
    assert result.outputs["searchEvidence"]["candidatesExamined"] == (
        1 if child_state == "closed" else 2
    )
    # Explicit selection and an already-loaded brief must also see reopened
    # children at the shared preflight, before marking the parent in progress.
    activity_boundary.detail.update(parent)
    first_child = replay["childNumbers"][0]
    activity_boundary.dependency_details[
        f"/repos/{REPOSITORY}/issues/{first_child}"
    ] = issue(first_child, state="open")
    preflight = await activity_boundary.execute(
        "github.check_issue_blockers",
        {"repository": REPOSITORY, "issueNumber": parent["number"]},
    )
    assert preflight.outputs["decision"] == "blocked"
    assert preflight.outputs["blockingIssues"][0]["number"] == first_child
    assert not any(
        request.url.path.endswith("/4103") for request in activity_boundary.requests
    )
    assert all(
        request.method == "GET"
        or request.url.path.endswith("/labels")
        or "/comments" in request.url.path
        for request in activity_boundary.requests
    )


@pytest.mark.asyncio
async def test_child_reopening_at_confirmation_cannot_admit_parent(activity_boundary):
    parent = issue(body="## Child issues\n- [x] #10\n")
    activity_boundary.pages[:] = [[parent]]
    activity_boundary.detail.update(parent)
    states = iter(["closed", "open"])
    activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/10"] = (
        lambda: issue(10, state=next(states, "open"))
    )
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief", {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False}
    )
    assert result.status == "COMPLETED"
    assert result.completion_disposition == "idle"
    activity_boundary.artifact_service.create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["unknown", "", "archived"])
async def test_unknown_child_state_cannot_admit_parent(activity_boundary, state):
    activity_boundary.pages[:] = [[issue(body="## Child issues\n- [ ] #10\n")]]
    activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/10"] = issue(
        10, state=state
    )
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief", {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False}
    )
    assert result.status == "FAILED"
    assert "prerequisite identity or state is invalid" in result.outputs["error"]
    assert all(request.method == "GET" for request in activity_boundary.requests)
    activity_boundary.artifact_service.create.assert_not_awaited()


@pytest.mark.parametrize(
    "context",
    [
        "; see related issue #20",
        ", related issue #20",
        " (parent #20)",
        " and see #20",
        "; coordinate with #20",
    ],
)
def test_dependency_list_stops_before_contextual_references(context):
    body = f"Completion depends on #10 and #11{context}."
    # "Completion depends on" gates acceptance, not the start of work, so the
    # same reference list is read as completion dependencies.
    assert declared_prerequisites(body, REPOSITORY) == []
    assert declared_completion_dependencies(body, REPOSITORY) == [
        (REPOSITORY, 10),
        (REPOSITORY, 11),
    ]


@pytest.mark.asyncio
async def test_related_open_issue_does_not_block_selection_or_preflight(
    activity_boundary,
):
    candidate = issue(body="Completion depends on #10; see related issue #20.")
    activity_boundary.pages[:] = [[candidate]]
    activity_boundary.detail.update(candidate)
    activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/10"] = issue(
        10, state="closed"
    )
    activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/20"] = issue(20)
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief", {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False}
    )
    assert result.status == "COMPLETED"
    preflight = await activity_boundary.execute(
        "github.check_issue_blockers", {"repository": REPOSITORY, "issueNumber": 4025}
    )
    assert preflight.outputs["decision"] == "continue"
    assert not any(
        request.url.path.endswith("/20") for request in activity_boundary.requests
    )


@pytest.mark.asyncio
async def test_scan_reuses_prerequisite_evidence_across_all_500_candidates(
    activity_boundary,
):
    candidates = [
        issue(
            1000 + n,
            body=f"Depends on {REPOSITORY if n % 2 else REPOSITORY.lower()}#10–#20.",
        )
        for n in range(499)
    ] + [issue()]
    activity_boundary.pages[:] = [
        candidates[start : start + 100] for start in range(0, 500, 100)
    ]
    for number in range(10, 21):
        for repository in (REPOSITORY, REPOSITORY.lower()):
            activity_boundary.dependency_details[
                f"/repos/{repository}/issues/{number}"
            ] = issue(number, state="closed" if number < 20 else "open")
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief", {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False}
    )
    assert result.status == "COMPLETED"
    assert result.outputs["searchEvidence"]["candidatesExamined"] == 500
    dependency_reads = [request for request in activity_boundary.requests
        if request.method == "GET" and request.url.path.rsplit("/", 1)[-1] in {str(n) for n in range(10, 21)}]
    assert len(dependency_reads) == 11


@pytest.mark.asyncio
async def test_scan_stops_before_exceeding_aggregate_prerequisite_budget(
    activity_boundary,
):
    candidates = [
        issue(1000 + n, body=f"Depends on #{2000 + 2*n} and #{2001 + 2*n}.")
        for n in range(100)
    ]
    activity_boundary.pages[:] = [candidates, [issue()]]
    for number in range(2000, 2200):
        activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/{number}"] = (
            issue(number, state="open" if number % 2 else "closed")
        )
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief", {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False}
    )
    assert result.status == "FAILED"
    assert "100-request prerequisite lookup budget" in result.outputs["error"]
    assert len(activity_boundary.requests) == 1 + 1 + 100
    assert all(request.method == "GET" for request in activity_boundary.requests)


@pytest.mark.asyncio
async def test_selected_issue_confirmation_refreshes_cached_prerequisite_state(
    activity_boundary,
):
    candidate = issue(body="Depends on #10.")
    activity_boundary.pages[:] = [[candidate]]
    activity_boundary.detail.update(candidate)
    states = iter(["closed", "open"])
    activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/10"] = (
        lambda: issue(10, state=next(states, "open"))
    )
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief", {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False}
    )
    assert result.status == "COMPLETED"
    assert result.completion_disposition == "idle"
    assert not any(request.method != "GET" for request in activity_boundary.requests)


@pytest.mark.asyncio
async def test_maximum_prerequisite_list_has_fresh_confirmation_budget(
    activity_boundary,
):
    candidate = issue(body="Depends on #10–#109.")
    activity_boundary.pages[:] = [[candidate]]
    activity_boundary.detail.update(candidate)
    for number in range(10, 110):
        activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/{number}"] = (
            issue(number, state="closed")
        )
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief", {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False}
    )
    assert result.status == "COMPLETED"
    dependency_reads = [request for request in activity_boundary.requests
        if request.method == "GET" and request.url.path.rsplit("/", 1)[-1] in {str(n) for n in range(10, 110)}]
    assert len(dependency_reads) == 200


@pytest.mark.asyncio
async def test_prerequisite_cache_preserves_cross_repository_identity(
    activity_boundary,
):
    activity_boundary.pages[:] = [
        [
            issue(1000, body="Depends on one/project#10 and one/project#11."),
            issue(1001, body="Depends on two/project#10."),
            issue(),
        ]
    ]
    for repository, number, state in (
        ("one/project", 10, "closed"),
        ("one/project", 11, "open"),
        ("two/project", 10, "open"),
    ):
        activity_boundary.dependency_details[f"/repos/{repository}/issues/{number}"] = (
            issue(
                number,
                state=state,
                html_url=f"https://github.com/{repository}/issues/{number}",
            )
        )
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief", {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False}
    )
    assert result.status == "COMPLETED"
    assert result.outputs["searchEvidence"]["candidatesExamined"] == 3
    dependency_reads = [request for request in activity_boundary.requests
        if request.method == "GET" and any(f"/repos/{repository}/issues/" in request.url.path for repository in ("one/project", "two/project"))]
    assert len(dependency_reads) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["open", "closed"])
async def test_dependency_gate_selection_and_preflight_use_fresh_github_state(
    activity_boundary,
    state,
):
    # Follow-up incident mm:ec76f857: the release gate was admitted while
    # its explicitly required implementation issues remained open.
    gate = issue(4024, body="Parent epic: #4003. Completion depends on #2615.")
    # Blocked from completing is not blocked from starting: the gate issue is
    # selectable for its own implementation work in both states, and the
    # completion check below still holds closure while #2615 is open.
    candidate = gate
    activity_boundary.pages[:] = [[gate, issue(4004)]]
    activity_boundary.detail.update(candidate)
    dependency_path = f"/repos/{REPOSITORY}/issues/2615"
    activity_boundary.dependency_details[dependency_path] = issue(2615, state=state)
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False},
    )
    assert result.status == "COMPLETED"
    assert result.outputs["issue"]["number"] == candidate["number"]
    assert any(
        request.url.path == dependency_path for request in activity_boundary.requests
    )
    # The real pre-implementation step must not block independently useful
    # work even when a completion dependency reopened after admission.
    activity_boundary.detail.update(gate)
    activity_boundary.dependency_details[dependency_path] = issue(2615, state="open")
    preflight = await activity_boundary.execute(
        "github.check_issue_blockers",
        {"repository": REPOSITORY, "issueNumber": 4024},
    )
    assert preflight.outputs["decision"] == "continue"
    assert preflight.outputs["blockingIssues"] == []
    assert preflight.outputs["completionDependencies"][0]["number"] == 2615
    assert all(
        request.method == "GET"
        or request.url.path.endswith("/labels")
        or "/comments" in request.url.path
        for request in activity_boundary.requests
    )


@pytest.mark.asyncio
async def test_start_dependency_reopening_still_blocks_preimplementation(activity_boundary):
    candidate = issue(4024, body="Depends on #2615.")
    activity_boundary.pages[:] = [[candidate]]
    activity_boundary.detail.update(candidate)
    dependency_path = f"/repos/{REPOSITORY}/issues/2615"
    activity_boundary.dependency_details[dependency_path] = issue(2615, state="closed")
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False},
    )
    assert result.status == "COMPLETED"
    assert result.outputs["issue"]["number"] == 4024
    activity_boundary.dependency_details[dependency_path] = issue(2615, state="open")
    preflight = await activity_boundary.execute(
        "github.check_issue_blockers",
        {"repository": REPOSITORY, "issueNumber": 4024},
    )
    assert preflight.outputs["decision"] == "blocked"
    assert preflight.outputs["blockingIssues"][0]["number"] == 2615
    assert preflight.outputs["blockingIssues"][0]["scope"] == PREREQUISITE_SCOPE_START


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["unknown", "", "archived"])
async def test_unverifiable_dependency_state_cannot_admit_an_issue(
    activity_boundary, state
):
    activity_boundary.pages[:] = [[issue(body="Depends on #2615.")]]
    activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/2615"] = issue(
        2615, state=state
    )
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False},
    )
    assert result.status == "FAILED"
    assert "prerequisite identity or state is invalid" in result.outputs["error"]
    assert all(request.method == "GET" for request in activity_boundary.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inputs", [{}, {"repository": "", "issue_search": ""}, {"repository": REPOSITORY}]
)
async def test_default_preset_resolves_and_preserves_issue_across_agent_steps(
    tmp_path, activity_boundary, inputs
):
    seeds = tmp_path / "seeds"
    seeds.mkdir()
    preset_dir = Path(__file__).resolve().parents[3] / "api_service/data/presets"
    for filename in (
        f"{PRESET}.yaml",
        "issue-implement-assessment.yaml",
        "issue-implement-work-pr.yaml",
    ):
        shutil.copy(preset_dir / filename, seeds / filename)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/catalog.db")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessionmaker(engine, class_=AsyncSession)() as session:
            catalog = PresetCatalogService(session)
            await catalog.sync_seed_templates(seed_dir=seeds)
            expanded = await catalog.expand_template(
                slug=PRESET,
                inputs=inputs,
                context={"repository": REPOSITORY},
            )
    finally:
        await engine.dispose()
    steps = expanded["steps"]
    assert "docker" in expanded["capabilities"]
    assert steps[0]["type"] == "tool"
    tool = steps[0]["tool"]
    result = await activity_boundary.execute(tool["id"], tool["inputs"])
    assert result.status == "COMPLETED"
    assert result.outputs["issue"]["number"] == 4025
    assert result.outputs["searchEvidence"]["fallbackScanning"] is True
    assert result.outputs["searchEvidence"]["pagesExamined"] == 1
    assert result.outputs["searchEvidence"]["candidatesExamined"] == 1
    assert result.outputs["searchEvidence"]["authorScope"] == "authenticated_user"
    assert result.outputs["searchEvidence"]["authenticatedUser"] == {
        "id": 111,
        "login": "search-user",
    }
    assert result.outputs["searchEvidence"]["selectedIssueAuthor"] == {
        "id": 111,
        "login": "search-user",
    }
    assert result.outputs["searchEvidence"]["authorMismatchesSkipped"] == 0
    workflow = MoonMindRunWorkflow()
    workflow._record_trusted_issue_context(result.outputs)
    previous = workflow._merge_trusted_issue_context(
        {
            "summary": "Omnigent session completed",
            "assessmentArtifactRef": "art_assessment",
        }
    )
    assert previous["searchEvidence"] == result.outputs["searchEvidence"]
    # Keep the loader's real claim across the assessment/blocker handoffs.
    # Clearing the label here masked incident mm:7adff7fd's self-claim failure.
    # No local workspace, issue-number injection, or assistant-text parsing.
    for step in steps[2:4]:
        tool = step["tool"]
        result = await activity_boundary.execute(
            tool["id"], {**tool["inputs"], "previousOutputs": previous}
        )
        assert result.status == "COMPLETED", result.outputs
        assert (
            result.outputs.get("issueRef") == f"{REPOSITORY}#4025"
            or result.outputs.get("issueUrl") == issue()["html_url"]
        )
        workflow._record_assessment_context(result.outputs)
        previous = workflow._merge_trusted_issue_context(result.outputs)
        assert previous["searchEvidence"]["candidatesExamined"] == 1
        assert previous["searchEvidence"]["pagesExamined"] == 1
    mutations = [
        request for request in activity_boundary.requests if request.method != "GET"
    ]
    # Only the initial announcement and label mutate GitHub. The redundant
    # start must recognize the persisted, verified owner without another write.
    assert [(request.method, request.url.path) for request in mutations] == [
        ("POST", f"/repos/{REPOSITORY}/issues/4025/comments"),
        ("POST", f"/repos/{REPOSITORY}/issues/4025/labels"),
    ]
    assert json.loads(mutations[1].content) == {"labels": ["status: in-progress"]}
    assert result.outputs["decision"] == "already_applied"
    assert result.outputs["mutationOutcome"] == "already_applied"
    assert {label["name"] for label in activity_boundary.detail["labels"]} == {"bug", "status: in-progress"}
    # Finalization still requires its verification / PR evidence before mutation.
    final_tool = steps[-1]["tool"]
    final = await activity_boundary.execute(
        final_tool["id"], {**final_tool["inputs"], "previousOutputs": previous}
    )
    assert final.status == "FAILED"
    assert [
        request for request in activity_boundary.requests if request.method != "GET"
    ] == mutations


@pytest.mark.asyncio
async def test_blocked_assessment_stops_preset_before_start_with_original_diagnostic(
    tmp_path, activity_boundary, monkeypatch
):
    """Durable assessment evidence survives the real preset/tool failure boundary."""
    from datetime import datetime, timezone

    from moonmind.workflows.temporal.artifacts import (
        ExecutionRef,
        LocalTemporalArtifactStore,
        TemporalArtifactActivities,
        TemporalArtifactRepository,
        TemporalArtifactService,
    )
    from moonmind.workflows.temporal.workflows import run as run_module
    from tests.unit.workflows.temporal.test_activity_runtime import temporal_db
    from tests.unit.workflows.temporal.workflows.test_run_deterministic_tool_refs_973 import (
        _immediate_wait_condition,
        _mock_plan_payload,
        _normalize_payload,
    )

    engine, session, catalog = await _synced_catalog_session(tmp_path)
    try:
        expanded = await catalog.expand_template(
            slug=PRESET,
            inputs={},
            context={"repository": REPOSITORY},
        )
    finally:
        await session.close()
        await engine.dispose()

    enabled = {
        run_module.RUN_DETERMINISTIC_TOOL_REF_RESOLUTION_PATCH,
        run_module.RUN_FAILED_RESULT_BLOCKER_PATCH,
        run_module.RUN_FAIL_FAST_STEP_FAILURE_SUMMARY_PATCH,
        run_module.RUN_AGENT_RUNTIME_RETRY_CLASSIFICATION_PATCH,
        run_module.RUN_JSON_ARTIFACT_WRITE_COMPLETE_PATCH,
    }
    monkeypatch.setattr(run_module.workflow, "patched", lambda patch: patch in enabled)
    monkeypatch.setattr(run_module.workflow, "upsert_memo", lambda _memo: None)
    monkeypatch.setattr(run_module.workflow, "upsert_search_attributes", lambda _attrs: None)
    monkeypatch.setattr(run_module.workflow, "wait_condition", _immediate_wait_condition)
    monkeypatch.setattr(run_module.workflow, "now", lambda: datetime.now(timezone.utc))
    info = SimpleNamespace(
        task_queue="mm.workflow.user.v2",
        namespace="default",
        workflow_id="mm:66e24e5f",
        workflow_run_id="run",
        run_id="run",
        search_attributes={},
    )
    monkeypatch.setattr(run_module.workflow, "info", lambda: info)
    monkeypatch.setattr("temporalio.activity.info", lambda: info)
    monkeypatch.setattr(
        run_module.workflow,
        "logger",
        SimpleNamespace(info=lambda *_args: None, warning=lambda *_args: None),
    )

    async def no_implementation(*_args, **_kwargs):
        raise AssertionError("A blocked assessment must not start implementation")

    monkeypatch.setattr(run_module.workflow, "execute_child_workflow", no_implementation)
    reason = "Mandatory acceptance source is unavailable; restore the missing requirements attachment."
    dispatched = []
    results = {}
    async with temporal_db(tmp_path) as sessions, sessions() as artifact_session:
        service = TemporalArtifactService(
            TemporalArtifactRepository(artifact_session),
            store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
        )
        activity_boundary.activities._artifact_service = service
        assessment, _upload = await service.create(
            principal="test:issue-search",
            content_type="application/json",
            # Match the assessment publisher's parent-owned evidence handoff.
            link=ExecutionRef(
                namespace="default",
                workflow_id=info.workflow_id,
                run_id=info.run_id,
                link_type="input.assessment_handoff",
            ),
        )
        await service.write_complete(
            artifact_id=assessment.artifact_id,
            principal="test:issue-search",
            payload=json.dumps({"verdict": "BLOCKED", "summary": reason}).encode(),
            content_type="application/json",
        )
        steps = expanded["steps"]
        load = steps[0]["tool"]
        claimed = await activity_boundary.execute(load["id"], load["inputs"])
        assert claimed.status == "COMPLETED", claimed.outputs
        initial_writes = [
            request for request in activity_boundary.requests if request.method != "GET"
        ]
        assert [(request.method, request.url.path) for request in initial_writes] == [
            ("POST", f"/repos/{REPOSITORY}/issues/4025/comments"),
            ("POST", f"/repos/{REPOSITORY}/issues/4025/labels"),
        ]
        workflow = MoonMindRunWorkflow()
        workflow._owner_id = "test:issue-search"
        workflow._repo = REPOSITORY
        workflow._record_trusted_issue_context(claimed.outputs)
        # The assessment ran elsewhere: only its durable ref crosses the
        # boundary. No copied verdict, local assessment file, or prose.
        workflow._record_assessment_context(
            {"assessmentArtifactRef": assessment.artifact_id}
        )
        nodes = [
            {
                "id": name,
                "tool": {"type": "skill", "name": step["tool"]["id"]},
                "inputs": step["tool"]["inputs"],
            }
            for name, step in zip(("blockers", "start"), steps[2:4], strict=True)
        ]
        nodes.append(
            {
                "id": "implement",
                "tool": {"type": "agent_runtime", "name": "omnigent"},
                "inputs": {"instructions": "Implement the selected issue."},
            }
        )

        async def execute_activity(activity_type, payload, **_kwargs):
            normalized = _normalize_payload(payload)
            if activity_type == "artifact.read":
                if normalized["artifact_ref"] == "art:sha256:456":
                    return json.dumps(activity_boundary.snapshot.to_payload()).encode()
                return _mock_plan_payload(
                    nodes,
                    edges=[
                        {"from": "blockers", "to": "start"},
                        {"from": "start", "to": "implement"},
                    ],
                )
            if activity_type == "artifact.create":
                return await TemporalArtifactActivities(service).artifact_create(**normalized)
            if activity_type == "artifact.write_complete":
                return await TemporalArtifactActivities(service).artifact_write_complete(payload)
            assert activity_type == "mm.tool.execute"
            invocation = normalized["invocation_payload"]
            dispatched.append(invocation["id"])
            result = await activity_boundary.execute(
                invocation["tool"]["name"], invocation["inputs"]
            )
            results[invocation["id"]] = result
            return result.to_payload()

        monkeypatch.setattr(run_module.workflow, "execute_activity", execute_activity)
        with pytest.raises(ValueError) as failed:
            await workflow._run_execution_stage(parameters={}, plan_ref="art:sha256:plan")

        assert reason in str(failed.value)
        assert assessment.artifact_id in str(failed.value)
        assert dispatched == ["blockers"]
        result = results["blockers"]
        assert result.status == "FAILED"
        assert result.outputs["decision"] == "blocked"
        assert result.outputs["assessmentVerdict"] == "BLOCKED"
        assert result.outputs["assessmentArtifactRef"] == assessment.artifact_id
        failed_step = workflow._step_ledger_row_for("blockers")
        assert failed_step["status"] == "failed"
        assert reason in failed_step["summary"]
        assert assessment.artifact_id in failed_step["summary"]
        assert all(
            workflow._step_ledger_row_for(name)["status"] not in {"running", "completed"}
            for name in ("start", "implement")
        )
        assert [
            request for request in activity_boundary.requests if request.method != "GET"
        ] == initial_writes
        # Terminal reconciliation owns release, after writer/cleanup proof;
        # the blocker must neither release the claim nor mark it successful.
        assert {label["name"] for label in activity_boundary.detail["labels"]} == {
            "bug", "status: in-progress"
        }
        assert workflow._publish_context.get("objectiveOutcome") != "idle"


@pytest.mark.asyncio
async def test_search_pagination_skips_blocked_issues_and_pull_requests(
    activity_boundary,
):
    activity_boundary.pages[:] = [
        [issue(n, labels=[{"name": "blocked"}]) for n in range(100, 200)],
        [issue(200, pull_request={}), issue()],
    ]
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief", {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False}
    )
    assert result.status == "COMPLETED"
    assert result.outputs["issue"]["number"] == 4025
    assert result.outputs["searchEvidence"]["pagesExamined"] == 2
    assert result.outputs["searchEvidence"]["candidatesExamined"] == 102


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pages, query, expected",
    [
        ([[]], "", "exhausted"),
        ([[issue(labels=[{"name": "blocked"}])] * 100] * 5, "", "500-candidate"),
        ([{"items": [issue()], "incomplete_results": True}], "dashboard", "incomplete"),
        ([[issue(state="unknown")]], "", "invalid"),
        (
            [[issue(html_url="https://github.com/other/repo/issues/4025")]],
            "dashboard",
            "invalid",
        ),
        ([[issue(labels=None)]], "", "invalid"),
    ],
)
async def test_search_stops_on_empty_bounded_or_degraded_evidence(
    activity_boundary, pages, query, expected
):
    activity_boundary.pages[:] = pages
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueSearch": query, "includeAllAuthors": False},
    )
    if pages == [[]]:
        assert result.status == "COMPLETED"
        assert result.completion_disposition == "idle"
    else:
        assert result.status == "FAILED"
        assert expected in result.outputs["error"]
    assert not any(request.method != "GET" for request in activity_boundary.requests)


@pytest.mark.asyncio
async def test_repository_scope_is_case_insensitive(activity_boundary):
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY.lower(), "issueSearch": "", "includeAllAuthors": False},
    )
    assert result.status == "COMPLETED"
    assert result.outputs["issue"]["number"] == 4025


@pytest.mark.asyncio
async def test_query_search_and_previous_explicit_issue_payload(activity_boundary):
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueSearch": "dashboard", "includeAllAuthors": False},
    )
    assert result.status == "COMPLETED"
    search_requests = [
        request
        for request in activity_boundary.requests
        if request.url.path == "/search/issues"
    ]
    assert (
        search_requests[0].url.params["q"]
        == f"(dashboard) author:search-user repo:{REPOSITORY} is:issue is:open"
    )
    activity_boundary.requests.clear()
    # Existing persisted explicit issue inputs keep their original direct lookup.
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueNumber": 4025},
    )
    assert result.status == "COMPLETED", result.outputs
    assert all(request.method == "GET" for request in activity_boundary.requests)
    assert "searchEvidence" not in result.outputs
    workflow = MoonMindRunWorkflow()
    workflow._record_trusted_issue_context(result.outputs)
    previous = workflow._merge_trusted_issue_context({"summary": "Legacy agent result"})
    assert "searchEvidence" not in previous
    assert previous["issue"]["number"] == 4025


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed", [{"state": "closed"}, {"number": 99}, {"labels": [{"name": "blocked"}]}]
)
async def test_selected_issue_is_revalidated_before_loading_brief(
    activity_boundary, changed
):
    activity_boundary.detail.update(changed)
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief", {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False}
    )
    if "number" in changed:
        assert result.status == "FAILED"
        assert "different or malformed" in result.outputs["error"]
    else:
        assert result.status == "COMPLETED"
        assert result.completion_disposition == "idle"
    assert "trustedSource" not in result.outputs


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["title", "body", "labels"])
@pytest.mark.parametrize("mode", ["missing", "malformed"])
async def test_incomplete_selected_details_cannot_produce_a_trusted_brief(
    activity_boundary, field, mode
):
    if mode == "missing":
        del activity_boundary.detail[field]
    else:
        activity_boundary.detail[field] = {"unexpected": "shape"}
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief", {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False}
    )
    assert result.status == "FAILED"
    assert "trustedSource" not in result.outputs
    assert "presetBrief" not in result.outputs
    assert not any(request.method != "GET" for request in activity_boundary.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "dashboard"])
async def test_search_skips_in_progress_issues_and_revalidates_fresh_detail(
    activity_boundary, query
):
    activity_boundary.pages[:] = [
        [issue(4026, labels=[{"name": "status: in-progress"}]), issue()]
    ]
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueSearch": query, "includeAllAuthors": False},
    )
    assert result.status == "COMPLETED"
    assert result.outputs["issue"]["number"] == 4025
    assert result.outputs["searchEvidence"]["candidatesExamined"] == 2
    # This is the same durable owner re-reading its own label, not a competitor.
    activity_boundary.detail.update({"labels": [{"name": "status: in-progress"}]})
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueSearch": query, "includeAllAuthors": False},
    )
    assert result.status == "COMPLETED", result.outputs
    assert result.outputs["issue"]["number"] == 4025


def test_compact_issue_context_preserves_search_evidence():
    evidence = {"fallbackScanning": True, "pagesExamined": 5, "candidatesExamined": 499}
    context = {
        "trustedSource": "moonmind.github.get_issue",
        "searchEvidence": evidence,
        "issue": {"repository": REPOSITORY, **issue()},
        **{key: "x" * 30000 for key in ("title", "body", "summary", "presetBrief")},
    }
    payload, truncated = MoonMindRunWorkflow._trusted_context_payload(context)
    assert truncated
    assert json.loads(payload)["searchEvidence"] == evidence


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "previous, repository",
    [
        ({"issue": issue()}, REPOSITORY),
        (
            {
                "trustedSource": "moonmind.github.get_issue",
                "issue": {**issue(), "repository": REPOSITORY},
            },
            "other/repo",
        ),
    ],
)
async def test_identity_handoff_rejects_untrusted_or_conflicting_issue(
    activity_boundary, previous, repository
):
    result = await activity_boundary.execute(
        "github.update_issue_status",
        {"repository": repository, "previousOutputs": previous, "mode": "start"},
    )
    assert result.status == "FAILED"
    assert activity_boundary.requests == []


@pytest.mark.asyncio
async def test_finalize_with_mixed_labels_and_published_pr_ends_degraded_completed(
    activity_boundary, tmp_path
):
    """MoonLadderStudios/MoonMind#4225: step-09 label conflict steers to needs-attention.

    Preset journey: the search preset selected the issue, step 08 published PR
    4210, and step 09 (``github.update_issue_status`` mode
    ``finalize_after_pr_or_done``) observes the 2026-09-10 conflict
    (``status: in-progress`` + ``status: code-review``). The run must end
    COMPLETED with a degraded attention outcome, not FAILED.
    """
    pr_url = "https://github.com/MoonLadderStudios/MoonMind/pull/4210"
    pr_artifact = tmp_path / "pr-4210.json"
    pr_artifact.write_text(json.dumps({"pullRequestUrl": pr_url}), encoding="utf-8")
    verify_artifact = tmp_path / "verify.json"
    verify_artifact.write_text(json.dumps({"verdict": "FULLY_IMPLEMENTED"}), encoding="utf-8")
    activity_boundary.detail.update(
        {
            "number": 4177,
            "state": "open",
            "labels": [{"name": "status: in-progress"}, {"name": "status: code-review"}],
        }
    )
    result = await activity_boundary.execute(
        "github.update_issue_status",
        {
            "repository": REPOSITORY,
            "issueNumber": 4177,
            "mode": "finalize_after_pr_or_done",
            "pullRequestArtifactPath": str(pr_artifact),
            "verificationArtifactPath": str(verify_artifact),
        },
    )
    assert result.status == "COMPLETED", result.outputs
    assert result.outputs["decision"] == "attention"
    assert result.outputs["degraded"] is True
    assert result.outputs["pullRequestUrl"] == pr_url
    assert result.outputs["previousLifecycleSettled"] == "blocked_mixed"
    assert result.outputs["transition"]["toTarget"] == "to_needs_attention"
    confirmed = [str(label["name"]).lower() for label in activity_boundary.detail["labels"]]
    assert "status: needs-attention" in confirmed
    assert "status: in-progress" in confirmed
    assert "status: code-review" in confirmed
    assert "degraded" in result.outputs["summary"].lower()
    comment_posts = [
        request
        for request in activity_boundary.requests
        if request.method == "POST" and request.url.path.endswith("/comments")
    ]
    assert comment_posts, "expected the PR handoff comment to be posted"
    assert any(pr_url in request.content.decode() for request in comment_posts)


# ---------------------------------------------------------------------------
# Author-scope catalog contract (MoonLadderStudios/MoonMind#4257, AC1/AC2/R7)
# ---------------------------------------------------------------------------


async def _synced_catalog_session(tmp_path, session_factory_holder=None):
    seeds = tmp_path / "seeds"
    seeds.mkdir(exist_ok=True)
    preset_dir = Path(__file__).resolve().parents[3] / "api_service/data/presets"
    for filename in (
        f"{PRESET}.yaml",
        "issue-implement-assessment.yaml",
        "issue-implement-work-pr.yaml",
    ):
        shutil.copy(preset_dir / filename, seeds / filename)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/catalog.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    session = sessionmaker(engine, class_=AsyncSession)()
    catalog = PresetCatalogService(session)
    await catalog.sync_seed_templates(seed_dir=seeds)
    return engine, session, catalog


@pytest.mark.asyncio
async def test_catalog_definition_exposes_all_authors_checkbox_below_search(tmp_path):
    """The normalized generated-UI contract: order, widget, help, default."""
    engine, session, catalog = await _synced_catalog_session(tmp_path)
    try:
        current = await catalog.get_template(
            slug=PRESET,
        )
    finally:
        await session.close()
        await engine.dispose()
    properties = current["inputSchema"]["properties"]
    names = list(properties)
    assert names.index("include_all_authors") == names.index("issue_search") + 1
    prop = properties["include_all_authors"]
    assert prop["type"] == "boolean"
    assert prop["title"] == "Include issues created by other users"
    assert (
        prop["description"]
        == "Otherwise, search only issues created by your GitHub account."
    )
    assert prop["default"] is False
    assert current["uiSchema"]["include_all_authors"] == {
        "widget": "checkbox",
        "order": 20,
        "helpDisplay": "tooltip",
    }
    ui = current["uiSchema"]
    assert (
        ui["issue_search"]["order"]
        < ui["include_all_authors"]["order"]
        < ui["run_verify"]["order"]
    )
    assert ui["issue_search"]["fullWidth"] is True
    assert ui["run_verify"]["helpDisplay"] == "tooltip"
    assert ui["constraints"]["advanced"] is True
    assert ui["constraints"]["widget"] == "textarea"
    assert ui["constraints"]["fullWidth"] is True
    assert current["defaults"]["include_all_authors"] is False
    assert current["presetDigest"]
    schema_inputs = {item["name"]: item for item in current["inputs"]}
    assert schema_inputs["include_all_authors"]["type"] == "boolean"
    assert schema_inputs["include_all_authors"]["default"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "submitted, expected",
    [({}, False), ({"include_all_authors": False}, False), ({"include_all_authors": True}, True)],
)
async def test_catalog_expansion_carries_scope_choice_to_tool_binding(
    tmp_path, submitted, expected
):
    """Omitted input materializes false; authored true/false survive expansion."""
    engine, session, catalog = await _synced_catalog_session(tmp_path)
    try:
        expanded = await catalog.expand_template(
            slug=PRESET,
            inputs=submitted,
            context={"repository": REPOSITORY},
        )
    finally:
        await session.close()
        await engine.dispose()
    tool_inputs = expanded["steps"][0]["tool"]["inputs"]
    assert tool_inputs["includeAllAuthors"] is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed", ["false", "true", 1, 0, [], {}])
async def test_catalog_expansion_rejects_malformed_scope_values(tmp_path, malformed):
    # Explicit null/"" follow the shared catalog omitted convention for every
    # input type; the strict typed tool boundary still rejects them
    # (invalid_author_scope_input) instead of coercing with truthiness.
    from api_service.services.presets.catalog import PresetValidationError

    engine, session, catalog = await _synced_catalog_session(tmp_path)
    try:
        with pytest.raises(PresetValidationError):
            await catalog.expand_template(
                slug=PRESET,
                inputs={"include_all_authors": malformed},
                context={"repository": REPOSITORY},
            )
    finally:
        await session.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_seed_sync_refreshes_builtin_without_touching_custom_presets(tmp_path):
    """Persisted deployments receive the updated built-in definition in place."""
    from sqlalchemy import select

    from api_service.db.models import Preset

    engine, session, catalog = await _synced_catalog_session(tmp_path)
    try:
        stale_inputs = [
            {"name": "issue_search", "label": "GitHub Issue Search", "type": "text"},
            {"name": "repository", "label": "Repository", "type": "text"},
        ]
        template = (
            await session.execute(
                select(Preset).where(
                    Preset.slug == PRESET,
                    Preset.scope_type.is_(None),
                )
            )
        ).scalar_one()
        template.inputs_schema = stale_inputs
        template.steps = []
        custom = Preset(
            slug="team-triage",
            scope_type=None,
            scope_ref=None,
            title="Team triage",
            description="Custom preset",
            required_capabilities=[],
            inputs_schema=[{"name": "note", "type": "text"}],
            steps=[],
            annotations={},
        )
        session.add(custom)
        await session.commit()
        result = await catalog.sync_seed_templates(
            seed_dir=tmp_path / "seeds",
        )
        assert result.updated >= 1
        refreshed = (
            await session.execute(
                select(Preset).where(
                    Preset.slug == PRESET,
                    Preset.scope_type.is_(None),
                )
            )
        ).scalar_one()
        names = [item["name"] for item in refreshed.inputs_schema]
        assert "include_all_authors" in names
        assert "includeAllAuthors" in json.dumps(refreshed.steps)
        untouched = (
            await session.execute(
                select(Preset).where(
                    Preset.slug == "team-triage",
                )
            )
        ).scalar_one()
        assert untouched.inputs_schema == [{"name": "note", "type": "text"}]
        assert untouched.title == "Team triage"
    finally:
        await session.close()
        await engine.dispose()


def test_checkbox_issue_references_declare_children_under_any_heading():
    """A GitHub tracking list declares children wherever it appears.

    Reproduces MoonLadderStudios/MoonMind#4364, whose children live under
    ``## Required implementation issues`` rather than a ``Child issues``
    heading. GitHub renders ``- [ ] #123`` as a tracked task list regardless of
    the heading above it, so the list itself is the declaration.
    """
    body = (
        "## Goal\n\nThis is a tracking issue. The implementation children own "
        "the changes and their tests.\n\n"
        "## Required implementation issues\n\n"
        "### First increment\n\n"
        "- [ ] #4366 Split reliability tests into four isolated shards.\n"
        "- [ ] #4368 Enforce per-test and hard execution deadlines.\n"
        "### Second increment\n\n"
        "- [ ] #4373 Remove redundant routing-aging waits.\n"
        "### Conditional follow-up, not an epic blocker\n\n"
        "#4377 Cancel sibling backend suites through native matrix fail-fast.\n"
        "## Ordering and ownership\n\n"
        "#4373 and #4375 can be developed independently.\n"
        "## Completion criteria\n\n"
        "- [ ] The five required children have verified dispositions.\n"
        "- [ ] Any no-additional-benefit disposition for #4375 includes evidence.\n"
    )
    assert declared_prerequisites(body, REPOSITORY) == [
        (REPOSITORY, 4366),
        (REPOSITORY, 4368),
        (REPOSITORY, 4373),
    ]


@pytest.mark.parametrize(
    "heading",
    [
        "## Related work",
        "## Related existing work",
        "## Superseded issues",
        "## See also",
        "## Non-goals",
        "## Out of scope",
    ],
)
def test_context_sections_keep_tracking_lists_contextual(heading):
    """A section named as context declares nothing, even as a checkbox list."""
    body = f"## Work breakdown\n- [ ] #10 Implement.\n{heading}\n- [ ] #90 Background.\n"
    assert declared_prerequisites(body, REPOSITORY) == [(REPOSITORY, 10)]


# Minimized from epic #4103 (workflow mm:38fb4c1a-…-2026-09-30T06:58:48Z): its
# child owners are paragraphs that lead with issue references, so search
# selected the parent while #4114 still owned open work and the assessment
# could only report BLOCKED.
_PARAGRAPH_CHILD_EPIC_BODY = (
    "## Target and scope\n\nFinish the removal using current code.\n\n"
    "## Remaining responsibility owners\n\n"
    "#4105–#4107 retain any real admission gaps. Do not reopen completed "
    "work. #4111 owns only remaining image evidence. #4112/#4113 own leftover "
    "consumers. #4114 adds missing real startup checks through existing CI.\n\n"
    "#4187 owns Manifest retirement. Its #4188–#4193 children provide tests.\n\n"
    "## Related work\n\n#4200 is background only.\n\n"
    "## Repository completion\n\n"
    "- [ ] Remaining children have evidence-backed dispositions.\n\n"
    "#4115 retains live retirement; #4189 retains separate rollout obligations. "
    "The epic mentions #4300 mid-sentence without owning it.\n"
)


def test_epic_paragraphs_led_by_issue_references_declare_children():
    assert declared_prerequisites(
        _PARAGRAPH_CHILD_EPIC_BODY, REPOSITORY, parent_epic=True
    ) == [
        (REPOSITORY, 4105),
        (REPOSITORY, 4106),
        (REPOSITORY, 4107),
        (REPOSITORY, 4111),
        (REPOSITORY, 4112),
        (REPOSITORY, 4113),
        (REPOSITORY, 4114),
        (REPOSITORY, 4187),
        (REPOSITORY, 4115),
    ]


def test_non_epic_paragraphs_led_by_issue_references_stay_contextual():
    """Ordinary issues divide scope with siblings in prose; that is not a child."""
    assert declared_prerequisites(_PARAGRAPH_CHILD_EPIC_BODY, REPOSITORY) == []


@pytest.mark.asyncio
async def test_search_skips_epic_while_a_paragraph_child_is_open(activity_boundary):
    epic = issue(
        4103,
        title="[Epic] Finish native vector removal",
        body=_PARAGRAPH_CHILD_EPIC_BODY,
        labels=[{"name": "epic"}],
    )
    activity_boundary.pages[:] = [[epic]]
    activity_boundary.detail.update(epic)
    for number in (4105, 4106, 4107, 4111, 4112, 4113, 4115, 4187):
        activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/{number}"] = (
            issue(number, state="closed")
        )
    activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/4114"] = issue(
        4114
    )
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False},
    )
    assert result.status == "COMPLETED", result.outputs
    assert result.completion_disposition == "idle"
    activity_boundary.artifact_service.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_epic_prose_naming_a_peer_epic_does_not_block_selection_or_preflight(
    activity_boundary,
):
    """Open epics #3825 and #3925 name each other in prose; neither is a child.

    Reading those as children would make both parents permanently unselectable.
    A tracking list remains the way to declare an epic as a child.
    """
    epic = issue(
        3825,
        body="## Coordination\n\n#3925 coordinates actual removal.\n",
        labels=[{"name": "epic"}],
    )
    activity_boundary.pages[:] = [[epic]]
    activity_boundary.detail.update(epic)
    activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/3925"] = issue(
        3925, labels=[{"name": "epic"}]
    )
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False},
    )
    assert result.status == "COMPLETED", result.outputs
    assert result.completion_disposition != "idle"
    preflight = await activity_boundary.execute(
        "github.check_issue_blockers", {"repository": REPOSITORY, "issueNumber": 3825}
    )
    assert preflight.outputs["decision"] == "continue"


def test_prose_checkboxes_outside_child_sections_declare_nothing():
    """Acceptance checklists mentioning issues mid-sentence are not children."""
    body = (
        "## Completion gates\n"
        "- [ ] Every requirement in #4024 has linked evidence.\n"
        "- [ ] Representative CI runs complete within the new budgets.\n"
    )
    assert declared_prerequisites(body, REPOSITORY) == []


def _pull_request_reference(number, *, state="closed", **overrides):
    url = f"https://github.com/{REPOSITORY}/pull/{number}"
    return issue(
        number,
        state=state,
        html_url=url,
        pull_request={"html_url": url},
        **overrides,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("declaration", ["Depends on", "Completion depends on"])
async def test_merged_pr_dependency_is_not_a_child_issue(activity_boundary, declaration):
    candidate = issue(body=f"Parent epic: #20. {declaration} #10.")
    activity_boundary.pages[:] = [[candidate]]
    activity_boundary.detail.update(candidate)
    dependency = _pull_request_reference(10)
    dependency["pull_request"]["merged_at"] = "2026-10-01T12:00:00Z"
    activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/10"] = dependency
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False},
    )
    assert result.status == "COMPLETED", result.outputs
    assert result.outputs["issue"]["number"] == candidate["number"]
    preflight = await activity_boundary.execute(
        "github.check_issue_blockers",
        {"repository": REPOSITORY, "issueNumber": candidate["number"]},
    )
    assert preflight.outputs["decision"] == "continue"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["open", "closed"])
async def test_unmerged_pr_dependency_keeps_candidate_blocked(activity_boundary, state):
    blocked = issue(body="Depends on #10.")
    available = issue(4026)
    activity_boundary.pages[:] = [[blocked, available]]
    activity_boundary.detail.update(available)
    dependency = _pull_request_reference(10, state=state)
    dependency["pull_request"]["merged_at"] = None
    activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/10"] = dependency
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False},
    )
    assert result.status == "COMPLETED", result.outputs
    assert result.outputs["issue"]["number"] == available["number"]
    assert (
        result.outputs["searchEvidence"]["rejectionCounts"]["blocked_prerequisite"] == 1
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "merged_at", [None, "", True, "not-a-date", "2026-10-01T12:00:00"]
)
async def test_completion_pr_dependency_needs_authenticated_merge_evidence(
    activity_boundary, merged_at
):
    candidate = issue(body="Completion depends on #10.")
    dependency = _pull_request_reference(10)
    dependency["pull_request"]["merged_at"] = merged_at
    activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/10"] = dependency
    lookup = PrerequisiteLookup()
    assert (
        await check_prerequisites(
            issue=candidate,
            repository=REPOSITORY,
            github_service=GitHubService(),
            lookup=lookup,
            include_completion=True,
        )
        == []
    )
    assert lookup.completion_dependencies == [
        {
            "source": "prerequisite",
            "repository": REPOSITORY,
            "number": 10,
            "scope": "completion",
            "statusKnown": True,
            "done": False,
        }
    ]


@pytest.mark.asyncio
async def test_merged_pr_dependency_cannot_become_a_tracked_child(activity_boundary):
    dependency = _pull_request_reference(10)
    dependency["pull_request"]["merged_at"] = "2026-10-01T12:00:00Z"
    activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/10"] = dependency
    lookup = PrerequisiteLookup()
    assert (
        await check_prerequisites(
            issue=issue(body="Depends on #10."),
            repository=REPOSITORY,
            github_service=GitHubService(),
            lookup=lookup,
        )
        == []
    )
    with pytest.raises(ValueError, match="pull request, not a child issue"):
        await check_prerequisites(
            issue=issue(body="Depends on #10.\n## Child issues\n- [x] #10\n"),
            repository=REPOSITORY,
            github_service=GitHubService(),
            lookup=lookup,
        )
    assert lookup.requests == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["open", "closed"])
async def test_epic_baseline_pull_requests_are_contextual(activity_boundary, state):
    """Epic baseline prose must not turn landed PR evidence into child issues."""
    epic = issue(
        3925,
        body="## Current baseline\n\nThe old scaffold is gone. #4795/#4821 removed it.\n",
        labels=[{"name": "epic"}],
    )
    activity_boundary.pages[:] = [[epic]]
    activity_boundary.detail.update(epic)
    for number in (4795, 4821):
        activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/{number}"] = (
            _pull_request_reference(number, state=state)
        )
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False},
    )
    assert result.status == "COMPLETED", result.outputs
    assert result.outputs["issue"]["number"] == 3925
    preflight = await activity_boundary.execute(
        "github.check_issue_blockers", {"repository": REPOSITORY, "issueNumber": 3925}
    )
    assert preflight.outputs["decision"] == "continue"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["open", "closed"])
async def test_tracked_children_cannot_be_pull_requests(
    activity_boundary, state
):
    body = "## Child issues\n- [x] #4795\n"
    activity_boundary.pages[:] = [[issue(body=body, labels=[{"name": "epic"}])]]
    activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/4795"] = (
        _pull_request_reference(4795, state=state)
    )
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False},
    )
    assert result.status == "FAILED"
    assert "prerequisite identity or state is invalid" in result.outputs["error"]
    assert all(request.method == "GET" for request in activity_boundary.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"number": 4796},
        {"html_url": "https://github.com/other/repository/pull/4795"},
        {"pull_request": None},
        {"pull_request": {"html_url": f"https://github.com/{REPOSITORY}/pull/4796"}},
        {"state": "unknown"},
    ],
)
async def test_epic_prose_rejects_invalid_pull_request_evidence(
    activity_boundary, overrides
):
    activity_boundary.pages[:] = [
        [issue(body="#4795 removed the old scaffold.", labels=[{"name": "epic"}])]
    ]
    activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/4795"] = {
        **_pull_request_reference(4795),
        **overrides,
    }
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False},
    )
    assert result.status == "FAILED"
    assert "prerequisite identity or state is invalid" in result.outputs["error"]
    assert all(request.method == "GET" for request in activity_boundary.requests)


@pytest.mark.asyncio
async def test_cached_prose_pull_request_cannot_satisfy_explicit_child(
    activity_boundary,
):
    prose_epic = issue(
        body="#4795 removed the old scaffold.", labels=[{"name": "epic"}]
    )
    child_epic = issue(
        4026, body="## Child issues\n- [x] #4795\n", labels=[{"name": "epic"}]
    )
    activity_boundary.pages[:] = [[prose_epic, child_epic]]
    # First candidate closes at confirmation, so the same scan checks the next epic.
    activity_boundary.detail.update({**prose_epic, "state": "closed"})
    activity_boundary.dependency_details[f"/repos/{REPOSITORY}/issues/4795"] = (
        _pull_request_reference(4795)
    )
    result = await activity_boundary.execute(
        "github.load_issue_preset_brief",
        {"repository": REPOSITORY, "issueSearch": "", "includeAllAuthors": False},
    )
    assert result.status == "FAILED"
    assert "prerequisite identity or state is invalid" in result.outputs["error"]
    assert all(request.method == "GET" for request in activity_boundary.requests)
    assert (
        sum(
            request.url.path == f"/repos/{REPOSITORY}/issues/4795"
            for request in activity_boundary.requests
        )
        == 1
    )
    assert any(
        request.url.path == f"/repos/{REPOSITORY}/issues/{prose_epic['number']}"
        for request in activity_boundary.requests
    )
