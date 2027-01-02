"""First-party story output tools for workflow plans."""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
import re
import time as _time
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any, Awaitable, Callable, Mapping, Sequence
from urllib.parse import urlparse

import httpx
from temporalio import activity as temporal_activity

from moonmind.config.settings import settings
from moonmind.integrations.jira.models import (
    CreateIssueLinkRequest,
    CreateIssueRequest,
    CreateSubtaskRequest,
    GetIssueRequest,
    GetTransitionsRequest,
    ListCreateIssueTypesRequest,
    SearchIssuesRequest,
    TransitionIssueRequest,
)
from moonmind.integrations.jira.tool import JiraToolService
from moonmind.workflows.adapters.github_service import ISSUE_OPERATIONS, GitHubService
from moonmind.workflows.skills.acceptance_contract import (
    acceptance_evidence,
    validate_completion_target,
    validate_retained_verification,
    retained_verification_bindings,
)
from moonmind.workflows.skills.plan_validation import validate_json_value
from moonmind.workflows.skills.tool_definitions import (
    DOCUMENT_UPDATE_TASKS_TOOL_NAME,
    GITHUB_CHECK_ISSUE_BLOCKERS_TOOL_NAME,
    GITHUB_CREATE_ISSUES_TOOL_NAME,
    GITHUB_FINALIZE_FAILED_ATTEMPT_TOOL_NAME,
    GITHUB_IMPLEMENT_WORKFLOWS_TOOL_NAME,
    GITHUB_LOAD_ISSUE_PRESET_BRIEF_TOOL_NAME,
    GITHUB_STORY_TOOL_NAMES,
    GITHUB_UPDATE_ISSUE_STATUS_TOOL_NAME,
    JIRA_CHECK_BLOCKERS_TOOL_NAME,
    JIRA_CREATE_ISSUES_TOOL_NAME,
    JIRA_IMPLEMENT_TASKS_TOOL_NAME,
    JIRA_LOAD_PRESET_BRIEF_TOOL_NAME,
    JIRA_STORY_TOOL_NAMES,
    JIRA_UPDATE_ISSUE_STATUS_TOOL_NAME,
    RETIRED_GITHUB_ORCHESTRATE_WORKFLOWS_TOOL_NAME,
    RETIRED_JIRA_ORCHESTRATE_TASKS_TOOL_NAME,
    default_registry_tool_payload,
)
from moonmind.workflows.skills.tool_plan_contracts import ToolResult
from moonmind.workflows.temporal.agent_result_payloads import (
    hydrate_acceptance_projection,
)
from moonmind.workflows.temporal.artifacts import ArtifactAccessContext
from moonmind.workflows.temporal.github_issue_admission import (
    ENTRYPOINT_CONTINUATION,
    ENTRYPOINT_EXPLICIT,
    ENTRYPOINT_ORCHESTRATION,
    ENTRYPOINT_RETRY,
    ENTRYPOINT_SEARCH,
    ENTRYPOINTS,
    admit_for_entrypoint,
    announce_before_assessment,
    check_delayed_mutation_fenced,
    child_attempt_context,
    contender_quiesce_decision,
    persist_admission_identity,
    revalidate_for_mutation,
    should_stop_on_resume,
)
from moonmind.workflows.temporal.github_issue_attempts import (
    ATTEMPT_ACTIVITY_AWAITING_REVIEW,
    activity_for_lifecycle_mode,
    build_attempt_handoff,
    get_or_create_installation_id,
    new_attempt_id,
    parse_attempt_comment,
    reconcile_uncertain_creation,
    redact_comment_body,
    render_attempt_comment,
    resolve_installation_id,
)
from moonmind.workflows.temporal.github_issue_lifecycle import (
    attempt_evidence_blocks_admission,
    classify_mutation_outcome,
    interpret_issue,
    plan_label_mutation,
    plan_transition,
    should_abandon_retry,
)
from moonmind.workflows.temporal.github_issue_search import (
    GITHUB_MANUAL_ONLY_LABEL,
    PrerequisiteLookup,
    check_prerequisites,
    has_in_progress_status,
    is_complete_open_issue,
    is_lifecycle_selectable_candidate,
    resolve_issue,
)
from moonmind.workflows.temporal.github_issue_search_explanation import explain_search
from moonmind.workflows.temporal.issue_claim_store import (
    ActiveIssueClaimConflict,
    ClaimReceipt,
    IssueClaimStore,
    claim_owner,
    inspect_claim_comments,
    publish_claim_comment,
    read_claim_comments,
    verify_claim,
)

ISSUE_BRIEF_LOADER_TOOL_NAMES = frozenset(
    {JIRA_LOAD_PRESET_BRIEF_TOOL_NAME, GITHUB_LOAD_ISSUE_PRESET_BRIEF_TOOL_NAME}
)
GITHUB_RESOLVE_PULL_REQUEST_TARGET_TOOL_NAME = "github.resolve_pull_request_target"
# The status tool runs inside a 60-second activity. One fetch plus the targeted
# label operations and optional comment must leave enough time for the activity
# to classify results.
_GITHUB_ISSUE_FETCH_TIMEOUT_SECONDS = 10.0
_GITHUB_ISSUE_MUTATION_TIMEOUT_SECONDS = 15.0
_SOURCE_DOCUMENT_PATH_RE = re.compile(
    r"(?P<path>(?:docs/(?:[A-Za-z0-9_.@+=-]+/)*[A-Za-z0-9_.@+=-]+|"
    r"(?<![A-Za-z0-9_])AGENTS)\.md)"
)
# Breakdown presets queue one child workflow per created issue.
_JIRA_DOWNSTREAM_PRESET: dict[str, str] = {
    "slug": "jira-implement",
    "label": "Jira Implement",
    "idempotencyPrefix": "jira-implement",
}
_GITHUB_DOWNSTREAM_PRESET: dict[str, str] = {
    "slug": "github-issue-implement",
    "label": "GitHub Issue Implement",
    "idempotencyPrefix": "github-issue-implement",
}
JIRA_DESCRIPTION_MAX_CHARS = 32767
JIRA_DESCRIPTION_TRUNCATION_SUFFIX = "\n\n[Truncated by MoonMind before Jira export]"
JIRA_DEPENDENCY_MODE_NONE = "none"
JIRA_DEPENDENCY_MODE_LINEAR_BLOCKER_CHAIN = "linear_blocker_chain"
JIRA_DEPENDENCY_MODES = frozenset(
    {JIRA_DEPENDENCY_MODE_NONE, JIRA_DEPENDENCY_MODE_LINEAR_BLOCKER_CHAIN}
)
STORY_IMPLEMENTATION_STATUS_FULLY_IMPLEMENTED = "fully_implemented"
STORY_IMPLEMENTATION_STATUS_PARTIALLY_IMPLEMENTED = "partially_implemented"
STORY_IMPLEMENTATION_STATUS_UNVERIFIABLE = "unverifiable"
STORY_JIRA_ACTION_CREATE_ISSUE = "create_issue"
STORY_JIRA_ACTION_CREATE_REMAINING_WORK_ISSUE = "create_remaining_work_issue"
STORY_JIRA_ACTION_SKIP = "skip"
STORY_JIRA_ACTION_MANUAL_REVIEW = "manual_review"
STORY_JIRA_SKIP_ACTIONS = frozenset(
    {
        STORY_JIRA_ACTION_SKIP,
        "skip_issue",
        "skip_jira",
        "no_issue",
        "none",
    }
)
STORY_JIRA_BLOCK_ACTIONS = frozenset(
    {
        STORY_JIRA_ACTION_MANUAL_REVIEW,
        "block",
        "blocked",
        "manual_review_required",
        "do_not_create",
    }
)
STORY_JIRA_CREATE_ACTIONS = frozenset(
    {
        STORY_JIRA_ACTION_CREATE_ISSUE,
        "create",
        "create_jira_issue",
    }
)
STORY_JIRA_REMAINING_WORK_ACTIONS = frozenset(
    {STORY_JIRA_ACTION_CREATE_REMAINING_WORK_ISSUE}
)
STORY_JIRA_KNOWN_ACTIONS = frozenset(
    STORY_JIRA_SKIP_ACTIONS
    | STORY_JIRA_BLOCK_ACTIONS
    | STORY_JIRA_CREATE_ACTIONS
    | STORY_JIRA_REMAINING_WORK_ACTIONS
)
STORY_IMPLEMENTATION_KNOWN_STATUSES = frozenset(
    {
        STORY_IMPLEMENTATION_STATUS_FULLY_IMPLEMENTED,
        STORY_IMPLEMENTATION_STATUS_PARTIALLY_IMPLEMENTED,
        STORY_IMPLEMENTATION_STATUS_UNVERIFIABLE,
        "not_implemented",
    }
)
_ACCEPTANCE_HEADING_RE = re.compile(
    r"(?im)^\s*(acceptance\s+criteria|acceptance|ac)\s*:?\s*$"
)

DOCUMENT_DISCOVER_TOOL_NAME = "document.discover"
_GITHUB_OWNER_REPO_PATTERN = re.compile(
    r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?$"
)

StoryFetcher = Callable[
    [str, str, str],
    str | Awaitable[str],
]
ArtifactReader = Callable[
    [str],
    str | bytes | Awaitable[str | bytes],
]
JiraServiceFactory = Callable[[], JiraToolService]
ExecutionCreator = Callable[..., Mapping[str, Any] | Awaitable[Mapping[str, Any]]]

def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}

def _string(value: Any) -> str:
    return str(value or "").strip()

def _list(value: Any) -> list[Any]:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return list(value)
    return []

def _collapse_jira_text(value: str) -> str:
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in value.splitlines()]
    collapsed: list[str] = []
    previous_blank = False
    for line in lines:
        if not line:
            if not previous_blank and collapsed:
                collapsed.append("")
            previous_blank = True
            continue
        collapsed.append(line)
        previous_blank = False
    return "\n".join(collapsed).strip()

def _collect_adf_text(node: Any) -> list[str]:
    if not isinstance(node, Mapping):
        return []
    node_type = node.get("type")
    if node_type == "text":
        return [str(node.get("text") or "")]
    if node_type == "hardBreak":
        return ["\n"]
    content = node.get("content")
    if not isinstance(content, list):
        return []
    parts: list[str] = []
    inline = node_type in {"paragraph", "heading", "listItem"}
    for child in content:
        child_parts = _collect_adf_text(child)
        if inline:
            parts.extend(child_parts)
        else:
            text = _collapse_jira_text("".join(child_parts))
            if text:
                parts.append(text)
    if inline:
        return [_collapse_jira_text("".join(parts))]
    return parts

def _normalize_jira_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return _collapse_jira_text(value)
    if isinstance(value, Mapping):
        return _collapse_jira_text("\n".join(_collect_adf_text(value)))
    if isinstance(value, list):
        parts = [_normalize_jira_text(item) for item in value]
        return _collapse_jira_text("\n".join(part for part in parts if part))
    return _collapse_jira_text(str(value))


def _source_text(value: Any) -> str:
    """Keep native text intact; render structured Jira descriptions as text."""
    return value if isinstance(value, str) else _normalize_jira_text(value)


def _extract_acceptance_criteria(
    fields: Mapping[str, Any],
    names: Mapping[str, Any],
) -> str:
    for field_key, field_name in names.items():
        normalized_name = str(field_name or "").lower()
        if "acceptance" not in normalized_name:
            continue
        text = _source_text(fields.get(field_key))
        if text:
            return text
    return ""

def _split_description_acceptance(description_text: str) -> tuple[str, str]:
    match = _ACCEPTANCE_HEADING_RE.search(description_text)
    if match is None:
        return description_text, ""
    before = description_text[: match.start()].strip()
    after = description_text[match.end() :].strip()
    return before, after

def _issue_url(payload: Mapping[str, Any]) -> str | None:
    browse = _string(payload.get("browseUrl") or payload.get("url"))
    if browse:
        return browse
    self_url = _string(payload.get("self"))
    marker = "/rest/api/"
    if marker in self_url:
        return f"{self_url.split(marker, 1)[0]}/browse/{payload.get('key')}"
    return None

def _first_string(*values: Any) -> str:
    for value in values:
        normalized = _string(value)
        if normalized:
            return normalized
    return ""


def _normalized_issue_brief(
    *,
    provider: str,
    issue_ref: str,
    issue_url: str | None,
    title: str,
    description: str,
    acceptance_criteria: str,
    labels: list[Any],
    preset_brief: str,
    constraints: str,
    unrecovered_fields: list[str],
) -> dict[str, Any]:
    """Produce the portable assessment source at the trusted loader boundary.

    Completeness describes the provider read, before workflow prompt compaction.
    Embedded acceptance criteria remain in the full description when the provider
    has no separate field. Document-path resolution is independent of this source.
    """
    trusted_source = f"moonmind.{provider}.get_issue"
    return {
        "issue_provider": provider,
        "issue_ref": issue_ref,
        "issue_url": issue_url,
        "title": title,
        "description": description,
        "acceptance_criteria": acceptance_criteria,
        "labels": labels,
        "preset_brief": preset_brief,
        "constraints": constraints,
        "source_resolution": {
            "status": "incomplete" if unrecovered_fields else "complete",
            "unrecovered_fields": unrecovered_fields,
        },
        "trusted_source": trusted_source,
        "truncated": False,
        "truncated_fields": [],
    }


def _normalize_document_directory(value: str) -> str:
    return value.replace("\\", "/") if "\\" in value else value

def _path_from_existing_dir(value: Any) -> Path | None:
    normalized = _string(value)
    if not normalized:
        return None
    path = Path(normalized).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    else:
        path = path.resolve()
    return path if path.exists() and path.is_dir() else None

def _github_repository_slug(value: Any) -> str:
    normalized = _string(value).removesuffix(".git")
    if not normalized:
        return ""
    if _GITHUB_OWNER_REPO_PATTERN.fullmatch(normalized):
        return normalized
    if normalized.startswith("git@github.com:"):
        candidate = normalized.removeprefix("git@github.com:").removesuffix(".git")
        return candidate if _GITHUB_OWNER_REPO_PATTERN.fullmatch(candidate) else ""
    parsed = urlparse(normalized)
    if parsed.hostname not in {"github.com", "www.github.com"}:
        return ""
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) < 2:
        return ""
    candidate = f"{parts[0]}/{parts[1].removesuffix('.git')}"
    return candidate if _GITHUB_OWNER_REPO_PATTERN.fullmatch(candidate) else ""

def _repository_from_inputs_or_context(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> str:
    context_mapping = _mapping(context)
    workspace_spec = _mapping(
        context_mapping.get("workspaceSpec") or context_mapping.get("workspace_spec")
    )
    return _first_string(
        inputs.get("repository"),
        inputs.get("repo"),
        inputs.get("githubRepository"),
        inputs.get("github_repository"),
        workspace_spec.get("repository"),
        workspace_spec.get("repo"),
        context_mapping.get("repository"),
        context_mapping.get("repo"),
        settings.workflow.github_repository,
    )

def _ref_from_inputs_or_context(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> str:
    context_mapping = _mapping(context)
    workspace_spec = _mapping(
        context_mapping.get("workspaceSpec") or context_mapping.get("workspace_spec")
    )
    return _first_string(
        inputs.get("ref"),
        inputs.get("branch"),
        inputs.get("startingBranch"),
        inputs.get("starting_branch"),
        workspace_spec.get("ref"),
        workspace_spec.get("branch"),
        workspace_spec.get("startingBranch"),
        workspace_spec.get("starting_branch"),
        context_mapping.get("ref"),
        context_mapping.get("branch"),
        context_mapping.get("startingBranch"),
        context_mapping.get("starting_branch"),
    )

def _repo_root_candidates(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> list[Path]:
    context_mapping = _mapping(context)
    workspace_spec = _mapping(
        context_mapping.get("workspaceSpec") or context_mapping.get("workspace_spec")
    )
    previous_outputs = _mapping(
        inputs.get("previousOutputs")
        or inputs.get("previous_outputs")
        or context_mapping.get("previousOutputs")
        or context_mapping.get("previous_outputs")
    )
    previous_workspace_spec = _mapping(
        previous_outputs.get("workspaceSpec")
        or previous_outputs.get("workspace_spec")
    )
    candidates: list[Path] = []
    for source in (
        inputs,
        context_mapping,
        workspace_spec,
        previous_outputs,
        previous_workspace_spec,
    ):
        for key in (
            "repoRoot",
            "repo_root",
            "repositoryRoot",
            "repository_root",
            "workspaceRoot",
            "workspace_root",
            "workspacePath",
            "workspace_path",
            "repoPath",
            "repo_path",
            "path",
        ):
            path = _path_from_existing_dir(source.get(key))
            if path is not None and path not in candidates:
                candidates.append(path)

    repository_path = _path_from_existing_dir(
        inputs.get("repository") or inputs.get("repo")
    )
    if repository_path is not None and repository_path not in candidates:
        candidates.append(repository_path)

    configured = _path_from_existing_dir(settings.workflow.repo_root)
    if configured is not None and configured not in candidates:
        candidates.append(configured)

    cwd = Path.cwd().resolve()
    if cwd not in candidates:
        candidates.append(cwd)
    return candidates

def _resolve_local_document_root(
    *,
    directory: str,
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> tuple[Path, Path] | None:
    candidate_path = Path(directory).expanduser()
    if candidate_path.is_absolute():
        root = candidate_path.resolve()
        if root.exists() and root.is_dir():
            workspace_root = Path.cwd().resolve()
            output_base = workspace_root if root.is_relative_to(workspace_root) else root
            return root, output_base
        return None

    relative = Path(directory)
    for repo_root in _repo_root_candidates(inputs, context):
        root = (repo_root / relative).resolve()
        if not root.is_relative_to(repo_root):
            continue
        if root.exists() and root.is_dir():
            return root, repo_root
    return None

async def _github_default_branch(
    client: httpx.AsyncClient,
    *,
    repository: str,
    headers: Mapping[str, str],
) -> str:
    response = await client.get(
        f"https://api.github.com/repos/{repository}",
        headers=dict(headers),
    )
    response.raise_for_status()
    payload = response.json()
    return _string(payload.get("default_branch")) or "main"

async def _discover_github_document_paths(
    *,
    repository: str,
    directory: str,
    extensions: frozenset[str],
    ref: str,
) -> tuple[list[str], str, bool, bool]:
    repo_slug = _github_repository_slug(repository)
    if not repo_slug:
        raise ValueError(
            "repository must be a GitHub owner/repo slug or GitHub URL for remote discovery"
        )

    token, _resolution_error = await GitHubService().resolve_github_token(
        repo=repo_slug, operations=("read",)
    )
    headers = GitHubService._github_headers(token) if token else {}
    normalized_directory = directory.strip("/")
    prefix = f"{normalized_directory}/" if normalized_directory else ""
    async with httpx.AsyncClient(timeout=30.0) as client:
        resolved_ref = ref or await _github_default_branch(
            client,
            repository=repo_slug,
            headers=headers,
        )
        response = await client.get(
            f"https://api.github.com/repos/{repo_slug}/git/trees/{resolved_ref}",
            headers=headers,
            params={"recursive": "1"},
        )
        response.raise_for_status()
        payload = response.json()

    found_directory = normalized_directory == ""
    document_paths: list[str] = []
    for item in _list(payload.get("tree")):
        if not isinstance(item, Mapping):
            continue
        path = _string(item.get("path"))
        if not path:
            continue
        if normalized_directory and path == normalized_directory:
            found_directory = True
            continue
        if prefix and not path.startswith(prefix):
            continue
        found_directory = True
        if _string(item.get("type")).lower() != "blob":
            continue
        if any(path.endswith(ext) for ext in extensions):
            document_paths.append(path)

    return (
        sorted(document_paths),
        resolved_ref,
        bool(payload.get("truncated")),
        found_directory,
    )

def _issue_key(value: Mapping[str, Any]) -> str:
    return _string(value.get("key") or value.get("issueKey")).upper()

def _status_payload(issue: Mapping[str, Any]) -> dict[str, Any]:
    fields = _mapping(issue.get("fields"))
    return _mapping(fields.get("status") or issue.get("status"))

def _status_name(issue: Mapping[str, Any]) -> str:
    return _string(_status_payload(issue).get("name"))

def _status_is_done(issue: Mapping[str, Any]) -> bool:
    status = _status_payload(issue)
    if _string(status.get("name")).lower() == "done":
        return True
    category = _mapping(status.get("statusCategory") or status.get("category"))
    return _string(category.get("key") or category.get("name")).lower() == "done"

def _issue_links(issue: Mapping[str, Any]) -> list[dict[str, Any]]:
    fields = _mapping(issue.get("fields"))
    candidates = (
        fields.get("issuelinks")
        or fields.get("issueLinks")
        or issue.get("issuelinks")
        or issue.get("issueLinks")
        or []
    )
    return [dict(item) for item in _list(candidates) if isinstance(item, Mapping)]

def _is_blocking_link_type(
    link: Mapping[str, Any],
    *,
    link_type_name: str,
) -> bool:
    link_type = _mapping(link.get("type"))
    configured = _string(link_type_name).lower() or "blocks"
    name = _string(link_type.get("name")).lower()
    if name:
        return name == configured
    outward = _string(link_type.get("outward")).lower()
    inward = _string(link_type.get("inward")).lower()
    return outward == "blocks" and inward == "is blocked by"

def _blocking_issue_from_link(
    link: Mapping[str, Any],
    *,
    target_issue_key: str,
    link_type_name: str,
) -> dict[str, Any] | None:
    if not _is_blocking_link_type(link, link_type_name=link_type_name):
        return None

    target = target_issue_key.upper()
    outward_issue = _mapping(link.get("outwardIssue") or link.get("outward_issue"))
    inward_issue = _mapping(link.get("inwardIssue") or link.get("inward_issue"))
    outward_key = _issue_key(outward_issue)
    inward_key = _issue_key(inward_issue)

    if outward_issue and inward_issue:
        if inward_key == target and outward_key and outward_key != target:
            return outward_issue
        return None

    # Jira issue GET responses include only the other side of the link. For a
    # target blocked by another issue, Jira exposes that blocker as outwardIssue.
    if outward_issue and outward_key != target:
        return outward_issue
    return None

def _coerce_story_payload(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, str) and value.strip():
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []
    if isinstance(value, Mapping):
        for key in ("stories", "userStories", "user_stories", "items", "issues"):
            stories = _list(value.get(key))
            if stories:
                return [dict(story) for story in stories if isinstance(story, Mapping)]
        return [dict(value)] if value.get("summary") or value.get("title") else []
    return [dict(story) for story in _list(value) if isinstance(story, Mapping)]

def _parse_story_breakdown_payload(value: Any) -> Any:
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str) and value.strip():
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value

def _has_explicit_empty_story_list(value: Any) -> bool:
    if isinstance(value, str) and value.strip():
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return False
    if isinstance(value, Mapping):
        for key in ("stories", "userStories", "user_stories", "items", "issues"):
            if key not in value:
                continue
            stories_value = value.get(key)
            return (
                isinstance(stories_value, Sequence)
                and not isinstance(stories_value, (str, bytes, bytearray))
                and len(stories_value) == 0
            )
        return False
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return len(value) == 0
    return False


def _story_breakdown_failure_reason(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return ""
    if not isinstance(value, Mapping):
        return ""
    error = _mapping(value.get("error"))
    if not error:
        return ""
    code = _string(error.get("code")) or "story_breakdown_failed"
    message = _string(error.get("message")) or "Story breakdown failed."
    return f"Story breakdown failed before Jira creation: {code}: {message}"

def _story_summary(story: Mapping[str, Any], *, index: int) -> str:
    for key in ("summary", "title", "name", "userStory", "user_story"):
        value = _string(story.get(key))
        if value:
            return value[:255]
    return f"Story {index}"

def _format_story_section(title: str, value: Any) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, str):
        text = value.strip()
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        text = "\n".join(f"- {item}" for item in value if _string(item))
    else:
        text = json.dumps(value, indent=2, sort_keys=True)
    return f"\n\n{title}\n{text}" if text else ""

def _story_description(story: Mapping[str, Any]) -> str:
    description = _string(
        story.get("description")
        or story.get("body")
        or story.get("narrative")
        or story.get("userStory")
        or story.get("user_story")
    )
    sections = [
        _format_story_section(
            "Acceptance Criteria",
            story.get("acceptanceCriteria") or story.get("acceptance_criteria"),
        ),
        _format_story_section("Requirements", story.get("requirements")),
        _format_story_section(
            "Source",
            story.get("source") or story.get("traceability"),
        ),
    ]
    return (description + "".join(sections)).strip() or _story_summary(story, index=1)

def _normalized_story_token(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", _string(value).lower()).strip("_")

def _story_issue_creation(story: Mapping[str, Any]) -> dict[str, Any]:
    value = (
        story.get("issueCreation")
        or story.get("issue_creation")
        or story.get("jiraCreation")
        or story.get("jira_creation")
    )
    return dict(value) if isinstance(value, Mapping) else {}

def _story_implementation_status(story: Mapping[str, Any]) -> str:
    return _normalized_story_token(
        story.get("implementationStatus")
        or story.get("implementation_status")
        or story.get("status")
    )

def _explicit_issue_creation_action(story: Mapping[str, Any]) -> str:
    issue_creation = _story_issue_creation(story)
    return _normalized_story_token(
        issue_creation.get("action")
        or story.get("issueCreationAction")
        or story.get("issue_creation_action")
        or story.get("jiraCreationAction")
        or story.get("jira_creation_action")
    )


def _normalize_issue_creation_action(action: str) -> str:
    """Map an explicit creation action onto the existing wire values.

    ``manual_review`` stays a decodable wire value for non-mutating
    suspension: unknown or unsupported actions suspend as
    ``manual_review`` instead of failing or silently creating work.
    """
    normalized = _normalized_story_token(action)
    if not normalized:
        return ""
    if normalized in STORY_JIRA_KNOWN_ACTIONS:
        return normalized
    return STORY_JIRA_ACTION_MANUAL_REVIEW


def _story_issue_creation_action(story: Mapping[str, Any]) -> str:
    action = _explicit_issue_creation_action(story)
    if action:
        return _normalize_issue_creation_action(action)
    status = _story_implementation_status(story)
    if status == STORY_IMPLEMENTATION_STATUS_FULLY_IMPLEMENTED:
        return STORY_JIRA_ACTION_SKIP
    if status == STORY_IMPLEMENTATION_STATUS_PARTIALLY_IMPLEMENTED:
        return STORY_JIRA_ACTION_CREATE_REMAINING_WORK_ISSUE
    if status == STORY_IMPLEMENTATION_STATUS_UNVERIFIABLE:
        return STORY_JIRA_ACTION_MANUAL_REVIEW
    if status and status not in STORY_IMPLEMENTATION_KNOWN_STATUSES:
        return STORY_JIRA_ACTION_MANUAL_REVIEW
    return STORY_JIRA_ACTION_CREATE_ISSUE


def _continuation_for_reconciliation_block(
    *,
    reason: str,
    missing_input: str = "",
) -> dict[str, Any]:
    """Report who owns a reconciliation block and what unblocks it.

    Recoverable evidence gaps stay automation-owned with the specific
    missing input. Only genuine user decisions or explicit holds are
    human-owned.
    """
    normalized_reason = _string(reason).lower()
    if any(
        marker in normalized_reason
        for marker in (
            "operator hold",
            "user decision",
            "explicit hold",
            "human approval",
        )
    ):
        owner = "human"
    else:
        owner = "automation"
    continuation: dict[str, Any] = {"owner": owner}
    if missing_input:
        continuation["missingInput"] = missing_input
    if reason:
        continuation["reason"] = _string(reason)
    return continuation

def _story_issue_creation_reason(story: Mapping[str, Any]) -> str:
    issue_creation = _story_issue_creation(story)
    return _string(
        issue_creation.get("reason")
        or story.get("issueCreationReason")
        or story.get("issue_creation_reason")
        or story.get("jiraCreationReason")
        or story.get("jira_creation_reason")
    )

def _story_remaining_work(story: Mapping[str, Any]) -> dict[str, Any]:
    value = story.get("remainingWork") or story.get("remaining_work")
    return dict(value) if isinstance(value, Mapping) else {}

def _story_implemented_evidence(story: Mapping[str, Any]) -> list[Any]:
    return _list(
        story.get("implementedEvidence")
        or story.get("implemented_evidence")
        or story.get("evidence")
    )

def _format_implemented_evidence_for_jira(story: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    for item in _story_implemented_evidence(story):
        if isinstance(item, Mapping):
            requirement = _string(
                item.get("requirement")
                or item.get("coverageId")
                or item.get("coverage_id")
                or item.get("id")
            )
            status = _string(item.get("status"))
            evidence = _string(item.get("evidence") or item.get("details"))
            parts = [part for part in (requirement, status, evidence) if part]
            if parts:
                lines.append(" - ".join(parts))
        else:
            text = _string(item)
            if text:
                lines.append(text)
    return lines

def _remaining_work_list(
    remaining_work: Mapping[str, Any],
    *keys: str,
) -> list[Any]:
    for key in keys:
        items = _list(remaining_work.get(key))
        if items:
            return items
    return []

def _story_for_remaining_jira_work(
    story: Mapping[str, Any],
    *,
    index: int,
) -> dict[str, Any] | None:
    remaining_work = _story_remaining_work(story)
    if not remaining_work:
        return None

    adjusted = dict(story)
    original_summary = _story_summary(story, index=index)
    adjusted["summary"] = _string(
        remaining_work.get("summary")
        or remaining_work.get("title")
    ) or f"Complete remaining work for {original_summary}"

    remaining_description = _string(
        remaining_work.get("description")
        or remaining_work.get("body")
        or remaining_work.get("narrative")
    )
    original_description = _story_description(story)
    evidence_lines = _format_implemented_evidence_for_jira(story)
    description_parts = [
        "Remaining Work\n" + (remaining_description or adjusted["summary"]),
        _format_story_section("Already Implemented Evidence", evidence_lines),
        _format_story_section("Original Story Scope", original_description),
    ]
    adjusted["description"] = "\n".join(
        part for part in description_parts if part
    ).strip()

    acceptance = _remaining_work_list(
        remaining_work,
        "acceptanceCriteria",
        "acceptance_criteria",
        "remainingAcceptanceCriteria",
        "remaining_acceptance_criteria",
    )
    if acceptance:
        adjusted["acceptanceCriteria"] = acceptance
        adjusted.pop("acceptance_criteria", None)
    else:
        adjusted.pop("acceptanceCriteria", None)
        adjusted.pop("acceptance_criteria", None)
    requirements = _remaining_work_list(
        remaining_work,
        "requirements",
        "remainingRequirements",
        "remaining_requirements",
    )
    if requirements:
        adjusted["requirements"] = requirements
    else:
        adjusted.pop("requirements", None)
    adjusted["originalStorySummary"] = original_summary
    return adjusted

def _story_reconciliation_record(
    story: Mapping[str, Any],
    *,
    index: int,
    action: str,
) -> dict[str, Any]:
    record = {
        "storyId": _story_id(story, index=index),
        "storyIndex": index,
        "summary": _story_summary(story, index=index),
        "implementationStatus": _story_implementation_status(story),
        "issueCreationAction": action,
        "jiraCreationAction": action,
    }
    reason = _story_issue_creation_reason(story)
    if reason:
        record["reason"] = reason
    evidence = _story_implemented_evidence(story)
    if evidence:
        record["implementedEvidence"] = evidence
    return record

def _reconcile_stories_for_issue_creation(
    stories: Sequence[Mapping[str, Any]],
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    eligible: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    partial_adjusted: list[dict[str, Any]] = []

    for index, story in enumerate(stories, start=1):
        action = _story_issue_creation_action(story)
        status = _story_implementation_status(story)
        if action in STORY_JIRA_SKIP_ACTIONS or (
            status == STORY_IMPLEMENTATION_STATUS_FULLY_IMPLEMENTED
            and action not in STORY_JIRA_CREATE_ACTIONS
        ):
            skipped.append(
                _story_reconciliation_record(story, index=index, action=action)
            )
            continue
        if action in STORY_JIRA_BLOCK_ACTIONS or (
            status == STORY_IMPLEMENTATION_STATUS_UNVERIFIABLE
            and action not in STORY_JIRA_CREATE_ACTIONS
        ):
            blocked_record = _story_reconciliation_record(
                story, index=index, action=action
            )
            explicit_action = _explicit_issue_creation_action(story)
            if explicit_action and explicit_action not in STORY_JIRA_KNOWN_ACTIONS:
                missing_input = (
                    f"issueCreation.action '{explicit_action}' is not a "
                    "supported creation action"
                )
            else:
                missing_input = _string(
                    blocked_record.get("reason")
                ) or "implementation evidence for the blocked story"
            blocked_record["continuation"] = (
                _continuation_for_reconciliation_block(
                    reason=_string(blocked_record.get("reason")),
                    missing_input=missing_input,
                )
            )
            blocked.append(blocked_record)
            continue
        if (
            action == STORY_JIRA_ACTION_CREATE_REMAINING_WORK_ISSUE
            or status == STORY_IMPLEMENTATION_STATUS_PARTIALLY_IMPLEMENTED
        ):
            adjusted = _story_for_remaining_jira_work(story, index=index)
            if adjusted is None:
                blocked_record = _story_reconciliation_record(
                    story,
                    index=index,
                    action=STORY_JIRA_ACTION_MANUAL_REVIEW,
                )
                blocked_record.setdefault(
                    "reason",
                    "Partially implemented stories require remainingWork before "
                    "issue creation can safely narrow the issue scope.",
                )
                blocked_record["continuation"] = (
                    _continuation_for_reconciliation_block(
                        reason=_string(blocked_record.get("reason")),
                        missing_input="remainingWork",
                    )
                )
                blocked.append(blocked_record)
                continue
            partial_adjusted.append(
                _story_reconciliation_record(story, index=index, action=action)
            )
            eligible.append(adjusted)
            continue
        eligible.append(dict(story))

    return eligible, skipped, blocked, partial_adjusted

def _breakdown_source_path(value: Any) -> str:
    if not isinstance(value, Mapping):
        return ""
    source = value.get("source")
    if isinstance(source, Mapping):
        path = _string(source.get("referencePath") or source.get("path"))
        if path:
            return path
    for key in ("sourceDocument", "source_document"):
        path = _string(value.get(key))
        if path:
            return path
    return ""


def _normalize_source_document_class(value: Any) -> str:
    return _string(value).strip().lower().replace("_", "-")


def _breakdown_source_document_class(value: Any) -> str:
    if not isinstance(value, Mapping):
        return ""
    source = value.get("source")
    if isinstance(source, Mapping):
        source_class = _normalize_source_document_class(
            source.get("sourceDocumentClass")
            or source.get("source_document_class")
            or source.get("documentClass")
            or source.get("document_class")
        )
        if source_class:
            return source_class
    return _normalize_source_document_class(
        value.get("sourceDocumentClass")
        or value.get("source_document_class")
        or value.get("documentClass")
        or value.get("document_class")
    )


def _is_canonical_source_path(path: str) -> bool:
    normalized = _string(path).replace("\\", "/")
    if normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
    if not normalized:
        return False
    if normalized == "AGENTS.md" or normalized.endswith("/AGENTS.md"):
        return True
    if normalized.startswith("docs/tmp/") or "/docs/tmp/" in normalized:
        return False
    return normalized.startswith("docs/") or "/docs/" in normalized


BREAKDOWN_SOURCE_KIND_EXPLICIT_FILE = "explicit-file"
BREAKDOWN_SOURCE_KIND_TRUSTED_ISSUE = "trusted-issue"
BREAKDOWN_SOURCE_KIND_INLINE = "inline"
BREAKDOWN_SOURCE_KIND_IMPERATIVE = "imperative"
BREAKDOWN_SOURCE_KIND_AMBIGUOUS = "ambiguous-source"

_AMBIGUOUS_SOURCE_RESOLUTION_STATUSES = frozenset(
    {"ambiguous", "invalid_candidates", "invalid_explicit_path"}
)


def _resolve_breakdown_source_kind(selection: Mapping[str, Any]) -> str:
    """Classify the selected breakdown source by meaning and authority.

    The owning document authority and the selected input kind decide the
    result, not just a ``docs/`` path prefix: an explicit file path, a
    trusted issue brief, inline instructions, imperative input describing
    actionable outcomes, or an ambiguous selection across candidates.
    """
    if not isinstance(selection, Mapping):
        return BREAKDOWN_SOURCE_KIND_INLINE
    source = selection.get("source")
    source_mapping = dict(source) if isinstance(source, Mapping) else {}
    source_class = _breakdown_source_document_class(selection)
    for container in (selection, source_mapping):
        resolution = container.get("sourceResolution") or container.get(
            "source_resolution"
        )
        if isinstance(resolution, Mapping):
            status = _string(
                resolution.get("status") or resolution.get("sourceStatus")
            ).lower()
            if status in _AMBIGUOUS_SOURCE_RESOLUTION_STATUSES:
                return BREAKDOWN_SOURCE_KIND_AMBIGUOUS
    candidates: list[Any] = []
    for container in (selection, source_mapping):
        for key in ("sourceCandidates", "source_candidates", "candidates"):
            items = _list(container.get(key))
            if items:
                candidates = items
                break
        if candidates:
            break
    if len(candidates) > 1:
        return BREAKDOWN_SOURCE_KIND_AMBIGUOUS
    if source_class == "imperative-input":
        return BREAKDOWN_SOURCE_KIND_IMPERATIVE
    source_issue_key = _string(
        selection.get("sourceIssueKey")
        or selection.get("source_issue_key")
        or selection.get("source_issue")
        or source_mapping.get("sourceIssueKey")
        or source_mapping.get("source_issue_key")
    )
    source_path = _string(
        source_mapping.get("referencePath")
        or source_mapping.get("reference_path")
        or source_mapping.get("path")
    ) or _breakdown_source_path(selection)
    if source_issue_key and not source_path:
        return BREAKDOWN_SOURCE_KIND_TRUSTED_ISSUE
    if source_path:
        return BREAKDOWN_SOURCE_KIND_EXPLICIT_FILE
    return BREAKDOWN_SOURCE_KIND_INLINE


def _require_unambiguous_breakdown_source(payload: Any) -> None:
    """Fail fast when the selected breakdown source is ambiguous.

    Consumed by the story issue-creation paths so an unresolved
    multi-candidate selection raises an actionable source-resolution
    error instead of decomposing an arbitrary candidate.
    """
    if not isinstance(payload, Mapping):
        return
    if _resolve_breakdown_source_kind(payload) != BREAKDOWN_SOURCE_KIND_AMBIGUOUS:
        return
    raise ValueError(
        "Ambiguous breakdown source: multiple candidate documents were "
        "selected with no explicit source. Choose one source document or "
        "provide explicit sourceResolution before breakdown."
    )


def _filter_pending_stories_by_receipts(
    stories: Sequence[Mapping[str, Any]],
    issue_mappings: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split requested stories into pending work and existing receipts.

    Reconciles a partial creation run through its existing issue mappings
    before retry: stories with a matching receipt keep their original
    issue identity and saved work, while only unfinished effects are
    returned for continuation. No new ledger is created and no re-search
    for a different target occurs.
    """
    receipts: dict[str, dict[str, Any]] = {}
    receipts_by_index: dict[int, dict[str, Any]] = {}
    for mapping in issue_mappings:
        if not isinstance(mapping, Mapping):
            continue
        receipt = dict(mapping)
        story_id = _string(receipt.get("storyId") or receipt.get("story_id"))
        if story_id and story_id not in receipts:
            receipts[story_id] = receipt
        if story_id:
            # A receipt with a stable story ID is only valid for that story.
            # Positional fallback stays reserved for legacy receipts without
            # a stable ID so a changed breakdown cannot claim a mismatched
            # receipt by retained position.
            continue
        for key in ("storyIndex", "story_index"):
            raw_index = receipt.get(key)
            try:
                index = int(raw_index) if raw_index is not None else 0
            except (TypeError, ValueError):
                continue
            if index > 0 and index not in receipts_by_index:
                receipts_by_index[index] = receipt

    pending: list[dict[str, Any]] = []
    already_created: list[dict[str, Any]] = []
    for index, story in enumerate(stories, start=1):
        if not isinstance(story, Mapping):
            continue
        story_id = _story_id(story, index=index)
        receipt = receipts.get(story_id) or receipts_by_index.get(index)
        if receipt is not None:
            already_created.append(dict(receipt))
        else:
            pending.append(dict(story))
    return pending, already_created


def _ordered_partial_mappings(
    *,
    eligible_stories: Sequence[Mapping[str, Any]],
    resumed_mappings: Sequence[Mapping[str, Any]],
    new_mappings: Sequence[Mapping[str, Any]],
    new_created: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Combine resumed and newly created mappings in eligible-story order.

    Used when creation stops partway so the partial result keeps each
    completed story's stable ID-linked receipt for the retry instead of
    only raw provider objects.
    """
    resumed_by_id = {
        _string(item.get("storyId") or item.get("story_id")): dict(item)
        for item in resumed_mappings
        if isinstance(item, Mapping)
        and _string(item.get("storyId") or item.get("story_id"))
    }
    new_by_id = {
        _string(item.get("storyId") or item.get("story_id")): dict(item)
        for item in new_mappings
        if isinstance(item, Mapping)
        and _string(item.get("storyId") or item.get("story_id"))
    }
    created_by_id: dict[str, dict[str, Any]] = {}
    for mapping_item, created_item in zip(new_mappings, new_created):
        if not isinstance(mapping_item, Mapping) or not isinstance(
            created_item, Mapping
        ):
            continue
        sid = _string(mapping_item.get("storyId") or mapping_item.get("story_id"))
        if sid and sid not in created_by_id:
            created_by_id[sid] = dict(created_item)
    combined_mappings: list[dict[str, Any]] = []
    combined_created: list[dict[str, Any]] = []
    for eligible_index, eligible_story in enumerate(eligible_stories, start=1):
        if not isinstance(eligible_story, Mapping):
            continue
        eligible_id = _story_id(eligible_story, index=eligible_index)
        if eligible_id in resumed_by_id:
            combined_mappings.append(resumed_by_id[eligible_id])
            combined_created.append(dict(resumed_by_id[eligible_id]))
        elif eligible_id in new_by_id:
            combined_mappings.append(new_by_id[eligible_id])
            combined_created.append(
                created_by_id.get(eligible_id, new_by_id[eligible_id])
            )
    return combined_mappings, combined_created


def _source_reference_requires_claim_ids(
    *,
    source_document_class: str,
    source_path: str,
) -> bool:
    source_class = _normalize_source_document_class(source_document_class)
    if _is_canonical_source_path(source_path):
        return True
    if source_class == "canonical-declarative":
        return True
    if source_class in {"declarative-text", "imperative-input"}:
        return False
    return _is_canonical_source_path(source_path)


def _story_source_reference(
    story: Mapping[str, Any],
    *,
    fallback_path: str = "",
) -> dict[str, Any]:
    source_ref = story.get("sourceReference") or story.get("source_reference")
    if isinstance(source_ref, Mapping):
        reference = dict(source_ref)
    elif isinstance(source_ref, str):
        reference = {"path": source_ref}
    else:
        reference = {}
    path = _string(reference.get("path") or fallback_path)
    if path:
        reference["path"] = path
    return reference

def _missing_source_reference_story_ids(
    stories: Sequence[Mapping[str, Any]],
    *,
    fallback_path: str,
) -> list[str]:
    missing: list[str] = []
    for index, story in enumerate(stories, start=1):
        reference = _story_source_reference(story, fallback_path=fallback_path)
        if not _string(reference.get("path")):
            missing.append(_story_id(story, index=index))
    return missing

def _story_source_claim_ids(reference: Mapping[str, Any]) -> list[str]:
    return [
        _string(item)
        for item in _list(reference.get("claimIds") or reference.get("claim_ids"))
        if _string(item)
    ]

def _missing_source_claim_story_ids(
    stories: Sequence[Mapping[str, Any]],
    *,
    fallback_path: str,
    source_document_class: str = "",
) -> list[str]:
    missing: list[str] = []
    for index, story in enumerate(stories, start=1):
        reference = _story_source_reference(story, fallback_path=fallback_path)
        source_path = _string(reference.get("path"))
        if (
            source_path
            and _source_reference_requires_claim_ids(
                source_document_class=source_document_class,
                source_path=source_path,
            )
            and not _story_source_claim_ids(reference)
        ):
            missing.append(_story_id(story, index=index))
    return missing

def _requires_story_source_reference(
    *,
    inputs: Mapping[str, Any],
    story_output: Mapping[str, Any],
    fallback_path: str,
) -> bool:
    raw_value = None
    policy_provided = False
    for container in (story_output, inputs):
        for key in ("sourceReferencePolicy", "source_reference_policy"):
            if key in container:
                raw_value = container.get(key)
                policy_provided = True
                break
        if policy_provided:
            break
    if raw_value is None:
        return bool(fallback_path)
    if isinstance(raw_value, bool):
        return raw_value

    raw_policy = str(raw_value).strip().lower()
    if raw_policy in {
        "true",
        "yes",
        "1",
        "on",
        "require",
        "required",
        "source_required",
        "source-reference-required",
        "source_reference_required",
    }:
        return True
    if raw_policy in {
        "false",
        "no",
        "0",
        "off",
        "allow_missing",
        "inline",
        "optional",
        "source_optional",
        "source-reference-optional",
        "source_reference_optional",
    }:
        return False
    return bool(fallback_path)

def _story_description_with_source(
    story: Mapping[str, Any],
    *,
    fallback_source_path: str,
) -> str:
    description = _story_description(story)
    reference = _story_source_reference(story, fallback_path=fallback_source_path)
    source_path = _string(reference.get("path"))
    source_lines: list[str] = []
    if source_path:
        source_lines.append(f"Source Document: {source_path}")
    source_issue_key = _string(
        reference.get("sourceIssueKey") or reference.get("source_issue_key")
    )
    if source_issue_key:
        source_lines.append(f"Source Issue: {source_issue_key}")
    title = _string(reference.get("title"))
    if title:
        source_lines.append(f"Source Title: {title}")
    sections = [
        _string(item)
        for item in _list(reference.get("sections"))
        if _string(item)
    ]
    if sections:
        source_lines.append(
            "Source Sections:\n" + "\n".join(f"- {item}" for item in sections)
        )
    claim_ids = [
        _string(item)
        for item in _list(reference.get("claimIds") or reference.get("claim_ids"))
        if _string(item)
    ]
    if claim_ids:
        source_lines.append(
            "Canonical Claim IDs:\n" + "\n".join(f"- {item}" for item in claim_ids)
        )
    coverage_ids = [
        _string(item)
        for item in _list(reference.get("coverageIds") or reference.get("coverage_ids"))
        if _string(item)
    ]
    if coverage_ids:
        source_lines.append(
            "Coverage IDs:\n" + "\n".join(f"- {item}" for item in coverage_ids)
        )
    if not source_lines:
        return description
    source_block = "Source Reference\n" + "\n".join(source_lines)
    if not description:
        return source_block
    return (source_block + "\n\n" + description).strip()

def _truncate_jira_description(description: str) -> str:
    if len(description) <= JIRA_DESCRIPTION_MAX_CHARS:
        return description
    limit = JIRA_DESCRIPTION_MAX_CHARS - len(JIRA_DESCRIPTION_TRUNCATION_SUFFIX)
    return description[:limit].rstrip() + JIRA_DESCRIPTION_TRUNCATION_SUFFIX

def _parent_issue_key(
    *,
    story: Mapping[str, Any],
    jira_payload: Mapping[str, Any],
    inputs: Mapping[str, Any],
) -> str:
    for source in (story, jira_payload, inputs):
        value = source.get("parentIssueKey") or source.get("parent_issue_key")
        if isinstance(value, Mapping):
            value = value.get("key")
        normalized = _string(value)
        if normalized:
            return normalized
    parent = story.get("parent") or jira_payload.get("parent") or inputs.get("parent")
    if isinstance(parent, Mapping):
        return _string(parent.get("key") or parent.get("issueKey"))
    return _string(parent)

def _workflow_marker_label(
    *,
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> str:
    for source in (inputs, context or {}):
        for key in (
            "workflowId",
            "workflow_id",
            "runId",
            "run_id",
            "executionId",
            "execution_id",
            "agentRunId",
            "agent_run_id",
        ):
            value = _string(source.get(key))
            if value:
                sanitized = re.sub(r"[^A-Za-z0-9_-]+", "-", value).strip("-_")
                if sanitized:
                    return f"moonmind-workflow-{sanitized}"[:255]
    return ""

def _issue_matches_summary(issue: Mapping[str, Any], summary: str) -> bool:
    fields = issue.get("fields")
    if isinstance(fields, Mapping):
        return _string(fields.get("summary")) == summary
    return _string(issue.get("summary")) == summary

def _extract_search_issues(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, Mapping):
        candidates = payload.get("issues") or payload.get("items") or []
    else:
        candidates = payload
    return [dict(issue) for issue in _list(candidates) if isinstance(issue, Mapping)]

def _story_id(story: Mapping[str, Any], *, index: int) -> str:
    for key in ("id", "storyId", "story_id", "key"):
        value = _string(story.get(key))
        if value:
            return value
    return f"STORY-{index:03d}"

def _story_dependency_ids(story: Mapping[str, Any]) -> list[str]:
    """Return the story IDs a story declares as prerequisites, in order.

    moonspec-breakdown emits a per-story ``dependencies`` field ("story IDs this
    story truly depends on"). Each entry may be a plain ID string or an object
    carrying the ID. Values are normalized to stable, de-duplicated ID strings.
    """
    raw = (
        story.get("dependencies")
        or story.get("dependencyIds")
        or story.get("dependency_ids")
    )
    ids: list[str] = []
    for item in _list(raw):
        if isinstance(item, Mapping):
            value = _string(
                item.get("id")
                or item.get("storyId")
                or item.get("story_id")
                or item.get("key")
            )
        else:
            value = _string(item)
        if value and value not in ids:
            ids.append(value)
    return ids

def _issue_mappings_from_inputs(
    inputs: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    jira_payload = _mapping(inputs.get("jira"))
    input_previous_outputs = _mapping(
        inputs.get("previousOutputs")
        or inputs.get("previous_outputs")
    )
    context_previous_outputs = _mapping(
        (context or {}).get("previousOutputs")
        or (context or {}).get("previous_outputs")
    )
    input_previous_jira_payload = _mapping(input_previous_outputs.get("jira"))
    context_previous_jira_payload = _mapping(context_previous_outputs.get("jira"))
    candidates = (
        jira_payload.get("issueMappings")
        or jira_payload.get("issue_mappings")
        or inputs.get("issueMappings")
        or inputs.get("issue_mappings")
        or jira_payload.get("createdIssues")
        or inputs.get("createdIssues")
        or input_previous_jira_payload.get("issueMappings")
        or input_previous_jira_payload.get("issue_mappings")
        or input_previous_jira_payload.get("createdIssues")
        or input_previous_outputs.get("issueMappings")
        or input_previous_outputs.get("issue_mappings")
        or input_previous_outputs.get("createdIssues")
        or context_previous_jira_payload.get("issueMappings")
        or context_previous_jira_payload.get("issue_mappings")
        or context_previous_jira_payload.get("createdIssues")
        or context_previous_outputs.get("issueMappings")
        or context_previous_outputs.get("issue_mappings")
        or context_previous_outputs.get("createdIssues")
        or []
    )
    mappings = [dict(item) for item in _list(candidates) if isinstance(item, Mapping)]

    def sort_key(item: Mapping[str, Any]) -> tuple[int, str]:
        raw_index = item.get("storyIndex") or item.get("story_index") or 0
        try:
            index = int(raw_index)
        except (TypeError, ValueError):
            index = 0
        return index, _string(item.get("storyId") or item.get("story_id"))

    # Order by declared story dependencies (prerequisites first) so the
    # downstream workflow dependsOn chain matches the Jira blocker chain built by
    # _create_dependency_links. storyIndex order is the stable tie-breaker, so
    # breakdowns without dependencies keep their original creation order.
    ordered = _order_issue_mappings_by_dependencies(sorted(mappings, key=sort_key))
    return [dict(item) for item in ordered]

def _source_issue_key(
    *,
    inputs: Mapping[str, Any],
    traceability: Mapping[str, Any],
) -> str:
    for source in (traceability, inputs):
        value = source.get("sourceIssueKey") or source.get("source_issue_key")
        if value:
            return _string(value)
    return ""


def _is_subtask_issue_type_name(issue_type_name: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "", issue_type_name.strip().lower())
    return normalized == "subtask"


def _stable_idempotency_key(
    *,
    source_issue_key: str,
    story_id: str,
    issue_key: str,
    prefix: str = "jira-orchestrate",
) -> str:
    raw = f"{prefix}:{source_issue_key}:{story_id}:{issue_key}"
    if len(raw) <= 128:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"{prefix}:{source_issue_key}:{digest}"[:128]


def _jira_issue_input_from_mapping(
    *,
    mapping: Mapping[str, Any],
    issue_key: str,
    summary: str,
) -> dict[str, Any]:
    nested_issue = _mapping(
        mapping.get("jiraIssue")
        or mapping.get("jira_issue")
        or mapping.get("issue")
    )
    fields = _mapping(nested_issue.get("fields"))
    raw_field_status = fields.get("status")
    raw_status = nested_issue.get("status")
    raw_field_assignee = fields.get("assignee")
    raw_assignee = nested_issue.get("assignee")
    status = _mapping(raw_field_status or raw_status)
    assignee = _mapping(raw_field_assignee or raw_assignee)
    resolved_key = _first_string(
        issue_key,
        nested_issue.get("key"),
        nested_issue.get("issueKey"),
        nested_issue.get("issue_key"),
        mapping.get("key"),
        mapping.get("issueKey"),
        mapping.get("issue_key"),
    )
    issue: dict[str, Any] = {"key": resolved_key}

    resolved_summary = _first_string(
        summary,
        fields.get("summary"),
        nested_issue.get("summary"),
        mapping.get("summary"),
    )
    if resolved_summary:
        issue["summary"] = resolved_summary

    description = _normalize_jira_text(
        fields.get("description")
        or nested_issue.get("description")
        or nested_issue.get("descriptionText")
        or nested_issue.get("description_text")
        or mapping.get("description")
    )
    if description:
        issue["description"] = description

    url = _first_string(
        mapping.get("issueUrl"),
        mapping.get("issue_url"),
        mapping.get("url"),
        mapping.get("browseUrl"),
        nested_issue.get("url"),
        nested_issue.get("browseUrl"),
    )
    if not url:
        url = (
            _issue_url({**dict(mapping), "key": resolved_key})
            or _issue_url({**dict(nested_issue), "key": resolved_key})
            or ""
        )
    if url:
        issue["url"] = url

    status_name = _first_string(
        status.get("name"),
        raw_field_status if not isinstance(raw_field_status, Mapping) else None,
        raw_status if not isinstance(raw_status, Mapping) else None,
    )
    if status_name:
        issue["status"] = status_name

    assignee_name = _first_string(
        assignee.get("displayName"),
        assignee.get("name"),
        raw_field_assignee
        if not isinstance(raw_field_assignee, Mapping)
        else None,
        raw_assignee if not isinstance(raw_assignee, Mapping) else None,
    )
    if assignee_name:
        issue["assignee"] = assignee_name

    return issue


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _downstream_task_payload(
    *,
    mapping: Mapping[str, Any],
    task_payload: Mapping[str, Any],
    traceability: Mapping[str, Any],
    depends_on: list[str],
    source_issue_key: str,
) -> tuple[str, dict[str, Any]]:
    preset = _JIRA_DOWNSTREAM_PRESET
    preset_label = preset["label"]
    preset_slug = preset["slug"]
    issue_key = _string(mapping.get("issueKey") or mapping.get("issue_key"))
    story_id = _string(mapping.get("storyId") or mapping.get("story_id"))
    summary = _string(mapping.get("summary")) or issue_key
    source_brief_ref = _string(
        traceability.get("sourceBriefRef") or traceability.get("source_brief_ref")
    )
    source_design_path = _string(
        mapping.get("sourceDesignPath") or mapping.get("source_design_path")
    )
    source_claim_ids = [
        _string(item)
        for item in _list(
            mapping.get("sourceClaimIds") or mapping.get("source_claim_ids")
        )
        if _string(item)
    ]
    claim_line = (
        "Source canonical claim IDs: "
        + (", ".join(source_claim_ids) if source_claim_ids else "not provided")
        + ".\n"
    )
    instructions = (
        f"Run {preset_label} for {issue_key}.\n\n"
        f"Source story: {story_id or summary}.\n"
        f"Source summary: {summary}.\n"
        f"Source Jira issue: {source_issue_key or 'unknown'}.\n"
        f"Source design document: {source_design_path or 'not provided'}.\n"
        f"{claim_line}"
        f"Original brief reference: {source_brief_ref or 'not provided'}.\n\n"
        f"Use the existing {preset_label} workflow for this Jira issue. "
        "Do not run implementation inline inside the breakdown workflow."
    )
    runtime = _mapping(task_payload.get("runtime"))
    publish = _mapping(task_payload.get("publish"))
    configured_inputs = dict(_mapping(task_payload.get("inputs")))
    merge_automation_value = (
        task_payload.get("mergeAutomation")
        or task_payload.get("merge_automation")
        or publish.get("mergeAutomation")
        or publish.get("merge_automation")
    )
    if (
        isinstance(merge_automation_value, Mapping)
        and (merge_automation := dict(merge_automation_value))
        and _truthy(merge_automation.get("enabled"))
        and _string(publish.get("mode")).lower() == "pr"
    ):
        publish["mergeAutomation"] = {**merge_automation, "enabled": True}
        publish.pop("merge_automation", None)
    else:
        publish.pop("mergeAutomation", None)
        publish.pop("merge_automation", None)
    repository = _string(task_payload.get("repository") or task_payload.get("repo"))
    jira_issue_input = _jira_issue_input_from_mapping(
        mapping=mapping,
        issue_key=issue_key,
        summary=summary,
    )
    task: dict[str, Any] = {
        "title": f"Run {preset_label} for {issue_key}: {summary}",
        "instructions": instructions,
        "inputs": {
            **configured_inputs,
            "jira_issue": jira_issue_input,
            "source_design_path": source_design_path,
            "source_claim_ids": source_claim_ids,
            "constraints": (
                f"Preserve source issue {source_issue_key} traceability."
                if source_issue_key
                else ""
            ),
        },
        "taskTemplate": {
            "slug": preset_slug,
        },
    }
    if runtime:
        task["runtime"] = runtime
    if publish:
        task["publish"] = publish
    if repository:
        task["repository"] = repository
    if depends_on:
        task["dependsOn"] = list(depends_on)
    return task["title"], task

async def _create_jira_downstream_tasks_from_issue_mappings(
    inputs: Mapping[str, Any],
    _context: Mapping[str, Any] | None = None,
    *,
    execution_creator: ExecutionCreator | None = None,
    idempotency_prefix: str | None = None,
) -> ToolResult:
    """Create dependent downstream Jira workflow executions from ordered issue mappings."""

    preset = _JIRA_DOWNSTREAM_PRESET
    preset_label = preset["label"]
    preset_idempotency_prefix = idempotency_prefix or preset["idempotencyPrefix"]

    if execution_creator is None:
        raise ValueError(
            f"execution_creator is required for {preset_label} workflow creation."
        )

    context = _context or {}
    issue_mappings = _issue_mappings_from_inputs(inputs, context=context)
    orchestration_payload = _mapping(
        inputs.get("jiraOrchestration") or inputs.get("jira_orchestration")
    )
    task_payload = _mapping(
        orchestration_payload.get("task")
        or inputs.get("task")
    )
    traceability = _mapping(
        orchestration_payload.get("traceability")
        or inputs.get("traceability")
    )
    source_issue_key = _source_issue_key(inputs=inputs, traceability=traceability)
    source_brief_ref = _string(
        traceability.get("sourceBriefRef") or traceability.get("source_brief_ref")
    )
    repository = _string(task_payload.get("repository") or task_payload.get("repo"))
    owner_id = (
        _string(task_payload.get("ownerId") or task_payload.get("owner_id"))
        or _string(inputs.get("ownerId") or inputs.get("owner_id"))
        or _string(context.get("ownerId") or context.get("owner_id"))
        or None
    )
    owner_type = (
        _string(task_payload.get("ownerType") or task_payload.get("owner_type"))
        or _string(inputs.get("ownerType") or inputs.get("owner_type"))
        or _string(context.get("ownerType") or context.get("owner_type"))
        or None
    )

    tasks: list[dict[str, Any]] = []
    dependencies: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    skipped_stories: list[dict[str, Any]] = []
    previous_workflow_id = ""
    previous_story_id = ""
    # Map declared story IDs to their created workflow IDs so each downstream
    # task depends on the stories it declares as prerequisites (matching the Jira
    # blocker chain). ``issue_mappings`` is already ordered prerequisites-first by
    # ``_issue_mappings_from_inputs`` so every prerequisite is created first.
    workflow_id_by_story: dict[str, str] = {}
    mapping_story_ids = {
        _string(mapping.get("storyId") or mapping.get("story_id"))
        for mapping in issue_mappings
        if _string(mapping.get("storyId") or mapping.get("story_id"))
    }

    def _declared_prerequisites(mapping: Mapping[str, Any], story_id: str) -> list[str]:
        return [
            dep
            for dep in _story_dependency_ids(mapping)
            if dep in mapping_story_ids and dep != story_id
        ]

    # When no story declares a resolvable dependency, keep the historical linear
    # chain so dependency-free breakdowns still block each later story by the one
    # before it.
    declared_dependencies = any(
        _declared_prerequisites(
            mapping,
            _string(mapping.get("storyId") or mapping.get("story_id")),
        )
        for mapping in issue_mappings
    )

    for index, mapping in enumerate(issue_mappings, start=1):
        story_id = _string(mapping.get("storyId") or mapping.get("story_id")) or f"STORY-{index:03d}"
        story_index = mapping.get("storyIndex") or mapping.get("story_index") or index
        issue_key = _string(mapping.get("issueKey") or mapping.get("issue_key"))
        summary = _string(mapping.get("summary"))
        base_result = {
            "storyId": story_id,
            "storyIndex": story_index,
            "jiraIssueKey": issue_key,
        }
        if not issue_key:
            failures.append(
                {
                    **base_result,
                    "errorCode": "missing_issue_key",
                    "message": f"{preset_label} workflow creation requires issueKey.",
                }
            )
            skipped_stories.append({**base_result, "summary": summary})
            continue

        if declared_dependencies:
            depends_on_pairs = [
                (dep, workflow_id_by_story[dep])
                for dep in _declared_prerequisites(mapping, story_id)
                if dep in workflow_id_by_story
            ]
        elif previous_workflow_id:
            depends_on_pairs = [(previous_story_id, previous_workflow_id)]
        else:
            depends_on_pairs = []
        depends_on = [workflow_id for _dep_story_id, workflow_id in depends_on_pairs]
        title, task = _downstream_task_payload(
            mapping=mapping,
            task_payload=task_payload,
            traceability=traceability,
            depends_on=depends_on,
            source_issue_key=source_issue_key,
        )
        idempotency_key = _stable_idempotency_key(
            source_issue_key=source_issue_key,
            story_id=story_id,
            issue_key=issue_key,
            prefix=preset_idempotency_prefix,
        )
        try:
            created = execution_creator(
                workflow_type="MoonMind.UserWorkflow",
                owner_id=owner_id,
                owner_type=owner_type,
                title=title,
                input_artifact_ref=None,
                plan_artifact_ref=None,
                manifest_artifact_ref=None,
                failure_policy=None,
                initial_parameters={
                    "requestType": "workflow",
                    "repository": repository or None,
                    "targetRuntime": _string(_mapping(task.get("runtime")).get("mode")) or None,
                    "publishMode": _string(_mapping(task.get("publish")).get("mode")) or None,
                    "workflow": task,
                    "traceability": {
                        "sourceIssueKey": source_issue_key,
                        "sourceBriefRef": source_brief_ref,
                    },
                },
                idempotency_key=idempotency_key,
                repository=repository or None,
                integration="jira",
                summary=f"{preset_label} workflow for {issue_key}.",
            )
            if inspect.isawaitable(created):
                created = await created  # type: ignore[assignment]
        except Exception as exc:
            failures.append(
                {
                    **base_result,
                    "errorCode": "task_creation_failed",
                    "message": str(exc) or "Downstream workflow creation failed.",
                    "dependsOn": depends_on,
                }
            )
            remaining = issue_mappings[index:]
            for skipped in remaining:
                skipped_stories.append(
                    {
                        "storyId": _string(
                            skipped.get("storyId") or skipped.get("story_id")
                        ),
                        "storyIndex": skipped.get("storyIndex")
                        or skipped.get("story_index"),
                        "jiraIssueKey": _string(
                            skipped.get("issueKey") or skipped.get("issue_key")
                        ),
                        "errorCode": "dependency_not_created",
                        "message": "Earlier downstream workflow creation failed.",
                    }
                )
            break

        created_mapping = dict(created)
        workflow_id = _string(
            created_mapping.get("workflowId") or created_mapping.get("workflow_id")
        )
        task_result = {
            **base_result,
            "workflowId": workflow_id,
            "runId": _string(created_mapping.get("runId") or created_mapping.get("run_id")),
            "title": _string(created_mapping.get("title")) or title,
            "created": not bool(created_mapping.get("existing")),
            "existing": bool(created_mapping.get("existing")),
            "dependsOn": depends_on,
            "idempotencyKey": idempotency_key,
        }
        tasks.append(task_result)
        for dep_story_id, dep_workflow_id in depends_on_pairs:
            dependencies.append(
                {
                    "fromWorkflowId": dep_workflow_id,
                    "toWorkflowId": workflow_id,
                    "fromStoryId": dep_story_id,
                    "toStoryId": story_id,
                    "status": "created",
                }
            )
        if story_id:
            workflow_id_by_story[story_id] = workflow_id
        previous_workflow_id = workflow_id
        previous_story_id = story_id

    if not issue_mappings:
        status = "no_downstream_tasks"
    elif failures or skipped_stories:
        status = "partial" if tasks else "no_downstream_tasks"
    else:
        status = "completed"
    workflow_status = (
        "no_downstream_workflows" if status == "no_downstream_tasks" else status
    )

    return ToolResult(
        status="COMPLETED",
        outputs={
            "jiraOrchestration": {
                "status": status,
                "workflowStatus": workflow_status,
                "storyCount": len(issue_mappings),
                "createdTaskCount": len(tasks),
                "createdWorkflowCount": len(tasks),
                "dependencyCount": len(dependencies),
                "tasks": tasks,
                "workflows": tasks,
                "workflowMappings": tasks,
                "dependencies": dependencies,
                "skippedStories": skipped_stories,
                "failures": failures,
                "traceability": {
                    "sourceIssueKey": source_issue_key,
                    "sourceBriefRef": source_brief_ref,
                },
            }
        },
    )

async def create_jira_implement_tasks_from_issue_mappings(
    inputs: Mapping[str, Any],
    _context: Mapping[str, Any] | None = None,
    *,
    execution_creator: ExecutionCreator | None = None,
) -> ToolResult:
    """Create dependent Jira Implement workflow executions from ordered issue mappings."""

    return await _create_jira_downstream_tasks_from_issue_mappings(
        inputs,
        _context,
        execution_creator=execution_creator,
    )


def _github_issue_mappings_from_inputs(
    inputs: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    github_payload = _mapping(inputs.get("github"))
    input_previous_outputs = _mapping(
        inputs.get("previousOutputs") or inputs.get("previous_outputs")
    )
    context_previous_outputs = _mapping(
        (context or {}).get("previousOutputs")
        or (context or {}).get("previous_outputs")
    )
    input_previous_github_payload = _mapping(input_previous_outputs.get("github"))
    context_previous_github_payload = _mapping(context_previous_outputs.get("github"))
    candidates = (
        github_payload.get("issueMappings")
        or github_payload.get("issue_mappings")
        or inputs.get("issueMappings")
        or inputs.get("issue_mappings")
        or github_payload.get("createdIssues")
        or inputs.get("createdIssues")
        or input_previous_github_payload.get("issueMappings")
        or input_previous_github_payload.get("issue_mappings")
        or input_previous_github_payload.get("createdIssues")
        or input_previous_outputs.get("issueMappings")
        or input_previous_outputs.get("issue_mappings")
        or input_previous_outputs.get("createdIssues")
        or context_previous_github_payload.get("issueMappings")
        or context_previous_github_payload.get("issue_mappings")
        or context_previous_github_payload.get("createdIssues")
        or context_previous_outputs.get("issueMappings")
        or context_previous_outputs.get("issue_mappings")
        or context_previous_outputs.get("createdIssues")
        or []
    )
    mappings = [dict(item) for item in _list(candidates) if isinstance(item, Mapping)]

    def sort_key(item: Mapping[str, Any]) -> tuple[int, str]:
        raw_index = item.get("storyIndex") or item.get("story_index") or 0
        try:
            index = int(raw_index)
        except (TypeError, ValueError):
            index = 0
        return index, _string(item.get("storyId") or item.get("story_id"))

    return sorted(mappings, key=sort_key)


def _github_issue_input_from_mapping(
    *,
    mapping: Mapping[str, Any],
    repository: str,
    issue_number: str,
    summary: str,
) -> dict[str, Any]:
    nested_issue = _mapping(
        mapping.get("githubIssue")
        or mapping.get("github_issue")
        or mapping.get("issue")
    )
    resolved_repository = _first_string(
        repository,
        nested_issue.get("repository"),
        nested_issue.get("repo"),
        mapping.get("repository"),
        mapping.get("repo"),
    )
    resolved_number = _first_string(
        issue_number,
        nested_issue.get("number"),
        nested_issue.get("issueNumber"),
        nested_issue.get("issue_number"),
        mapping.get("number"),
        mapping.get("issueNumber"),
        mapping.get("issue_number"),
    )
    issue: dict[str, Any] = {
        "repository": resolved_repository,
        "number": int(resolved_number) if resolved_number.isdigit() else resolved_number,
    }
    resolved_title = _first_string(
        summary,
        nested_issue.get("title"),
        nested_issue.get("summary"),
        mapping.get("title"),
        mapping.get("summary"),
    )
    if resolved_title:
        issue["title"] = resolved_title
    url = _first_string(
        mapping.get("issueUrl"),
        mapping.get("issue_url"),
        mapping.get("url"),
        mapping.get("html_url"),
        nested_issue.get("url"),
        nested_issue.get("html_url"),
    )
    if url:
        issue["url"] = url
    return issue


def _github_downstream_workflow_payload(
    *,
    mapping: Mapping[str, Any],
    task_payload: Mapping[str, Any],
    traceability: Mapping[str, Any],
    depends_on: list[str],
    source_issue_key: str,
) -> tuple[str, dict[str, Any]]:
    preset = _GITHUB_DOWNSTREAM_PRESET
    preset_label = preset["label"]
    preset_slug = preset["slug"]
    repository = _string(
        mapping.get("repository")
        or mapping.get("repo")
        or task_payload.get("repository")
        or task_payload.get("repo")
    )
    issue_number = _string(
        mapping.get("issueNumber")
        or mapping.get("issue_number")
        or mapping.get("number")
    )
    story_id = _string(mapping.get("storyId") or mapping.get("story_id"))
    summary = _string(mapping.get("summary")) or (
        f"{repository}#{issue_number}" if repository and issue_number else issue_number
    )
    source_brief_ref = _string(
        traceability.get("sourceBriefRef") or traceability.get("source_brief_ref")
    )
    source_design_path = _string(
        mapping.get("sourceDesignPath") or mapping.get("source_design_path")
    )
    source_claim_ids = [
        _string(item)
        for item in _list(
            mapping.get("sourceClaimIds") or mapping.get("source_claim_ids")
        )
        if _string(item)
    ]
    github_issue_ref = (
        f"{repository}#{issue_number}" if repository and issue_number else "unknown"
    )
    claim_line = (
        "Source canonical claim IDs: "
        + (", ".join(source_claim_ids) if source_claim_ids else "not provided")
        + ".\n"
    )
    instructions = (
        f"Run {preset_label} for {github_issue_ref}.\n\n"
        f"Source story: {story_id or summary}.\n"
        f"Source summary: {summary}.\n"
        f"Source issue: {source_issue_key or 'unknown'}.\n"
        f"Source design document: {source_design_path or 'not provided'}.\n"
        f"{claim_line}"
        f"Original brief reference: {source_brief_ref or 'not provided'}.\n\n"
        f"Use the existing {preset_label} workflow for this GitHub issue. "
        "Do not run implementation inline inside the breakdown workflow."
    )
    runtime = _mapping(task_payload.get("runtime"))
    publish = _mapping(task_payload.get("publish"))
    configured_inputs = dict(_mapping(task_payload.get("inputs")))
    github_issue_input = _github_issue_input_from_mapping(
        mapping=mapping,
        repository=repository,
        issue_number=issue_number,
        summary=summary,
    )
    # Acceptance A (issue #4178): downstream GitHub implement
    # children are real orchestration producers for the shared admission
    # boundary. The child brief infers ENTRYPOINT_ORCHESTRATION from these
    # trusted signals via _github_admission_entrypoint (orchestrationRunId /
    # parentWorkflowId / nestedImplement). Continuation/retry lineage present
    # in the parent channel is preserved so the same boundary infers
    # continuation/retry instead of falling back to explicit.
    child_inputs: dict[str, Any] = {
        **configured_inputs,
        "github_issue": github_issue_input,
        "github_issue_ref": github_issue_ref,
        "source_design_path": source_design_path,
        "source_claim_ids": source_claim_ids,
        "constraints": (
            f"Preserve source issue {source_issue_key} traceability."
            if source_issue_key
            else ""
        ),
    }
    for signal_source in (task_payload, configured_inputs, traceability, mapping):
        if not isinstance(signal_source, Mapping):
            continue
        for key in (
            "orchestrationRunId",
            "orchestration_run_id",
            "parentWorkflowId",
            "parent_workflow_id",
            "predecessorAttemptId",
            "predecessor_attempt_id",
            "predecessorStopped",
            "predecessor_stopped",
            "handoffUsable",
            "handoff_usable",
            "retryOf",
            "retry_of",
            "attemptRetry",
            "attempt_retry",
            "linkedAttempts",
            "linked_attempts",
        ):
            if key in signal_source and key not in child_inputs:
                child_inputs[key] = signal_source.get(key)
    if source_issue_key and not _string(
        child_inputs.get("parentWorkflowId") or child_inputs.get("parent_workflow_id")
    ):
        child_inputs["parentWorkflowId"] = source_issue_key
    child_inputs["nestedImplement"] = True
    task: dict[str, Any] = {
        "title": f"Run {preset_label} for {github_issue_ref}: {summary}",
        "instructions": instructions,
        "inputs": child_inputs,
        "taskTemplate": {
            "slug": preset_slug,
        },
    }
    if runtime:
        task["runtime"] = runtime
    if publish:
        task["publish"] = publish
    if repository:
        task["repository"] = repository
    if depends_on:
        task["dependsOn"] = list(depends_on)
    return task["title"], task


async def _create_github_downstream_workflows_from_issue_mappings(
    inputs: Mapping[str, Any],
    _context: Mapping[str, Any] | None = None,
    *,
    execution_creator: ExecutionCreator | None = None,
    idempotency_prefix: str | None = None,
) -> ToolResult:
    """Create dependent downstream GitHub issue workflows from ordered mappings."""

    preset = _GITHUB_DOWNSTREAM_PRESET
    preset_label = preset["label"]
    preset_idempotency_prefix = idempotency_prefix or preset["idempotencyPrefix"]

    if execution_creator is None:
        raise ValueError(
            f"execution_creator is required for {preset_label} workflow creation."
        )

    context = _context or {}
    issue_mappings = _github_issue_mappings_from_inputs(inputs, context=context)
    orchestration_payload = _mapping(
        inputs.get("githubOrchestration") or inputs.get("github_orchestration")
    )
    task_payload = _mapping(orchestration_payload.get("task") or inputs.get("task"))
    traceability = _mapping(
        orchestration_payload.get("traceability") or inputs.get("traceability")
    )
    source_issue_key = _source_issue_key(inputs=inputs, traceability=traceability)
    source_brief_ref = _string(
        traceability.get("sourceBriefRef") or traceability.get("source_brief_ref")
    )
    repository = _string(task_payload.get("repository") or task_payload.get("repo"))
    owner_id = (
        _string(task_payload.get("ownerId") or task_payload.get("owner_id"))
        or _string(inputs.get("ownerId") or inputs.get("owner_id"))
        or _string(context.get("ownerId") or context.get("owner_id"))
        or None
    )
    owner_type = (
        _string(task_payload.get("ownerType") or task_payload.get("owner_type"))
        or _string(inputs.get("ownerType") or inputs.get("owner_type"))
        or _string(context.get("ownerType") or context.get("owner_type"))
        or None
    )

    workflows: list[dict[str, Any]] = []
    dependencies: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    skipped_stories: list[dict[str, Any]] = []
    previous_workflow_id = ""

    for index, mapping in enumerate(issue_mappings, start=1):
        story_id = (
            _string(mapping.get("storyId") or mapping.get("story_id"))
            or f"STORY-{index:03d}"
        )
        story_index = mapping.get("storyIndex") or mapping.get("story_index") or index
        issue_number = _string(
            mapping.get("issueNumber")
            or mapping.get("issue_number")
            or mapping.get("number")
        )
        mapping_repository = _string(
            mapping.get("repository") or mapping.get("repo") or repository
        )
        summary = _string(mapping.get("summary"))
        base_result = {
            "storyId": story_id,
            "storyIndex": story_index,
            "repository": mapping_repository,
            "githubIssueNumber": issue_number,
        }
        if not mapping_repository or not issue_number:
            failures.append(
                {
                    **base_result,
                    "errorCode": "missing_github_issue_ref",
                    "message": (
                        f"{preset_label} workflow creation requires repository "
                        "and issueNumber."
                    ),
                }
            )
            skipped_stories.append({**base_result, "summary": summary})
            continue

        depends_on = [previous_workflow_id] if previous_workflow_id else []
        title, task = _github_downstream_workflow_payload(
            mapping={**dict(mapping), "repository": mapping_repository},
            task_payload=task_payload,
            traceability=traceability,
            depends_on=depends_on,
            source_issue_key=source_issue_key,
        )
        idempotency_key = _stable_idempotency_key(
            source_issue_key=source_issue_key,
            story_id=story_id,
            issue_key=f"{mapping_repository}#{issue_number}",
            prefix=preset_idempotency_prefix,
        )
        try:
            created = execution_creator(
                workflow_type="MoonMind.UserWorkflow",
                owner_id=owner_id,
                owner_type=owner_type,
                title=title,
                input_artifact_ref=None,
                plan_artifact_ref=None,
                manifest_artifact_ref=None,
                failure_policy=None,
                initial_parameters={
                    "requestType": "workflow",
                    "repository": mapping_repository,
                    "targetRuntime": _string(_mapping(task.get("runtime")).get("mode")) or None,
                    "publishMode": _string(_mapping(task.get("publish")).get("mode")) or None,
                    "workflow": task,
                    "traceability": {
                        "sourceIssueKey": source_issue_key,
                        "sourceBriefRef": source_brief_ref,
                    },
                },
                idempotency_key=idempotency_key,
                repository=mapping_repository,
                integration="github",
                summary=f"{preset_label} workflow for {mapping_repository}#{issue_number}.",
            )
            if inspect.isawaitable(created):
                created = await created  # type: ignore[assignment]
        except Exception as exc:
            failures.append(
                {
                    **base_result,
                    "errorCode": "workflow_creation_failed",
                    "message": str(exc) or "Downstream workflow creation failed.",
                    "dependsOn": depends_on,
                }
            )
            remaining = issue_mappings[index:]
            for skipped in remaining:
                skipped_repository = _string(
                    skipped.get("repository") or skipped.get("repo") or repository
                )
                skipped_stories.append(
                    {
                        "storyId": _string(skipped.get("storyId") or skipped.get("story_id")),
                        "storyIndex": skipped.get("storyIndex") or skipped.get("story_index"),
                        "repository": skipped_repository,
                        "githubIssueNumber": _string(
                            skipped.get("issueNumber")
                            or skipped.get("issue_number")
                            or skipped.get("number")
                        ),
                        "errorCode": "dependency_not_created",
                        "message": "Earlier downstream workflow creation failed.",
                    }
                )
            break

        created_mapping = dict(created)
        workflow_id = _string(
            created_mapping.get("workflowId") or created_mapping.get("workflow_id")
        )
        workflow_result = {
            **base_result,
            "workflowId": workflow_id,
            "runId": _string(created_mapping.get("runId") or created_mapping.get("run_id")),
            "title": _string(created_mapping.get("title")) or title,
            "created": not bool(created_mapping.get("existing")),
            "existing": bool(created_mapping.get("existing")),
            "dependsOn": depends_on,
            "idempotencyKey": idempotency_key,
        }
        workflows.append(workflow_result)
        if depends_on:
            dependencies.append(
                {
                    "fromWorkflowId": depends_on[0],
                    "toWorkflowId": workflow_id,
                    "fromStoryId": workflows[-2]["storyId"] if len(workflows) > 1 else "",
                    "toStoryId": story_id,
                    "status": "created",
                }
            )
        previous_workflow_id = workflow_id

    if not issue_mappings:
        status = "no_downstream_workflows"
    elif failures or skipped_stories:
        status = "partial" if workflows else "no_downstream_workflows"
    else:
        status = "completed"

    return ToolResult(
        status="COMPLETED",
        outputs={
            "githubWorkflowOrchestration": {
                "status": status,
                "storyCount": len(issue_mappings),
                "createdWorkflowCount": len(workflows),
                "dependencyMode": "workflow_linear_chain" if dependencies else "none",
                "dependencyCount": len(dependencies),
                "workflows": workflows,
                "dependencies": dependencies,
                "skippedStories": skipped_stories,
                "failures": failures,
                "traceability": {
                    "sourceIssueKey": source_issue_key,
                    "sourceBriefRef": source_brief_ref,
                },
            }
        },
    )


async def create_github_issue_implement_workflows_from_issue_mappings(
    inputs: Mapping[str, Any],
    _context: Mapping[str, Any] | None = None,
    *,
    execution_creator: ExecutionCreator | None = None,
) -> ToolResult:
    """Create dependent GitHub Issue Implement workflows from issue mappings."""

    return await _create_github_downstream_workflows_from_issue_mappings(
        inputs,
        _context,
        execution_creator=execution_creator,
    )


def _dependency_mode(
    *,
    inputs: Mapping[str, Any],
    story_output: Mapping[str, Any],
    jira_payload: Mapping[str, Any],
) -> tuple[str, str]:
    for source in (jira_payload, story_output, inputs):
        for key in ("dependencyMode", "dependency_mode", "jiraDependencyMode"):
            if key not in source:
                continue
            raw = source.get(key)
            normalized = str(raw or "").strip().lower()
            if not normalized:
                return "", "Jira dependencyMode must not be blank."
            if normalized not in JIRA_DEPENDENCY_MODES:
                return normalized, (
                    "Unsupported Jira dependencyMode "
                    f"'{normalized}'. Supported values: none, linear_blocker_chain."
                )
            return normalized, ""
    return JIRA_DEPENDENCY_MODE_NONE, ""

async def _find_existing_issue_for_story(
    *,
    service: JiraToolService,
    project_key: str,
    marker_label: str,
    summary: str,
) -> dict[str, Any] | None:
    if not marker_label or not hasattr(service, "search_issues"):
        return None
    try:
        payload = await service.search_issues(
            SearchIssuesRequest(
                projectKey=project_key,
                jql=f'labels = "{marker_label}"',
                fields=["summary", "labels"],
                maxResults=50,
            )
        )
    except Exception:
        return None
    for issue in _extract_search_issues(payload):
        if _issue_matches_summary(issue, summary):
            return {
                "created": False,
                "existing": True,
                "issueKey": issue.get("key") or issue.get("issueKey"),
                "issueId": issue.get("id") or issue.get("issueId"),
                "self": issue.get("self"),
            }
    return None

def _merge_fields(
    *,
    story: Mapping[str, Any],
    jira_payload: Mapping[str, Any],
    marker_label: str = "",
) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for value in (jira_payload.get("fields"), story.get("fields")):
        if isinstance(value, Mapping):
            fields.update(dict(value))
    labels = []
    for value in (jira_payload.get("labels"), story.get("labels")):
        labels.extend(_string(item) for item in _list(value) if _string(item))
    if marker_label:
        labels.append(marker_label)
    if labels:
        fields["labels"] = list(dict.fromkeys(labels))
    return fields

async def _default_github_story_fetcher(repo: str, ref: str, path: str) -> str:
    token, _resolution_error = await GitHubService().resolve_github_token(
        repo=repo, operations=("read",)
    )
    headers = GitHubService._github_headers(token) if token else {}
    api_url = f"https://api.github.com/repos/{repo}/contents/{path}"
    params = {"ref": ref} if ref else None
    async with httpx.AsyncClient(timeout=30.0) as client:
        if token:
            response = await client.get(api_url, headers=headers, params=params)
            response.raise_for_status()
            payload = response.json()
            encoded = _string(payload.get("content"))
            if encoded:
                return base64.b64decode(encoded).decode("utf-8")
        raw_url = f"https://raw.githubusercontent.com/{repo}/{ref or 'main'}/{path}"
        response = await client.get(raw_url)
        response.raise_for_status()
        return response.text

def _fallback_result(
    *,
    reason: str,
    inputs: Mapping[str, Any],
    story_count: int = 0,
    created: Sequence[Mapping[str, Any]] = (),
    issue_mappings: Sequence[Mapping[str, Any]] = (),
    dependency_mode: str = "",
) -> ToolResult:
    branch = _string(inputs.get("targetBranch") or inputs.get("branch"))
    base_ref = _string(inputs.get("startingBranch") or inputs.get("baseBranch"))
    created_issues = [dict(issue) for issue in created]
    mapping_list = [dict(item) for item in issue_mappings if isinstance(item, Mapping)]
    story_output: dict[str, Any] = {
        "mode": "docs_tmp",
        "status": "fallback",
        "reason": reason,
        "storyCount": story_count,
        "path": _string(inputs.get("storyBreakdownPath")),
    }
    if dependency_mode and dependency_mode != JIRA_DEPENDENCY_MODE_NONE:
        story_output["dependencyMode"] = dependency_mode
    jira_output: dict[str, Any] = {}
    if created_issues or mapping_list:
        story_output["createdCount"] = len(created_issues or mapping_list)
        jira_output = {
            "createdCount": len(created_issues or mapping_list),
            "createdIssues": created_issues,
            "issueMappings": mapping_list,
            "partial": True,
        }
    return ToolResult(
        status="COMPLETED",
        outputs={
            "storyOutput": story_output,
            "jira": jira_output,
            "push_status": "",
            "push_branch": branch,
            "push_base_ref": base_ref,
            "repository": _string(inputs.get("repository") or inputs.get("repo")),
        },
    )

def _jira_noop_result(
    *,
    original_story_count: int,
    dependency_mode: str,
    skipped_stories: Sequence[Mapping[str, Any]] = (),
    blocked_stories: Sequence[Mapping[str, Any]] = (),
    partial_stories_adjusted: Sequence[Mapping[str, Any]] = (),
    story_breakdown_artifact_ref: str = "",
    story_breakdown_path: str = "",
) -> ToolResult:
    story_output: dict[str, Any] = {
        "mode": "jira",
        "status": "jira_noop",
        "storyCount": original_story_count,
        "eligibleStoryCount": 0,
        "createdCount": 0,
        "dependencyMode": dependency_mode,
        "skippedStories": [dict(story) for story in skipped_stories],
        "blockedStories": [dict(story) for story in blocked_stories],
        "partialStoriesAdjusted": [
            dict(story) for story in partial_stories_adjusted
        ],
    }
    if story_breakdown_artifact_ref:
        story_output["storyBreakdownArtifactRef"] = story_breakdown_artifact_ref
    if story_breakdown_path:
        story_output["storyBreakdownPath"] = story_breakdown_path
    return ToolResult(
        status="COMPLETED",
        outputs={
            "storyOutput": story_output,
            "jira": {
                "createdCount": 0,
                "createdIssues": [],
                "dependencyMode": dependency_mode,
                "issueMappings": [],
                "linkResults": [],
                "linkCount": 0,
                "dependencyChainComplete": (
                    None
                    if dependency_mode == JIRA_DEPENDENCY_MODE_NONE
                    else True
                ),
                "skippedStories": [dict(story) for story in skipped_stories],
                "blockedStories": [dict(story) for story in blocked_stories],
                "partialStoriesAdjusted": [
                    dict(story) for story in partial_stories_adjusted
                ],
            },
        },
    )

def _unpublished_handoff_reason(
    *,
    previous_outputs: Mapping[str, Any],
    ref: str,
) -> str:
    push_status = _string(
        previous_outputs.get("push_status")
        or previous_outputs.get("pushStatus")
    )
    push_branch = _string(
        previous_outputs.get("push_branch")
        or previous_outputs.get("pushBranch")
    )
    if not push_branch or ref != push_branch:
        return ""
    if push_status == "protected_branch":
        return (
            "Unable to read story breakdown for Jira output because "
            f"the previous step produced it on protected branch '{push_branch}' "
            "and it was not published. Jira story creation requires inline "
            "stories, storyBreakdownArtifactRef, or a readable repo/ref/path "
            "from a published handoff branch."
        )
    if push_status == "no_commits":
        return (
            "Unable to read story breakdown for Jira output because "
            f"the previous step made no commits on handoff branch '{push_branch}'. "
            "The story breakdown was not produced or was not captured as an "
            "inline story payload, storyBreakdownArtifactRef, or readable "
            "repo/ref/path handoff."
    )
    return ""


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _artifact_handoff_required(story_output: Mapping[str, Any]) -> bool:
    if _truthy(
        story_output.get("requiresStoryBreakdownArtifactRef")
        or story_output.get("requires_story_breakdown_artifact_ref")
    ):
        return True
    handoff = str(
        story_output.get("handoff")
        or story_output.get("handoffMode")
        or story_output.get("handoff_mode")
        or story_output.get("storyBreakdownHandoff")
        or story_output.get("story_breakdown_handoff")
        or ""
    ).strip().lower()
    return handoff in {
        "artifact",
        "artifact_ref",
        "artifact-ref",
        "artifact_only",
        "artifact-only",
    }


def _missing_artifact_handoff_reason(
    *,
    path: str,
    repo: str,
    ref: str,
) -> str:
    location = f"`{path}`" if path else "the runtime story breakdown path"
    repo_hint = (
        f" The configured repo/ref fallback was {repo}@{ref}."
        if repo and ref
        else ""
    )
    return (
        "Unable to create Jira issues because Jira-mode story output requires "
        f"a durable storyBreakdownArtifactRef for {location}, but no artifact "
        "reference was provided by the previous step. The breakdown must be "
        "published from the managed agent workspace or passed inline before "
        "Jira issue creation runs."
        + repo_hint
    )


def _repo_handoff_read_failure_reason(
    *,
    repo: str,
    ref: str,
    path: str,
    error: Exception,
) -> str:
    return (
        "Unable to read story breakdown for Jira output from repository "
        f"'{repo}' at ref '{ref}' and path '{path}'. If this breakdown was "
        "generated by a previous agent step, it should be passed as "
        f"storyBreakdownArtifactRef instead of relying on GitHub. GitHub/read "
        f"error: {error}"
    )

def _issue_mapping(
    *,
    story: Mapping[str, Any],
    issue: Mapping[str, Any],
    index: int,
    summary: str,
    fallback_source_path: str = "",
) -> dict[str, Any]:
    mapping = dict(issue)
    mapping["storyId"] = _story_id(story, index=index)
    mapping["storyIndex"] = index
    mapping["summary"] = summary
    mapping["dependencies"] = _story_dependency_ids(story)
    source_reference = _story_source_reference(
        story, fallback_path=fallback_source_path
    )
    mapping["sourceDesignPath"] = _string(source_reference.get("path"))
    mapping["sourceClaimIds"] = _story_source_claim_ids(source_reference)
    return mapping

def _order_issue_mappings_by_dependencies(
    issue_mappings: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Order mappings so each story's declared prerequisites precede it.

    The linear blocker chain links consecutive mappings so the earlier one
    blocks the later one; that is only correct when prerequisites appear before
    the stories that depend on them. moonspec-breakdown is asked to emit stories
    in dependency order, but that ordering is advisory LLM guidance, whereas the
    per-story ``dependencies`` field is the authoritative signal. This performs a
    stable topological sort by that field so an out-of-order (or fully reversed)
    breakdown still produces a chain that runs prerequisites first instead of
    reversing the dependencies. Stories without dependencies keep their original
    relative order, and any dependency cycle falls back to original order for the
    unresolved remainder rather than dropping stories or failing.
    """

    known_ids = {
        _string(mapping.get("storyId"))
        for mapping in issue_mappings
        if _string(mapping.get("storyId"))
    }
    remaining: list[Mapping[str, Any]] = list(issue_mappings)
    ordered: list[Mapping[str, Any]] = []
    resolved: set[str] = set()
    while remaining:
        for position, mapping in enumerate(remaining):
            story_id = _string(mapping.get("storyId"))
            prerequisites = [
                dep
                for dep in _story_dependency_ids(mapping)
                if dep in known_ids and dep != story_id
            ]
            if all(dep in resolved for dep in prerequisites):
                ordered.append(mapping)
                if story_id:
                    resolved.add(story_id)
                remaining.pop(position)
                break
        else:
            # No remaining story has all prerequisites resolved (dependency
            # cycle, or only self/unknown references remain). Preserve the
            # remaining mappings in their original order to stay deterministic.
            ordered.extend(remaining)
            break
    return ordered

def _dependency_link_pairs(
    ordered_mappings: Sequence[Mapping[str, Any]],
) -> list[tuple[Mapping[str, Any], Mapping[str, Any]]]:
    """Return ``(blocker, blocked)`` mapping pairs for the linear blocker chain.

    Each story is linked to the stories it declares as prerequisites, so a
    fan-out breakdown (for example STORY-002 and STORY-003 both depending only on
    STORY-001) produces the direct ``001 blocks 002`` and ``001 blocks 003``
    links instead of a misleading ``001 -> 002 -> 003`` adjacent chain that would
    fabricate ``002 blocks 003`` and drop the real ``001 blocks 003`` edge. When
    no story declares a resolvable dependency, fall back to linking each story to
    the immediately preceding one so dependency-free breakdowns keep the
    historical linear chain. A declared cycle emits a single deterministic link
    per story pair rather than reciprocal ``Blocks`` links.
    """

    mapping_by_id: dict[str, Mapping[str, Any]] = {}
    for mapping in ordered_mappings:
        story_id = _string(mapping.get("storyId"))
        if story_id and story_id not in mapping_by_id:
            mapping_by_id[story_id] = mapping

    def _prerequisites(mapping: Mapping[str, Any]) -> list[str]:
        story_id = _string(mapping.get("storyId"))
        return [
            dep
            for dep in _story_dependency_ids(mapping)
            if dep in mapping_by_id and dep != story_id
        ]

    if not any(_prerequisites(mapping) for mapping in ordered_mappings):
        return list(zip(ordered_mappings, ordered_mappings[1:]))

    pairs: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
    seen: set[tuple[str, str]] = set()
    for mapping in ordered_mappings:
        story_id = _string(mapping.get("storyId"))
        for dep in _prerequisites(mapping):
            if (dep, story_id) in seen or (story_id, dep) in seen:
                continue
            seen.add((dep, story_id))
            pairs.append((mapping_by_id[dep], mapping))
    return pairs

async def _create_dependency_links(
    *,
    service: JiraToolService,
    dependency_mode: str,
    issue_mappings: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], bool | None]:
    if dependency_mode == JIRA_DEPENDENCY_MODE_NONE:
        return [], None
    if dependency_mode != JIRA_DEPENDENCY_MODE_LINEAR_BLOCKER_CHAIN:
        raise ValueError(f"Unsupported Jira dependencyMode '{dependency_mode}'.")

    ordered_mappings = _order_issue_mappings_by_dependencies(issue_mappings)
    link_results: list[dict[str, Any]] = []
    for previous, current in _dependency_link_pairs(ordered_mappings):
        blocks_issue_key = _string(previous.get("issueKey"))
        blocked_issue_key = _string(current.get("issueKey"))
        base_result = {
            "fromStoryId": _string(previous.get("storyId")),
            "fromStoryIndex": previous.get("storyIndex"),
            "toStoryId": _string(current.get("storyId")),
            "toStoryIndex": current.get("storyIndex"),
            "blocksIssueKey": blocks_issue_key,
            "blockedIssueKey": blocked_issue_key,
            "linkType": "Blocks",
        }
        if not blocks_issue_key or not blocked_issue_key:
            link_results.append(
                {
                    **base_result,
                    "status": "failed",
                    "errorCode": "jira_validation_failed",
                    "message": "Jira dependency link requires both issue keys.",
                }
            )
            continue
        try:
            result = await service.create_issue_link(
                CreateIssueLinkRequest(
                    blocksIssueKey=blocks_issue_key,
                    blockedIssueKey=blocked_issue_key,
                )
            )
        except Exception as exc:
            link_results.append(
                {
                    **base_result,
                    "status": "failed",
                    "errorCode": (
                        _string(getattr(exc, "code", ""))
                        or exc.__class__.__name__
                    ),
                    "message": "Jira dependency link creation failed.",
                }
            )
            continue
        status = "existing" if result.get("existing") else "created"
        link_results.append({**base_result, "status": status})

    chain_complete = all(
        item.get("status") in {"created", "existing"} for item in link_results
    )
    return link_results, chain_complete

def _extract_issue_type_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, Mapping):
        candidates = (
            payload.get("issueTypes")
            or payload.get("issuetypes")
            or payload.get("values")
            or payload.get("items")
            or []
        )
    else:
        candidates = payload
    return [dict(item) for item in _list(candidates) if isinstance(item, Mapping)]

async def _resolve_issue_type_id(
    *,
    service: JiraToolService,
    project_key: str,
    issue_type_id: str,
    issue_type_name: str,
) -> str:
    if issue_type_id:
        return issue_type_id
    if not issue_type_name:
        return ""
    payload = await service.list_create_issue_types(
        ListCreateIssueTypesRequest(projectKey=project_key)
    )
    normalized_name = issue_type_name.strip().lower()
    for item in _extract_issue_type_items(payload):
        if _string(item.get("name")).lower() == normalized_name:
            return _string(item.get("id"))
    return ""

async def create_jira_issues_from_stories(
    inputs: Mapping[str, Any],
    _context: Mapping[str, Any] | None = None,
    *,
    jira_service_factory: JiraServiceFactory = JiraToolService,
    story_fetcher: StoryFetcher = _default_github_story_fetcher,
    artifact_reader: ArtifactReader | None = None,
) -> ToolResult:
    """Create one Jira issue per story, or report story-breakdown fallback metadata."""

    previous_outputs = _mapping(
        (_context or {}).get("previousOutputs")
        or (_context or {}).get("previous_outputs")
        or inputs.get("previousOutputs")
        or inputs.get("previous_outputs")
    )
    story_output = _mapping(inputs.get("storyOutput") or inputs.get("story_output"))
    previous_story_output = _mapping(
        previous_outputs.get("storyOutput") or previous_outputs.get("story_output")
    )
    story_output_mode = str(
        story_output.get("mode") or story_output.get("target") or ""
    ).strip().lower()
    jira_payload = _mapping(story_output.get("jira") or inputs.get("jira"))
    project_key = _string(
        jira_payload.get("projectKey")
        or jira_payload.get("project_key")
        or inputs.get("projectKey")
        or inputs.get("project_key")
    )
    issue_type_id = _string(
        jira_payload.get("issueTypeId")
        or jira_payload.get("issue_type_id")
        or inputs.get("issueTypeId")
        or inputs.get("issue_type_id")
    )
    issue_type_name = _string(
        jira_payload.get("issueTypeName")
        or jira_payload.get("issue_type_name")
        or jira_payload.get("issueType")
        or jira_payload.get("issue_type")
        or inputs.get("issueTypeName")
        or inputs.get("issue_type_name")
        or inputs.get("issueType")
        or inputs.get("issue_type")
    )
    fallback_keys = ("fallback", "onFailure", "on_failure")
    fallback_configured = any(key in story_output for key in fallback_keys)
    fallback_on_failure = str(
        next(
            (
                story_output.get(key)
                for key in fallback_keys
                if key in story_output
            ),
            "docs_tmp",
        )
    ).strip().lower() not in {"fail", "none", "false"}
    fallback_for_missing_stories = fallback_on_failure and (
        story_output_mode != "jira" or fallback_configured
    )
    dependency_mode, dependency_mode_error = _dependency_mode(
        inputs=inputs,
        story_output=story_output,
        jira_payload=jira_payload,
    )
    if dependency_mode_error:
        if fallback_on_failure:
            return _fallback_result(
                reason=dependency_mode_error,
                inputs=inputs,
                dependency_mode=dependency_mode,
            )
        raise ValueError(dependency_mode_error)

    raw_story_payload = (
        inputs.get("stories")
        or inputs.get("storyBreakdown")
        or inputs.get("story_breakdown")
        or inputs.get("storyBreakdownJson")
        or previous_outputs.get("stories")
        or previous_outputs.get("storyBreakdown")
        or previous_outputs.get("story_breakdown")
        or previous_outputs.get("storyBreakdownJson")
        or previous_story_output.get("stories")
        or previous_story_output.get("storyBreakdown")
        or previous_story_output.get("story_breakdown")
        or previous_story_output.get("storyBreakdownJson")
    )
    parsed_story_payload = _parse_story_breakdown_payload(raw_story_payload)
    _require_unambiguous_breakdown_source(parsed_story_payload)
    breakdown_source_path = _breakdown_source_path(parsed_story_payload)
    breakdown_source_document_class = _breakdown_source_document_class(
        parsed_story_payload
    )
    stories = _coerce_story_payload(parsed_story_payload)
    artifact_ref_was_read = False
    artifact_payload_had_explicit_empty_stories = False
    artifact_payload_failure_reason = ""
    artifact_ref = ""
    if not stories:
        artifact_ref = _string(
            inputs.get("storyBreakdownArtifactRef")
            or inputs.get("story_breakdown_artifact_ref")
            or story_output.get("storyBreakdownArtifactRef")
            or story_output.get("story_breakdown_artifact_ref")
            or previous_outputs.get("storyBreakdownArtifactRef")
            or previous_outputs.get("story_breakdown_artifact_ref")
            or previous_story_output.get("storyBreakdownArtifactRef")
            or previous_story_output.get("story_breakdown_artifact_ref")
        )
        if artifact_ref:
            try:
                if artifact_reader is None:
                    raise ValueError(
                        "storyBreakdownArtifactRef was provided, but this worker "
                        "has no artifact reader configured."
                    )
                artifact_payload = artifact_reader(artifact_ref)
                if inspect.isawaitable(artifact_payload):
                    artifact_payload = await artifact_payload  # type: ignore[assignment]
                parsed_payload = _parse_story_breakdown_payload(artifact_payload)
                _require_unambiguous_breakdown_source(parsed_payload)
                breakdown_source_path = _breakdown_source_path(parsed_payload)
                breakdown_source_document_class = _breakdown_source_document_class(
                    parsed_payload
                )
                artifact_payload_failure_reason = _story_breakdown_failure_reason(
                    parsed_payload
                )
                stories = _coerce_story_payload(parsed_payload)
                artifact_ref_was_read = True
                artifact_payload_had_explicit_empty_stories = (
                    _has_explicit_empty_story_list(parsed_payload)
                )
            except Exception as exc:
                if fallback_for_missing_stories:
                    return _fallback_result(
                        reason=(
                            "Unable to read story breakdown artifact for Jira "
                            f"output: {exc}"
                        ),
                        inputs=inputs,
                        dependency_mode=dependency_mode,
                    )
                raise
    if (
        not stories
        and artifact_ref_was_read
        and artifact_payload_failure_reason
    ):
        if fallback_for_missing_stories:
            return _fallback_result(
                reason=artifact_payload_failure_reason,
                inputs=inputs,
                dependency_mode=dependency_mode,
            )
        raise ValueError(artifact_payload_failure_reason)
    if (
        not stories
        and artifact_ref_was_read
        and artifact_payload_had_explicit_empty_stories
    ):
        return _jira_noop_result(
            original_story_count=0,
            dependency_mode=dependency_mode,
            story_breakdown_artifact_ref=artifact_ref,
            story_breakdown_path=_string(
                inputs.get("storyBreakdownPath")
                or story_output.get("storyBreakdownPath")
                or previous_outputs.get("storyBreakdownPath")
                or previous_story_output.get("storyBreakdownPath")
            ),
        )
    if not stories:
        repo = _string(inputs.get("repository") or inputs.get("repo"))
        ref = _string(
            inputs.get("targetBranch")
            or inputs.get("branch")
            or inputs.get("startingBranch")
        )
        path = _string(
            inputs.get("storyBreakdownPath")
            or story_output.get("storyBreakdownPath")
            or previous_outputs.get("storyBreakdownPath")
            or previous_story_output.get("storyBreakdownPath")
        )
        if repo and ref and path:
            if (
                story_output_mode == "jira"
                and _artifact_handoff_required(story_output)
            ):
                reason = _missing_artifact_handoff_reason(
                    path=path,
                    repo=repo,
                    ref=ref,
                )
                if fallback_for_missing_stories:
                    return _fallback_result(
                        reason=reason,
                        inputs=inputs,
                        dependency_mode=dependency_mode,
                    )
                raise ValueError(reason)
            unpublished_reason = _unpublished_handoff_reason(
                previous_outputs=previous_outputs,
                ref=ref,
            )
            if unpublished_reason:
                raise ValueError(unpublished_reason)
            try:
                fetched = story_fetcher(repo, ref, path)
                if inspect.isawaitable(fetched):
                    fetched = await fetched  # type: ignore[assignment]
                fetched_payload = _parse_story_breakdown_payload(fetched)
                _require_unambiguous_breakdown_source(fetched_payload)
                breakdown_source_path = _breakdown_source_path(fetched_payload)
                breakdown_source_document_class = _breakdown_source_document_class(
                    fetched_payload
                )
                stories = _coerce_story_payload(fetched_payload)
            except Exception as exc:
                reason = _repo_handoff_read_failure_reason(
                    repo=repo,
                    ref=ref,
                    path=path,
                    error=exc,
                )
                if fallback_for_missing_stories:
                    return _fallback_result(
                        reason=reason,
                        inputs=inputs,
                        dependency_mode=dependency_mode,
                    )
                raise ValueError(reason) from exc

    if not stories:
        if fallback_for_missing_stories:
            return _fallback_result(
                reason="No stories were available for Jira issue creation.",
                inputs=inputs,
                dependency_mode=dependency_mode,
            )
        raise ValueError("No stories were available for Jira issue creation.")

    original_story_count = len(stories)
    (
        stories,
        skipped_stories,
        blocked_stories,
        partial_stories_adjusted,
    ) = _reconcile_stories_for_issue_creation(stories)
    if not stories:
        return _jira_noop_result(
            original_story_count=original_story_count,
            dependency_mode=dependency_mode,
            skipped_stories=skipped_stories,
            blocked_stories=blocked_stories,
            partial_stories_adjusted=partial_stories_adjusted,
        )

    eligible_stories = list(stories)
    prior_issue_receipts = _issue_mappings_from_inputs(inputs, context=_context)
    resumed_issue_mappings: list[dict[str, Any]] = []
    if prior_issue_receipts:
        pending_stories, resumed_issue_mappings = _filter_pending_stories_by_receipts(
            eligible_stories, prior_issue_receipts
        )
        stories = pending_stories

    if not project_key:
        reason = (
            "Jira projectKey and issueTypeId are required."
            if not (issue_type_id or issue_type_name)
            else "Jira projectKey is required."
        )
        if fallback_on_failure:
            return _fallback_result(
                reason=reason,
                inputs=inputs,
                story_count=len(stories),
                dependency_mode=dependency_mode,
            )
        raise ValueError(reason)

    requires_source_reference = _requires_story_source_reference(
        inputs=inputs,
        story_output=story_output,
        fallback_path=breakdown_source_path,
    )
    if requires_source_reference:
        missing_source_ids = _missing_source_reference_story_ids(
            stories,
            fallback_path=breakdown_source_path,
        )
        if missing_source_ids:
            reason = (
                "Jira story creation requires sourceReference.path or breakdown "
                "source.referencePath for every story. Missing: "
                + ", ".join(missing_source_ids)
            )
            if fallback_on_failure:
                return _fallback_result(
                    reason=reason,
                    inputs=inputs,
                    story_count=len(stories),
                    dependency_mode=dependency_mode,
                )
            raise ValueError(reason)
    missing_claim_ids = (
        _missing_source_claim_story_ids(
            stories,
            fallback_path=breakdown_source_path,
            source_document_class=breakdown_source_document_class,
        )
        if requires_source_reference
        else []
    )
    if missing_claim_ids:
        reason = (
            "Jira story creation requires sourceReference.claimIds for every "
            "canonical declarative story with sourceReference.path or breakdown "
            "source.referencePath. Missing: "
            + ", ".join(missing_claim_ids)
        )
        if fallback_on_failure:
            return _fallback_result(
                reason=reason,
                inputs=inputs,
                story_count=len(stories),
                dependency_mode=dependency_mode,
            )
        raise ValueError(reason)

    service = jira_service_factory()
    try:
        issue_type_id = await _resolve_issue_type_id(
            service=service,
            project_key=project_key,
            issue_type_id=issue_type_id,
            issue_type_name=issue_type_name,
        )
    except Exception as exc:
        if fallback_on_failure:
            return _fallback_result(
                reason=f"Unable to resolve Jira issue type: {exc}",
                inputs=inputs,
                story_count=len(stories),
                dependency_mode=dependency_mode,
            )
        raise
    if not issue_type_id:
        reason = (
            "Jira issueTypeId is required or issueTypeName must resolve to a "
            "creatable issue type."
        )
        if fallback_on_failure:
            return _fallback_result(
                reason=reason,
                inputs=inputs,
                story_count=len(stories),
                dependency_mode=dependency_mode,
            )
        raise ValueError(reason)

    is_subtask_issue_type = _is_subtask_issue_type_name(issue_type_name)
    source_issue_key = _source_issue_key(
        inputs=inputs,
        traceability=jira_payload,
    )
    source_parent_issue_key = source_issue_key if is_subtask_issue_type else ""
    explicit_parent_issue_key = _parent_issue_key(
        story={},
        jira_payload=jira_payload,
        inputs=inputs,
    )
    has_all_story_parent_issue_keys = all(
        _parent_issue_key(story=story, jira_payload={}, inputs={})
        for story in stories
    )
    if (
        is_subtask_issue_type
        and not source_parent_issue_key
        and not explicit_parent_issue_key
        and not has_all_story_parent_issue_keys
    ):
        reason = (
            "Jira issueTypeName 'Sub-task' requires sourceIssueKey or "
            "parentIssueKey for every story so created issues can be attached "
            "to a parent issue."
        )
        if fallback_on_failure:
            return _fallback_result(
                reason=reason,
                inputs=inputs,
                story_count=len(stories),
                dependency_mode=dependency_mode,
            )
        raise ValueError(reason)

    created: list[dict[str, Any]] = []
    issue_mappings: list[dict[str, Any]] = []
    marker_label = _workflow_marker_label(inputs=inputs, context=_context)
    try:
        for index, story in enumerate(stories, start=1):
            summary = _story_summary(story, index=index)
            existing_issue = await _find_existing_issue_for_story(
                service=service,
                project_key=project_key,
                marker_label=marker_label,
                summary=summary,
            )
            if existing_issue:
                created.append(existing_issue)
                issue_mappings.append(
                    _issue_mapping(
                        story=story,
                        issue=existing_issue,
                        index=index,
                        summary=summary,
                        fallback_source_path=breakdown_source_path,
                    )
                )
                continue

            fields = _merge_fields(
                story=story,
                jira_payload=jira_payload,
                marker_label=marker_label,
            )
            description = _truncate_jira_description(
                _story_description_with_source(
                    story,
                    fallback_source_path=breakdown_source_path,
                )
            )
            parent_issue_key = _parent_issue_key(
                story=story,
                jira_payload=jira_payload,
                inputs=inputs,
            ) or source_parent_issue_key
            if parent_issue_key:
                request = CreateSubtaskRequest(
                    projectKey=project_key,
                    issueTypeId=issue_type_id,
                    summary=summary,
                    description=description,
                    parentIssueKey=parent_issue_key,
                    fields=fields,
                )
                result = await service.create_subtask(request)
            else:
                request = CreateIssueRequest(
                    projectKey=project_key,
                    issueTypeId=issue_type_id,
                    summary=summary,
                    description=description,
                    fields=fields,
                )
                result = await service.create_issue(request)
            issue_result = dict(result)
            created.append(issue_result)
            issue_mappings.append(
                _issue_mapping(
                    story=story,
                    issue=issue_result,
                    index=index,
                    summary=summary,
                    fallback_source_path=breakdown_source_path,
                )
            )
    except Exception as exc:
        partial_mappings, partial_created = _ordered_partial_mappings(
            eligible_stories=eligible_stories,
            resumed_mappings=resumed_issue_mappings,
            new_mappings=issue_mappings,
            new_created=created,
        )
        if fallback_on_failure:
            return _fallback_result(
                reason=f"Jira issue creation failed: {exc}",
                inputs=inputs,
                story_count=len(stories),
                created=partial_created or created,
                issue_mappings=partial_mappings or issue_mappings,
                dependency_mode=dependency_mode,
            )
        if partial_mappings:
            setattr(exc, "partial_issue_mappings", partial_mappings)
            setattr(exc, "partial_created_issues", partial_created or created)
        raise

    if resumed_issue_mappings:
        _resumed_by_id = {
            _string(item.get("storyId") or item.get("story_id")): dict(item)
            for item in resumed_issue_mappings
            if _string(item.get("storyId") or item.get("story_id"))
        }
        _new_by_id = {
            _string(item.get("storyId") or item.get("story_id")): item
            for item in issue_mappings
            if _string(item.get("storyId") or item.get("story_id"))
        }
        _created_by_id: dict[str, dict[str, Any]] = {}
        for _mapping_item, _created_item in zip(issue_mappings, created):
            _sid = _string(_mapping_item.get("storyId") or _mapping_item.get("story_id"))
            if _sid and _sid not in _created_by_id:
                _created_by_id[_sid] = _created_item
        _combined_mappings: list[dict[str, Any]] = []
        _combined_created: list[dict[str, Any]] = []
        for _eligible_index, _eligible_story in enumerate(eligible_stories, start=1):
            _eligible_id = _story_id(_eligible_story, index=_eligible_index)
            if _eligible_id in _resumed_by_id:
                _combined_mappings.append(_resumed_by_id[_eligible_id])
                _combined_created.append(dict(_resumed_by_id[_eligible_id]))
            elif _eligible_id in _new_by_id:
                _combined_mappings.append(_new_by_id[_eligible_id])
                _combined_created.append(
                    _created_by_id.get(_eligible_id, _new_by_id[_eligible_id])
                )
        issue_mappings = _combined_mappings
        created = _combined_created

    link_results, dependency_chain_complete = await _create_dependency_links(
        service=service,
        dependency_mode=dependency_mode,
        issue_mappings=issue_mappings,
    )
    link_count = sum(
        1 for item in link_results if item.get("status") in {"created", "existing"}
    )
    partial = bool(blocked_stories) or any(
        item.get("status") == "failed" for item in link_results
    )
    story_status = "jira_partial" if partial else "jira_created"

    return ToolResult(
        status="COMPLETED",
        outputs={
            "storyOutput": {
                "mode": "jira",
                "status": story_status,
                "storyCount": original_story_count,
                "eligibleStoryCount": len(eligible_stories),
                "createdCount": len(created),
                "dependencyMode": dependency_mode,
                "skippedStories": skipped_stories,
                "blockedStories": blocked_stories,
                "partialStoriesAdjusted": partial_stories_adjusted,
            },
            "jira": {
                "createdCount": len(created),
                "createdIssues": created,
                "dependencyMode": dependency_mode,
                "issueMappings": issue_mappings,
                "linkResults": link_results,
                "linkCount": link_count,
                "dependencyChainComplete": dependency_chain_complete,
                "skippedStories": skipped_stories,
                "blockedStories": blocked_stories,
                "partialStoriesAdjusted": partial_stories_adjusted,
                **({"partial": True} if partial else {}),
            },
        },
    )

def _github_story_output_payload(
    inputs: Mapping[str, Any],
) -> dict[str, Any]:
    return _mapping(inputs.get("github") or inputs.get("storyOutput") or inputs.get("story_output"))


def _github_repository_from_inputs(inputs: Mapping[str, Any]) -> str:
    github_payload = _github_story_output_payload(inputs)
    return _string(
        inputs.get("repository")
        or inputs.get("repo")
        or github_payload.get("repository")
        or github_payload.get("repo")
    )


def _github_labels(
    *,
    story: Mapping[str, Any],
    github_payload: Mapping[str, Any],
) -> list[str]:
    labels: list[str] = []
    for source in (github_payload, story):
        for item in _list(source.get("labels")):
            label = _string(item.get("name") if isinstance(item, Mapping) else item)
            if label:
                labels.append(label)
    return list(dict.fromkeys(labels))


def _github_issue_mapping(
    *,
    story: Mapping[str, Any],
    issue: Mapping[str, Any],
    repository: str,
    index: int,
    summary: str,
    fallback_source_path: str,
) -> dict[str, Any]:
    reference = _story_source_reference(story, fallback_path=fallback_source_path)
    number = _string(
        issue.get("number")
        or issue.get("issueNumber")
        or issue.get("issue_number")
        or issue.get("externalKey")
        or issue.get("external_key")
    )
    url = _string(
        issue.get("html_url")
        or issue.get("issueUrl")
        or issue.get("issue_url")
        or issue.get("externalUrl")
        or issue.get("external_url")
        or issue.get("url")
    )
    mapping = {
        "storyId": _story_id(story, index=index),
        "storyIndex": index,
        "summary": summary,
        "repository": repository,
        "issueNumber": number,
        "issueUrl": url,
        "sourceDesignPath": _string(reference.get("path")),
        "sourceTitle": _string(reference.get("title")),
        "sourceClaimIds": _story_source_claim_ids(reference),
        "sourceSections": [
            _string(item) for item in _list(reference.get("sections")) if _string(item)
        ],
        "sourceIssueKey": _string(
            reference.get("sourceIssueKey") or reference.get("source_issue_key")
        ),
    }
    coverage_ids = [
        _string(item)
        for item in _list(reference.get("coverageIds") or reference.get("coverage_ids"))
        if _string(item)
    ]
    if coverage_ids:
        mapping["coverageIds"] = coverage_ids
    return mapping


def _github_noop_result(
    *,
    original_story_count: int,
    skipped_stories: Sequence[Mapping[str, Any]] = (),
    blocked_stories: Sequence[Mapping[str, Any]] = (),
    partial_stories_adjusted: Sequence[Mapping[str, Any]] = (),
    story_breakdown_artifact_ref: str = "",
    story_breakdown_path: str = "",
) -> ToolResult:
    story_output: dict[str, Any] = {
        "mode": "github",
        "status": "github_noop",
        "storyCount": original_story_count,
        "eligibleStoryCount": 0,
        "createdCount": 0,
        "dependencyMode": "none",
        "dependencyCount": 0,
        "skippedStories": [dict(story) for story in skipped_stories],
        "blockedStories": [dict(story) for story in blocked_stories],
        "partialStoriesAdjusted": [dict(story) for story in partial_stories_adjusted],
    }
    if story_breakdown_artifact_ref:
        story_output["storyBreakdownArtifactRef"] = story_breakdown_artifact_ref
    if story_breakdown_path:
        story_output["storyBreakdownPath"] = story_breakdown_path
    return ToolResult(
        status="COMPLETED",
        outputs={
            "storyOutput": story_output,
            "github": {
                "createdCount": 0,
                "createdIssues": [],
                "dependencyMode": "none",
                "dependencyCount": 0,
                "issueMappings": [],
                "skippedStories": story_output["skippedStories"],
                "blockedStories": story_output["blockedStories"],
                "partialStoriesAdjusted": story_output["partialStoriesAdjusted"],
            },
        },
    )


async def create_github_issues_from_stories(
    inputs: Mapping[str, Any],
    _context: Mapping[str, Any] | None = None,
    *,
    github_service_factory: Callable[[], GitHubService] = GitHubService,
    story_fetcher: StoryFetcher = _default_github_story_fetcher,
    artifact_reader: ArtifactReader | None = None,
) -> ToolResult:
    """Create one GitHub issue per reconciled story candidate."""

    previous_outputs = _mapping(
        (_context or {}).get("previousOutputs")
        or (_context or {}).get("previous_outputs")
        or inputs.get("previousOutputs")
        or inputs.get("previous_outputs")
    )
    story_output = _mapping(inputs.get("storyOutput") or inputs.get("story_output"))
    previous_story_output = _mapping(
        previous_outputs.get("storyOutput") or previous_outputs.get("story_output")
    )
    github_payload = _mapping(story_output.get("github") or inputs.get("github"))
    repository = _github_repository_from_inputs(
        {**dict(inputs), "github": {**github_payload, **_mapping(inputs.get("github"))}}
    )
    if not repository:
        raise ValueError("repository is required for GitHub story issue creation.")

    dependency_mode = _string(
        github_payload.get("dependencyMode")
        or github_payload.get("dependency_mode")
        or story_output.get("dependencyMode")
        or story_output.get("dependency_mode")
        or inputs.get("dependencyMode")
        or inputs.get("dependency_mode")
        or "none"
    ).lower()
    if dependency_mode != "none":
        raise ValueError(
            "GitHub story issue creation supports dependencyMode 'none' only; "
            "GitHub issue dependencies are not claimed without a trusted API result."
        )

    raw_story_payload = (
        inputs.get("stories")
        or inputs.get("storyBreakdown")
        or inputs.get("story_breakdown")
        or inputs.get("storyBreakdownJson")
        or previous_outputs.get("stories")
        or previous_outputs.get("storyBreakdown")
        or previous_outputs.get("story_breakdown")
        or previous_outputs.get("storyBreakdownJson")
        or previous_story_output.get("stories")
        or previous_story_output.get("storyBreakdown")
        or previous_story_output.get("story_breakdown")
        or previous_story_output.get("storyBreakdownJson")
    )
    parsed_story_payload = _parse_story_breakdown_payload(raw_story_payload)
    _require_unambiguous_breakdown_source(parsed_story_payload)
    breakdown_source_path = _breakdown_source_path(parsed_story_payload)
    breakdown_source_document_class = _breakdown_source_document_class(
        parsed_story_payload
    )
    stories = _coerce_story_payload(parsed_story_payload)
    artifact_ref_was_read = False
    artifact_payload_had_explicit_empty_stories = False
    artifact_payload_failure_reason = ""
    artifact_ref = ""
    if not stories:
        artifact_ref = _string(
            inputs.get("storyBreakdownArtifactRef")
            or inputs.get("story_breakdown_artifact_ref")
            or story_output.get("storyBreakdownArtifactRef")
            or story_output.get("story_breakdown_artifact_ref")
            or previous_outputs.get("storyBreakdownArtifactRef")
            or previous_outputs.get("story_breakdown_artifact_ref")
            or previous_story_output.get("storyBreakdownArtifactRef")
            or previous_story_output.get("story_breakdown_artifact_ref")
        )
        if artifact_ref:
            if artifact_reader is None:
                raise ValueError(
                    "storyBreakdownArtifactRef was provided, but this worker "
                    "has no artifact reader configured."
                )
            artifact_payload = artifact_reader(artifact_ref)
            if inspect.isawaitable(artifact_payload):
                artifact_payload = await artifact_payload  # type: ignore[assignment]
            parsed_payload = _parse_story_breakdown_payload(artifact_payload)
            _require_unambiguous_breakdown_source(parsed_payload)
            breakdown_source_path = _breakdown_source_path(parsed_payload)
            breakdown_source_document_class = _breakdown_source_document_class(
                parsed_payload
            )
            artifact_payload_failure_reason = _story_breakdown_failure_reason(
                parsed_payload
            )
            stories = _coerce_story_payload(parsed_payload)
            artifact_ref_was_read = True
            artifact_payload_had_explicit_empty_stories = (
                _has_explicit_empty_story_list(parsed_payload)
            )
    if not stories and artifact_ref_was_read and artifact_payload_failure_reason:
        raise ValueError(artifact_payload_failure_reason)
    if (
        not stories
        and artifact_ref_was_read
        and artifact_payload_had_explicit_empty_stories
    ):
        return _github_noop_result(
            original_story_count=0,
            story_breakdown_artifact_ref=artifact_ref,
            story_breakdown_path=_string(
                inputs.get("storyBreakdownPath")
                or story_output.get("storyBreakdownPath")
                or previous_outputs.get("storyBreakdownPath")
                or previous_story_output.get("storyBreakdownPath")
            ),
        )
    if not stories:
        repo = _string(inputs.get("repository") or inputs.get("repo"))
        ref = _string(
            inputs.get("targetBranch")
            or inputs.get("branch")
            or inputs.get("startingBranch")
        )
        path = _string(
            inputs.get("storyBreakdownPath")
            or story_output.get("storyBreakdownPath")
            or previous_outputs.get("storyBreakdownPath")
            or previous_story_output.get("storyBreakdownPath")
        )
        if repo and ref and path:
            fetched = story_fetcher(repo, ref, path)
            if inspect.isawaitable(fetched):
                fetched = await fetched  # type: ignore[assignment]
            fetched_payload = _parse_story_breakdown_payload(fetched)
            _require_unambiguous_breakdown_source(fetched_payload)
            breakdown_source_path = _breakdown_source_path(fetched_payload)
            breakdown_source_document_class = _breakdown_source_document_class(
                fetched_payload
            )
            stories = _coerce_story_payload(fetched_payload)
    if not stories:
        raise ValueError("No stories were available for GitHub issue creation.")

    original_story_count = len(stories)
    (
        stories,
        skipped_stories,
        blocked_stories,
        partial_stories_adjusted,
    ) = _reconcile_stories_for_issue_creation(stories)
    if not stories:
        return _github_noop_result(
            original_story_count=original_story_count,
            skipped_stories=skipped_stories,
            blocked_stories=blocked_stories,
            partial_stories_adjusted=partial_stories_adjusted,
        )

    eligible_stories = list(stories)
    prior_issue_receipts = _github_issue_mappings_from_inputs(inputs, context=_context)
    resumed_issue_mappings: list[dict[str, Any]] = []
    if prior_issue_receipts:
        pending_stories, resumed_issue_mappings = _filter_pending_stories_by_receipts(
            eligible_stories, prior_issue_receipts
        )
        stories = pending_stories

    missing_claim_ids = _missing_source_claim_story_ids(
        stories,
        fallback_path=breakdown_source_path,
        source_document_class=breakdown_source_document_class,
    )
    if missing_claim_ids:
        raise ValueError(
            "GitHub story creation requires sourceReference.claimIds for every "
            "canonical declarative story with sourceReference.path or breakdown "
            "source.referencePath. Missing: "
            + ", ".join(missing_claim_ids)
        )

    service = github_service_factory()
    created: list[dict[str, Any]] = []
    issue_mappings: list[dict[str, Any]] = []
    try:
        for index, story in enumerate(stories, start=1):
            summary = _story_summary(story, index=index)
            result = await service.create_issue(
                repo=repository,
                title=summary,
                body=_story_description_with_source(
                    story,
                    fallback_source_path=breakdown_source_path,
                ),
                labels=_github_labels(
                    story=story,
                    github_payload=github_payload,
                ),
                github_token=None,
            )
            issue_result = (
                result.model_dump(by_alias=True)
                if hasattr(result, "model_dump")
                else dict(result)
            )
            if not bool(issue_result.get("created")):
                raise ValueError(
                    _string(issue_result.get("summary"))
                    or "GitHub issue creation failed."
                )
            created.append(issue_result)
            issue_mappings.append(
                _github_issue_mapping(
                    story=story,
                    issue=issue_result,
                    repository=repository,
                    index=index,
                    summary=summary,
                    fallback_source_path=breakdown_source_path,
                )
            )
    except Exception as exc:
        partial_mappings, partial_created = _ordered_partial_mappings(
            eligible_stories=eligible_stories,
            resumed_mappings=resumed_issue_mappings,
            new_mappings=issue_mappings,
            new_created=created,
        )
        if partial_mappings:
            setattr(exc, "partial_issue_mappings", partial_mappings)
            setattr(exc, "partial_created_issues", partial_created or created)
        raise

    if resumed_issue_mappings:
        _resumed_by_id = {
            _string(item.get("storyId") or item.get("story_id")): dict(item)
            for item in resumed_issue_mappings
            if _string(item.get("storyId") or item.get("story_id"))
        }
        _new_by_id = {
            _string(item.get("storyId") or item.get("story_id")): item
            for item in issue_mappings
            if _string(item.get("storyId") or item.get("story_id"))
        }
        _created_by_id: dict[str, dict[str, Any]] = {}
        for _mapping_item, _created_item in zip(issue_mappings, created):
            _sid = _string(_mapping_item.get("storyId") or _mapping_item.get("story_id"))
            if _sid and _sid not in _created_by_id:
                _created_by_id[_sid] = _created_item
        _combined_mappings: list[dict[str, Any]] = []
        _combined_created: list[dict[str, Any]] = []
        for _eligible_index, _eligible_story in enumerate(eligible_stories, start=1):
            _eligible_id = _story_id(_eligible_story, index=_eligible_index)
            if _eligible_id in _resumed_by_id:
                _combined_mappings.append(_resumed_by_id[_eligible_id])
                _combined_created.append(dict(_resumed_by_id[_eligible_id]))
            elif _eligible_id in _new_by_id:
                _combined_mappings.append(_new_by_id[_eligible_id])
                _combined_created.append(
                    _created_by_id.get(_eligible_id, _new_by_id[_eligible_id])
                )
        issue_mappings = _combined_mappings
        created = _combined_created

    partial = bool(blocked_stories)
    story_status = "github_partial" if partial else "github_created"
    return ToolResult(
        status="COMPLETED",
        outputs={
            "storyOutput": {
                "mode": "github",
                "status": story_status,
                "storyCount": original_story_count,
                "eligibleStoryCount": len(eligible_stories),
                "createdCount": len(created),
                "dependencyMode": "none",
                "dependencyCount": 0,
                "skippedStories": skipped_stories,
                "blockedStories": blocked_stories,
                "partialStoriesAdjusted": partial_stories_adjusted,
            },
            "github": {
                "repository": repository,
                "createdCount": len(created),
                "createdIssues": created,
                "dependencyMode": "none",
                "dependencyCount": 0,
                "issueMappings": issue_mappings,
                "skippedStories": skipped_stories,
                "blockedStories": blocked_stories,
                "partialStoriesAdjusted": partial_stories_adjusted,
                **({"partial": True} if partial else {}),
            },
        },
    )


def _blocker_preflight_target_issue_key(inputs: Mapping[str, Any]) -> str:
    nested = _mapping(
        inputs.get("blockerPreflight")
        or inputs.get("blocker_preflight")
        or inputs.get("jira")
    )
    return _string(
        inputs.get("targetIssueKey")
        or inputs.get("target_issue_key")
        or inputs.get("issueKey")
        or inputs.get("issue_key")
        or inputs.get("jiraIssueKey")
        or inputs.get("jira_issue_key")
        or nested.get("targetIssueKey")
        or nested.get("target_issue_key")
        or nested.get("issueKey")
        or nested.get("issue_key")
    ).upper()

def _blocker_preflight_link_type(inputs: Mapping[str, Any]) -> str:
    nested = _mapping(
        inputs.get("blockerPreflight")
        or inputs.get("blocker_preflight")
        or inputs.get("jira")
    )
    return _string(
        inputs.get("linkType")
        or inputs.get("link_type")
        or nested.get("linkType")
        or nested.get("link_type")
        or "Blocks"
    )

def _blocked_summary(
    *,
    target_issue_key: str,
    unresolved: Sequence[Mapping[str, Any]],
) -> str:
    if not unresolved:
        return (
            f"Could not determine Jira blockers for {target_issue_key} from "
            "trusted Jira data."
        )
    formatted = []
    for item in unresolved:
        issue_key = _string(item.get("issueKey"))
        status = _string(item.get("status")) or "unknown"
        formatted.append(f"{issue_key} ({status})" if issue_key else status)
    joined = ", ".join(formatted)
    return f"{target_issue_key} is blocked by unresolved Jira issue(s): {joined}."

async def check_jira_blockers(
    inputs: Mapping[str, Any],
    _context: Mapping[str, Any] | None = None,
    *,
    jira_service_factory: JiraServiceFactory = JiraToolService,
) -> ToolResult:
    """Deterministically stop Jira issue work only for true inbound blockers."""

    target_issue_key = _blocker_preflight_target_issue_key(inputs)
    link_type = _blocker_preflight_link_type(inputs)
    if not target_issue_key:
        raise ValueError("targetIssueKey is required for Jira blocker preflight.")

    assessment_verdict, _ = await _resolve_jira_assessment_verdict(inputs, _context)
    assessment_ref = _assessment_artifact_ref(inputs, _context)
    assessment_output: dict[str, Any] = {}
    if assessment_verdict:
        assessment_output["assessmentVerdict"] = assessment_verdict
    # Carry the durable ref forward so the next step (In Progress transition)
    # can resolve the verdict by ref even though this step sits between it and
    # the assessment agent step.
    if assessment_ref:
        assessment_output["assessmentArtifactRef"] = assessment_ref

    service = jira_service_factory()
    try:
        target_issue = await service.get_issue(
            GetIssueRequest(
                issueKey=target_issue_key,
                fields=["status", "issuelinks"],
            )
        )
    except Exception as exc:
        code = _string(getattr(exc, "code", "")) or exc.__class__.__name__
        summary = (
            f"Could not determine Jira blockers for {target_issue_key} through "
            f"trusted Jira data ({code})."
        )
        return ToolResult(
            status="COMPLETED",
            outputs={
                "targetIssueKey": target_issue_key,
                "decision": "blocked",
                "blockingIssues": [],
                "summary": summary,
                **assessment_output,
            },
        )

    target_mapping = _mapping(target_issue)
    blockers: list[dict[str, Any]] = []
    for link in _issue_links(target_mapping):
        blocker_issue = _blocking_issue_from_link(
            link,
            target_issue_key=target_issue_key,
            link_type_name=link_type,
        )
        if blocker_issue is None:
            continue
        blocker_key = _issue_key(blocker_issue)
        if not blocker_key:
            blockers.append(
                {
                    "issueKey": "",
                    "status": "unknown",
                    "statusKnown": False,
                    "linkType": link_type,
                    "relationship": "blocks",
                }
            )
            continue
        if not _status_name(blocker_issue):
            try:
                fetched = await service.get_issue(
                    GetIssueRequest(issueKey=blocker_key, fields=["status"])
                )
                if isinstance(fetched, Mapping):
                    blocker_issue = dict(fetched)
            except Exception:
                blocker_issue = {"key": blocker_key}
        status = _status_name(blocker_issue)
        blockers.append(
            {
                "issueKey": blocker_key,
                "status": status or "unknown",
                "statusKnown": bool(status),
                "linkType": link_type,
                "relationship": "blocks",
                "done": _status_is_done(blocker_issue),
            }
        )

    unresolved = [
        item
        for item in blockers
        if not bool(item.get("statusKnown")) or not bool(item.get("done"))
    ]
    if unresolved:
        return ToolResult(
            status="COMPLETED",
            outputs={
                "targetIssueKey": target_issue_key,
                "decision": "blocked",
                "blockingIssues": unresolved,
                "resolvedBlockingIssues": [
                    item for item in blockers if bool(item.get("done"))
                ],
                "summary": _blocked_summary(
                    target_issue_key=target_issue_key,
                    unresolved=unresolved,
                ),
                **assessment_output,
            },
        )

    summary = (
        f"{target_issue_key} has no Jira blocker links."
        if not blockers
        else f"All Jira blockers for {target_issue_key} are Done."
    )
    return ToolResult(
        status="COMPLETED",
        outputs={
            "targetIssueKey": target_issue_key,
            "decision": "continue",
            "blockingIssues": [],
            "resolvedBlockingIssues": blockers,
            "summary": summary,
            **assessment_output,
        },
    )

def _load_preset_brief_issue_key(inputs: Mapping[str, Any]) -> str:
    nested = _mapping(inputs.get("jira") or inputs.get("issue"))
    return _string(
        inputs.get("issueKey")
        or inputs.get("issue_key")
        or inputs.get("jiraIssueKey")
        or inputs.get("jira_issue_key")
        or nested.get("issueKey")
        or nested.get("issue_key")
        or nested.get("key")
    ).upper()


def _source_resolution_root(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> Path | None:
    context_mapping = _mapping(context)
    root = _string(
        inputs.get("repositoryRoot")
        or inputs.get("repository_root")
        or inputs.get("repoRoot")
        or inputs.get("repo_root")
        or context_mapping.get("repositoryRoot")
        or context_mapping.get("repository_root")
        or context_mapping.get("repoRoot")
        or context_mapping.get("repo_root")
        or context_mapping.get("workspacePath")
        or context_mapping.get("workspace_path")
    )
    return Path(root) if root else None


def _normalize_source_document_path(value: object) -> str:
    candidate = _string(value).strip()
    if not candidate:
        return ""
    candidate = candidate.replace("\\", "/")
    candidate = candidate.strip("`'\"<>()[]{}")
    candidate = candidate.rstrip(".,;:!?")
    while candidate.startswith("./"):
        candidate = candidate[2:]

    path = PurePosixPath(candidate)
    if path.is_absolute() or not path.parts:
        return ""
    if any(part in {"", ".", ".."} for part in path.parts):
        return ""
    normalized = path.as_posix()
    if normalized == "AGENTS.md":
        return normalized
    if normalized.startswith("docs/") and normalized.endswith(".md"):
        return normalized
    return ""


def _source_document_path_exists(
    repo_root: Path | None,
    source_path: str,
) -> bool | None:
    if repo_root is None:
        return None
    if not source_path:
        return False
    try:
        path = repo_root.joinpath(*PurePosixPath(source_path).parts)
        return path.is_file()
    except (OSError, ValueError):
        return False


def _source_path_candidates(
    *,
    texts: Sequence[tuple[str, str]],
    repo_root: Path | None,
) -> list[dict[str, Any]]:
    candidates: dict[str, dict[str, Any]] = {}
    for source_field, text in texts:
        if not text:
            continue
        for match in _SOURCE_DOCUMENT_PATH_RE.finditer(text):
            source_path = _normalize_source_document_path(match.group("path"))
            if not source_path:
                continue
            candidate = candidates.setdefault(
                source_path,
                {
                    "path": source_path,
                    "sourceField": source_field,
                    "sourceFields": [],
                    "exists": _source_document_path_exists(repo_root, source_path),
                },
            )
            source_fields = candidate["sourceFields"]
            if source_field not in source_fields:
                source_fields.append(source_field)
    return list(candidates.values())


def _resolve_source_design_path_from_issue(
    *,
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
    summary: str,
    description_text: str,
    acceptance_text: str,
    preset_brief: str,
) -> dict[str, Any]:
    repo_root = _source_resolution_root(inputs, context)
    explicit_path = _normalize_source_document_path(
        inputs.get("sourceDesignPath")
        or inputs.get("source_design_path")
        or inputs.get("declarativeDocumentPath")
        or inputs.get("declarative_document_path")
    )
    if explicit_path:
        exists = _source_document_path_exists(repo_root, explicit_path)
        resolved = exists is not False
        return {
            "status": "resolved" if resolved else "invalid_explicit_path",
            "selectedPath": explicit_path if resolved else "",
            "candidatePaths": [
                {
                    "path": explicit_path,
                    "sourceField": "input.source_design_path",
                    "sourceFields": ["input.source_design_path"],
                    "exists": exists,
                }
            ],
            "reason": (
                "explicit source_design_path exists in the repository checkout"
                if exists is True
                else (
                    "explicit source_design_path selected without repository-root "
                    "validation"
                    if exists is None
                    else "explicit source_design_path was not found in the repository checkout"
                )
            ),
        }

    candidate_paths = _source_path_candidates(
        texts=(
            ("jira.summary", summary),
            ("jira.description", description_text),
            ("jira.acceptanceCriteria", acceptance_text),
            ("jira.presetBrief", preset_brief),
        ),
        repo_root=repo_root,
    )
    existing_paths = [item for item in candidate_paths if item["exists"] is True]
    if len(existing_paths) == 1 or (
        repo_root is None and len(candidate_paths) == 1
    ):
        selected = existing_paths[0] if existing_paths else candidate_paths[0]
        return {
            "status": "resolved",
            "selectedPath": selected["path"],
            "candidatePaths": candidate_paths,
            "reason": (
                f"found one existing canonical document path in "
                f"{selected['sourceField']}"
                if selected["exists"] is True
                else (
                    f"found one canonical document path in "
                    f"{selected['sourceField']}; repository-root validation not run"
                )
            ),
        }
    if len(existing_paths) > 1:
        return {
            "status": "ambiguous",
            "selectedPath": "",
            "candidatePaths": candidate_paths,
            "reason": "multiple existing canonical document paths were found",
        }
    if candidate_paths:
        return {
            "status": "invalid_candidates",
            "selectedPath": "",
            "candidatePaths": candidate_paths,
            "reason": (
                "canonical document path candidates were mentioned, but none "
                "exist in the repository checkout"
            ),
        }
    return {
        "status": "not_found",
        "selectedPath": "",
        "candidatePaths": [],
        "reason": "no canonical document path was found in the trusted Jira issue",
    }


async def load_jira_preset_brief(
    inputs: Mapping[str, Any],
    _context: Mapping[str, Any] | None = None,
    *,
    jira_service_factory: JiraServiceFactory = JiraToolService,
) -> ToolResult:
    """Load a compact Jira preset brief through MoonMind's trusted Jira service."""

    issue_key = _load_preset_brief_issue_key(inputs)
    if not issue_key:
        raise ValueError("issueKey is required for Jira preset brief loading.")

    service = jira_service_factory()
    try:
        issue_payload = await service.get_issue(
            GetIssueRequest(issueKey=issue_key, expand=["names"])
        )
    except Exception as exc:
        code = _string(getattr(exc, "code", "")) or exc.__class__.__name__
        return ToolResult(
            status="FAILED",
            outputs={
                "error": (
                    f"Could not load Jira preset brief for {issue_key} through "
                    f"trusted Jira data ({code})."
                ),
                "jiraIssueKey": issue_key,
            },
        )

    issue = _mapping(issue_payload)
    fields = _mapping(issue.get("fields"))
    names = _mapping(issue.get("names"))
    summary = _string(fields.get("summary"))
    description_text = _normalize_jira_text(fields.get("description"))
    acceptance_text = _extract_acceptance_criteria(fields, names)
    if not acceptance_text:
        description_text, acceptance_text = _split_description_acceptance(description_text)
    status = _mapping(fields.get("status"))
    issue_type = _mapping(fields.get("issuetype"))
    assignee = _mapping(fields.get("assignee"))
    resolved_key = _string(issue.get("key")).upper() or issue_key

    preset_parts = [f"{resolved_key}: {summary}".strip()]
    if description_text:
        preset_parts.append(description_text)
    if acceptance_text:
        preset_parts.append(f"Acceptance criteria\n{acceptance_text}")
    preset_brief = "\n\n".join(part for part in preset_parts if part)
    step_parts = [f"Complete Jira issue {resolved_key}: {summary}".strip()]
    if description_text:
        step_parts.append(f"Description\n{description_text}")
    if acceptance_text:
        step_parts.append(f"Acceptance criteria\n{acceptance_text}")
    step_instructions = "\n\n".join(part for part in step_parts if part)
    source_resolution = _resolve_source_design_path_from_issue(
        inputs=inputs,
        context=_context,
        summary=summary,
        description_text=description_text,
        acceptance_text=acceptance_text,
        preset_brief=preset_brief,
    )
    resolved_source_path = _string(source_resolution.get("selectedPath"))
    artifact_path = _first_string(
        inputs.get("artifactPath"),
        inputs.get("artifact_path"),
        inputs.get("briefArtifactPath"),
        inputs.get("brief_artifact_path"),
        "artifacts/jira-implement-brief.json",
    )

    summary_text = f"Loaded Jira preset brief for {resolved_key} from trusted Jira data."
    if resolved_source_path:
        summary_text = (
            f"{summary_text} Resolved source design path {resolved_source_path}."
        )

    outputs: dict[str, Any] = {
        **_normalized_issue_brief(
            provider="jira",
            issue_ref=resolved_key,
            issue_url=_issue_url(issue),
            title=_source_text(fields.get("summary")),
            description=_source_text(fields.get("description")),
            acceptance_criteria=acceptance_text,
            labels=_list(fields.get("labels")),
            preset_brief=preset_brief,
            constraints=_source_text(inputs.get("constraints")),
            unrecovered_fields=[
                normalized
                for native, normalized in (
                    ("summary", "title"),
                    ("description", "description"),
                )
                if native not in fields
            ],
        ),
        "trustedSource": "moonmind.jira.get_issue",
        "jiraIssueKey": resolved_key,
        "jiraPresetBrief": preset_brief,
        "presetBrief": preset_brief,
        "jiraStepInstructions": step_instructions,
        "artifactPath": artifact_path,
        "sourceResolution": source_resolution,
        "jiraIssue": {
            "key": resolved_key,
            "summary": summary,
            "descriptionText": description_text,
            "description": fields.get("description"),
            "acceptanceCriteriaText": acceptance_text,
            "status": _string(status.get("name")),
            "issueType": _string(issue_type.get("name")),
            "assignee": _string(assignee.get("displayName")),
            "url": _issue_url(issue),
        },
        "summary": summary_text,
    }
    if resolved_source_path:
        outputs["resolvedSourceDesignPath"] = resolved_source_path

    return ToolResult(status="COMPLETED", outputs=outputs)


def _jira_update_issue_key(inputs: Mapping[str, Any]) -> str:
    return _load_preset_brief_issue_key(inputs)


def _jira_status_mode(inputs: Mapping[str, Any]) -> str:
    mode = _string(inputs.get("mode")).lower().replace("-", "_").replace(" ", "_")
    if mode:
        return mode
    target = _string(
        inputs.get("targetStatus")
        or inputs.get("target_status")
        or inputs.get("statusName")
        or inputs.get("status_name")
    )
    return target.lower().replace("-", "_").replace(" ", "_") if target else "start"


def _jira_target_status(inputs: Mapping[str, Any]) -> str:
    explicit = _first_string(
        inputs.get("targetStatus"),
        inputs.get("target_status"),
        inputs.get("statusName"),
        inputs.get("status_name"),
    )
    if explicit:
        return explicit
    mode = _jira_status_mode(inputs)
    mapped = {
        "start": "In Progress",
        "in_progress": "In Progress",
        "review": "Review",
        "code_review": "Review",
        "done": "Done",
    }.get(mode)
    if mapped:
        return mapped
    return mode.replace("_", " ").title() if mode else ""


def _jira_status_match_token(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", _string(value).lower())


def _jira_transition_candidate(transition: Mapping[str, Any]) -> dict[str, Any]:
    to_status = _mapping(transition.get("to"))
    category = _mapping(to_status.get("statusCategory") or to_status.get("category"))
    return {
        "transitionId": _string(transition.get("id") or transition.get("transitionId")),
        "transitionName": _string(transition.get("name")),
        "toStatusName": _string(to_status.get("name")),
        "toStatusId": _string(to_status.get("id")),
        "toStatusCategory": _string(category.get("key") or category.get("name")),
    }


def _find_jira_status_transition(
    transitions: Sequence[Any],
    *,
    target_status: str,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    target_token = _jira_status_match_token(target_status)
    candidates: list[dict[str, Any]] = []
    for item in transitions:
        if not isinstance(item, Mapping):
            continue
        candidate = _jira_transition_candidate(item)
        if not candidate["transitionId"]:
            continue
        candidates.append(candidate)
        tokens = {
            _jira_status_match_token(candidate["toStatusName"]),
            _jira_status_match_token(candidate["transitionName"]),
        }
        if target_token and target_token in tokens:
            return candidate, candidates
    return None, candidates


def _jira_current_status_output(issue: Mapping[str, Any]) -> dict[str, Any]:
    status = _status_payload(issue)
    category = _mapping(status.get("statusCategory") or status.get("category"))
    return {
        "name": _string(status.get("name")),
        "id": _string(status.get("id")),
        "category": _string(category.get("key") or category.get("name")),
    }


async def update_jira_issue_status(
    inputs: Mapping[str, Any],
    _context: Mapping[str, Any] | None = None,
    *,
    jira_service_factory: JiraServiceFactory = JiraToolService,
    github_service_factory: Callable[[], GitHubService] = GitHubService,
) -> ToolResult:
    issue_key = _jira_update_issue_key(inputs)
    target_status = _jira_target_status(inputs)
    mode = _jira_status_mode(inputs)
    if not issue_key:
        raise ValueError("issueKey is required for Jira issue status updates.")
    if not target_status:
        raise ValueError("targetStatus is required for Jira issue status updates.")

    if mode == "finalize_after_pr_or_done":
        pr_url = _github_status_pull_request_url(inputs, _context)
        gate = await _objective_verification_payload(inputs, _context)
        admitted = _admitted_repository_workflow(_context)
        reason = None
        if pr_url:
            repository = _github_repository_from_inputs(inputs)
            previous = _github_status_previous_outputs(inputs, _context)
            published = _mapping(previous.get("publishContext"))
            head_sha = _first_string(
                published.get("headSha"), previous.get("headSha"), inputs.get("headSha")
            )
            branch = _first_string(
                published.get("branch"), previous.get("branch"), inputs.get("branch")
            )
            binding = acceptance_evidence(gate or {})
            if not head_sha and binding:
                head_sha = binding.subject.revision
            service = github_service_factory()
            pr, reason = await _read_bound_issue_pull_request(
                service, repository=repository, url=pr_url, issue_ref=issue_key,
                head_sha=head_sha, branch=branch, admitted_workflow_id=admitted,
            )
            if not reason and (pr.get("state") != "open" or pr.get("merged") or pr.get("draft")):
                reason = "The confirmed pull request must be open and ready for review"
            if _github_status_requires_verification(inputs) and (
                not gate or gate.get("verdict") != "FULLY_IMPLEMENTED"
                or gate.get("invalid") or gate.get("degraded")
                or not binding or binding.scope.source_ref != issue_key
                or binding.subject.repository != repository
            ):
                reason = "Run the required objective verification before moving the issue to Review"
            if not reason and _github_status_requires_verification(inputs):
                # A dirty candidate can have a pre-commit revision. Compare the
                # actual published tree, not that earlier HEAD alone.
                try:
                    published_target = await service.read_repository_target(
                        repository, f"refs/heads/{_mapping(pr.get('head')).get('ref', '')}",
                        admitted_workflow_id=admitted,
                    )
                except Exception:
                    published_target = {}
                if (
                    not binding.is_current(datetime.now(timezone.utc))
                    or published_target.get("revision") != head_sha
                    or published_target.get("contentDigest") != binding.subject.content_digest
                ):
                    reason = "Verify the current published candidate; its content or freshness does not match acceptance evidence"
            target_status = "Review"
        else:
            repository = _github_repository_from_inputs(inputs)
            reason = await validate_completion_target(
                gate or {}, repository=repository, source_ref=issue_key,
                expected_ref=_string(inputs.get("completionTargetRef")),
                read_target=lambda repo, ref: github_service_factory().read_repository_target(
                    repo, ref, admitted_workflow_id=admitted
                ),
            )
            target_status = "Done"
        if reason:
            return ToolResult(status="FAILED", outputs={
                "issueKey": issue_key, "targetStatus": target_status,
                "decision": "blocked", "summary": reason,
                "remainingEvidence": reason,
            })

    if mode in {"start", "in_progress"} or (
        _jira_status_match_token(target_status) == "inprogress"
    ):
        if inputs.get("assessmentArtifactPath") or inputs.get("assessment_artifact_path"):
            assessment_verdict, assessment_available = (
                await _resolve_jira_assessment_verdict(inputs, _context)
            )
            if not assessment_available:
                return ToolResult(
                    status="FAILED",
                    outputs={
                        "issueKey": issue_key,
                        "targetStatus": target_status,
                        "decision": "blocked",
                        "summary": "Jira In Progress update requires an assessment verdict, but it was unavailable.",
                    },
                )
            if assessment_verdict == "FULLY_IMPLEMENTED":
                return ToolResult(
                    status="COMPLETED",
                    outputs={
                        "issueKey": issue_key,
                        "targetStatus": target_status,
                        "decision": "skipped",
                        "assessmentVerdict": assessment_verdict,
                        "summary": f"Skipped Jira In Progress update for {issue_key} because assessment verdict is FULLY_IMPLEMENTED.",
                    },
                )
            if assessment_verdict == "BLOCKED":
                return ToolResult(
                    status="FAILED",
                    outputs={
                        "issueKey": issue_key,
                        "targetStatus": target_status,
                        "decision": "blocked",
                        "assessmentVerdict": assessment_verdict,
                        "summary": f"Skipped Jira In Progress update for {issue_key} because assessment verdict is BLOCKED.",
                    },
                )

    service = jira_service_factory()
    try:
        issue = await service.get_issue(
            GetIssueRequest(
                issueKey=issue_key,
                fields=["status", "summary", "issuetype"],
            )
        )
    except Exception as exc:
        code = _string(getattr(exc, "code", "")) or exc.__class__.__name__
        return ToolResult(
            status="FAILED",
            outputs={
                "issueKey": issue_key,
                "targetStatus": target_status,
                "decision": "blocked",
                "summary": f"Could not fetch Jira issue {issue_key} before status update ({code}).",
            },
        )

    issue_mapping = _mapping(issue)
    current_status = _jira_current_status_output(issue_mapping)
    if _jira_status_match_token(current_status.get("name")) == _jira_status_match_token(
        target_status
    ):
        return ToolResult(
            status="COMPLETED",
            outputs={
                "issueKey": issue_key,
                "targetStatus": target_status,
                "currentStatus": current_status,
                "confirmedStatus": current_status,
                "decision": "already_satisfied",
                "transitioned": False,
                "summary": f"Jira issue {issue_key} is already in status {current_status['name']}.",
            },
        )

    try:
        transition_payload = await service.get_transitions(
            GetTransitionsRequest(issueKey=issue_key, expandFields=True)
        )
    except Exception as exc:
        code = _string(getattr(exc, "code", "")) or exc.__class__.__name__
        return ToolResult(
            status="FAILED",
            outputs={
                "issueKey": issue_key,
                "targetStatus": target_status,
                "currentStatus": current_status,
                "decision": "blocked",
                "summary": f"Could not list Jira transitions for {issue_key} ({code}).",
            },
        )

    transitions = _list(_mapping(transition_payload).get("transitions"))
    selected_transition, candidates = _find_jira_status_transition(
        transitions,
        target_status=target_status,
    )
    if selected_transition is None:
        return ToolResult(
            status="FAILED",
            outputs={
                "issueKey": issue_key,
                "targetStatus": target_status,
                "currentStatus": current_status,
                "decision": "blocked",
                "availableTransitions": candidates,
                "summary": f"No Jira transition for {issue_key} matched target status {target_status}.",
            },
        )

    try:
        await service.transition_issue(
            TransitionIssueRequest(
                issueKey=issue_key,
                transitionId=selected_transition["transitionId"],
                fields=_mapping(inputs.get("fields")),
                update=_mapping(inputs.get("update")),
            )
        )
    except Exception as exc:
        code = _string(getattr(exc, "code", "")) or exc.__class__.__name__
        return ToolResult(
            status="FAILED",
            outputs={
                "issueKey": issue_key,
                "targetStatus": target_status,
                "currentStatus": current_status,
                "selectedTransition": selected_transition,
                "decision": "blocked",
                "summary": f"Jira transition for {issue_key} failed ({code}).",
            },
        )

    try:
        confirmed_issue = await service.get_issue(
            GetIssueRequest(
                issueKey=issue_key,
                fields=["status", "summary", "issuetype"],
            )
        )
        confirmed_status = _jira_current_status_output(_mapping(confirmed_issue))
    except Exception as exc:
        code = _string(getattr(exc, "code", "")) or exc.__class__.__name__
        return ToolResult(
            status="COMPLETED",
            outputs={
                "issueKey": issue_key,
                "targetStatus": target_status,
                "currentStatus": current_status,
                "selectedTransition": selected_transition,
                "decision": "transitioned_unverified",
                "transitioned": True,
                "transitionId": selected_transition["transitionId"],
                "summary": f"Transitioned Jira issue {issue_key} toward {target_status}, but confirmation fetch failed ({code}).",
            },
        )

    if _jira_status_match_token(confirmed_status.get("name")) != _jira_status_match_token(
        target_status
    ):
        return ToolResult(
            status="FAILED",
            outputs={
                "issueKey": issue_key,
                "targetStatus": target_status,
                "currentStatus": current_status,
                "confirmedStatus": confirmed_status,
                "selectedTransition": selected_transition,
                "decision": "blocked",
                "transitioned": True,
                "transitionId": selected_transition["transitionId"],
                "summary": f"Jira issue {issue_key} transition completed, but confirmed status is {confirmed_status.get('name') or 'unknown'} instead of {target_status}.",
            },
        )

    outputs = {
        "issueKey": issue_key,
        "targetStatus": target_status,
        "currentStatus": current_status,
        "confirmedStatus": confirmed_status,
        "selectedTransition": selected_transition,
        "decision": "transitioned",
        "transitioned": True,
        "transitionId": selected_transition["transitionId"],
        "transitionName": selected_transition["transitionName"],
        "summary": f"Transitioned Jira issue {issue_key} to {confirmed_status['name']}.",
    }
    if mode == "finalize_after_pr_or_done" and target_status == "Done":
        outputs["sideEffect"] = {
            "effectClass": "external_non_idempotent",
            "kind": "jira",
            "operation": "jira.transition",
            "target": issue_key,
            "summary": outputs["summary"],
        }
    return ToolResult(status="COMPLETED", outputs=outputs)


def _github_issue_inputs(inputs: Mapping[str, Any]) -> tuple[str, int]:
    # Tool steps cannot execute prose instructions to recover an agent's file.
    # Use the issue preserved by the workflow's trusted issue-context channel.
    previous = _mapping(inputs.get("previousOutputs"))
    resolved = (
        _mapping(previous.get("issue"))
        if previous.get("trustedSource") == "moonmind.github.get_issue"
        else {}
    )
    nested = _mapping(inputs.get("github") or inputs.get("issue"))
    repository = _string(
        inputs.get("repository")
        or inputs.get("repo")
        or nested.get("repository")
        or nested.get("repo")
        or resolved.get("repository")
    )
    issue_number_raw = (
        inputs.get("issueNumber")
        or inputs.get("issue_number")
        or inputs.get("number")
        or nested.get("issueNumber")
        or nested.get("issue_number")
        or nested.get("number")
        or resolved.get("number")
    )
    try:
        issue_number = int(str(issue_number_raw).strip())
    except (TypeError, ValueError):
        issue_number = 0
    if not repository or issue_number <= 0:
        raise ValueError("repository and issueNumber are required for GitHub issue tools.")
    if resolved and (
        repository.casefold() != _string(resolved.get("repository")).casefold()
        or issue_number != resolved.get("number")
    ):
        raise ValueError("GitHub issue inputs conflict with the resolved issue context.")
    return repository, issue_number


def _github_issue_payload(data: Mapping[str, Any], repository: str) -> dict[str, Any]:
    labels = data.get("labels")
    normalized_labels: list[str] = []
    if isinstance(labels, Sequence) and not isinstance(labels, (str, bytes, bytearray)):
        for item in labels:
            if isinstance(item, Mapping):
                label = _string(item.get("name"))
            else:
                label = _string(item)
            if label:
                normalized_labels.append(label)
    number_raw = data.get("number")
    try:
        number = int(str(number_raw).strip())
    except (TypeError, ValueError):
        number = 0
    payload: dict[str, Any] = {
        "repository": repository,
        "number": number,
        "title": _source_text(data.get("title")),
        "body": _source_text(data.get("body")),
        "url": _string(data.get("html_url") or data.get("url")),
        "state": _string(data.get("state")),
        "labels": normalized_labels,
    }
    user = data.get("user")
    if isinstance(user, Mapping):
        user_id = user.get("id")
        login = user.get("login")
        if type(user_id) is int and isinstance(login, str) and login.strip():
            payload["user"] = {"id": user_id, "login": login.strip()}
            payload["author"] = {"id": user_id, "login": login.strip()}
    return payload


async def _fetch_github_issue(
    *,
    repository: str,
    issue_number: int,
    github_service_factory: Callable[[], GitHubService] = GitHubService,
) -> tuple[dict[str, Any] | None, str | None]:
    service = github_service_factory()
    token, resolution_error = await service.resolve_github_token(
        repo=repository, operations=ISSUE_OPERATIONS
    )
    if not token:
        return None, resolution_error or "GitHub issue lookup is unavailable."
    headers = service._github_headers(token)
    async with httpx.AsyncClient(timeout=_GITHUB_ISSUE_FETCH_TIMEOUT_SECONDS) as client:
        try:
            response = await client.get(
                f"https://api.github.com/repos/{repository}/issues/{issue_number}",
                headers=headers,
            )
            response.raise_for_status()
            return response.json(), None
        except httpx.HTTPStatusError as exc:
            summary = service._github_permission_summary(exc.response)
            return None, (
                f"GitHub issue fetch failed with HTTP {exc.response.status_code}"
                + (f" for {repository}#{issue_number}. {summary}" if summary else f" for {repository}#{issue_number}.")
            )
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            return None, f"GitHub issue fetch failed: {exc.__class__.__name__}"


def _github_brief_recovery_handoff(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Collect caller-supplied recovery handoff evidence for issue selection.

    A Recovery-needed candidate requires ``predecessor_stopped`` plus
    ``handoff_usable`` at the later start transition. The brief routes
    supplied evidence (camelCase or snake_case, direct or via previous
    outputs) so selection can admit the candidate and downstream steps can
    satisfy those guards.
    """
    collected: dict[str, Any] = {}
    # Recovery evidence reaches the first preset step through the trusted
    # workflow input channel: direct tool inputs, previous step outputs, or
    # top-level workflow context supplied by a scheduler/reconciler that
    # queues a continuation with its predecessor evidence (no new ordinary
    # user inputs are required). A fresh invocation without such evidence
    # correctly admits only Available candidates.
    sources: list[Any] = [
        inputs,
        _mapping((context or {}).get("previousOutputs")),
        context,
    ]
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        for camel, snake in (
            ("predecessorStopped", "predecessor_stopped"),
            ("handoffUsable", "handoff_usable"),
        ):
            if snake in collected:
                continue
            value = source.get(camel, source.get(snake))
            if value is True or (
                isinstance(value, str) and value.strip()
            ) or isinstance(value, Mapping):
                collected[snake] = value
    return collected


def _github_brief_prior_work_pr(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> str:
    """Collect an exact prior-work pull request selector for a continuation.

    The existing-PR resolution step requires a repository plus an exact PR
    selector, but the trusted brief previously carried only
    ``predecessor_stopped``/``handoff_usable`` flags, so a recovered attempt
    had no authoritative value with which to invoke
    ``github.resolve_pull_request_target``. Forward the selector from the
    same trusted input channel: an explicit ``pullRequest``/``pull_request``
    or ``prUrl``-family value, a preserved PR URL inside a mapping-valued
    handoff, or the first PR identity in the Req-1 admission bundle.
    Returns "" when no selector was supplied; absent evidence stays absent.
    """
    previous = _mapping(inputs.get("previousOutputs"))
    context_previous = _mapping((context or {}).get("previousOutputs"))
    for source in (inputs, previous, context_previous, context or {}):
        if not isinstance(source, Mapping):
            continue
        for key in (
            "pullRequest",
            "pull_request",
            "priorWorkPullRequest",
            "prior_work_pull_request",
            "pullRequestUrl",
            "pull_request_url",
            "prUrl",
            "pr_url",
        ):
            value = _string(source.get(key))
            if value:
                return value
        for key in ("handoffUsable", "handoff_usable"):
            handoff = source.get(key)
            if isinstance(handoff, Mapping):
                preserved = handoff.get("preservedWork", handoff.get("preserved_work"))
                if isinstance(preserved, Mapping):
                    value = _string(preserved.get("prUrl", preserved.get("pr_url")))
                    if value:
                        return value
                value = _string(handoff.get("prUrl", handoff.get("pr_url")))
                if value:
                    return value
    bundle_prs = _github_admission_bundle(inputs, context).get("pr_identities")
    if isinstance(bundle_prs, list):
        for entry in bundle_prs:
            if not isinstance(entry, Mapping):
                continue
            for key in ("url", "prUrl", "pr_url", "pullRequestUrl", "pull_request_url"):
                value = _string(entry.get(key))
                if value:
                    return value
            number = entry.get("number", entry.get("prNumber", entry.get("pr_number")))
            if type(number) is int and number > 0:
                return str(number)
    return ""


def _parse_include_all_authors(inputs: Mapping[str, Any]) -> bool | ToolResult:
    """Strictly parse the all-authors opt-in; omitted input means True.

    Pre-change plans and in-flight ``github.load_issue_preset_brief``
    activities omit this field because it did not exist. They retain the
    legacy all-author behavior. Newly expanded preset calls always send an
    explicit boolean (``false`` for the new self-only default), so omission
    never occurs for fresh authoring. Only actual booleans are accepted.
    Stringified values such as "true" / "false", integers, null, arrays, or
    objects are rejected rather than coerced with truthiness.
    """
    if "includeAllAuthors" in inputs:
        raw = inputs.get("includeAllAuthors")
    elif "include_all_authors" in inputs:
        raw = inputs.get("include_all_authors")
    else:
        return True
    if type(raw) is bool:
        return raw
    return ToolResult(
        status="FAILED",
        outputs={
            "error": (
                "includeAllAuthors must be a boolean value; "
                'send explicit true/false (false for the self-authored default).'
            ),
            "reasonCode": "invalid_author_scope_input",
            "field": "includeAllAuthors",
        },
    )


def _parse_newest_first(inputs: Mapping[str, Any]) -> bool | ToolResult:
    """Strictly parse the search order; omitted input means oldest first.

    Omission and the preset default agree, so plans saved before this choice
    existed start with the oldest issue too. Non-boolean values are rejected
    rather than coerced with truthiness.
    """
    raw = inputs.get("newestFirst", False)
    if isinstance(raw, bool):
        return raw
    return ToolResult(
        status="FAILED",
        outputs={
            "error": "newestFirst must be a boolean value; send explicit true/false.",
            "reasonCode": "invalid_issue_order_input",
            "field": "newestFirst",
        },
    )


async def load_github_issue_preset_brief(
    inputs: Mapping[str, Any],
    _context: Mapping[str, Any] | None = None,
    *,
    github_service_factory: Callable[[], GitHubService] = GitHubService,
) -> ToolResult:
    """Pin side effects; failed reads must not strand unannounced reservations."""
    authored_inputs = dict(inputs)
    rejected = set()
    for selection_attempt in range(3):
        owner = None
        receipt = None
        result = None
        abandoned = False
        try:
            owner = claim_owner(_context)
            receipt = await IssueClaimStore().for_execution(owner)
            context = {**dict(_context or {}), "issue_claim_receipt": receipt,
                       "rejected_claim_candidates": rejected}
            inputs = dict(authored_inputs)
            if receipt:
                if "issueSearch" not in inputs:
                    explicit_repo, explicit_number = _github_issue_inputs(inputs)
                    if (explicit_repo.casefold(), explicit_number) != (receipt.repository, receipt.issue_number):
                        raise ValueError("substitution_denied: execution already selected a different issue")
                service = github_service_factory()
                if receipt.pending_comment_body:
                    from moonmind.workflows.temporal.issue_claim_store import (
                        reconcile_claim_comment,
                    )

                    receipt = await reconcile_claim_comment(IssueClaimStore(), receipt, service)
                    context["issue_claim_receipt"] = receipt
                context["verified_issue_claim"] = await verify_claim(receipt, service)
                inputs = {key: value for key, value in inputs.items() if key != "issueSearch"}
                inputs = {**inputs, "repository": receipt.repository, "issueNumber": receipt.issue_number, **receipt.handoff()}
            else:
                context["verified_issue_claim"] = False
            result = await _load_github_issue_preset_brief(inputs, context, github_service_factory=github_service_factory)
            if result.status == "COMPLETED" and (
                authored_inputs.get("projectSource") or getattr(receipt, "project_binding_json", None)
            ):
                receipt = await IssueClaimStore().for_execution(owner)
                if receipt is not None and getattr(receipt, "project_binding_json", None):
                    from moonmind.workflows.temporal.github_project import sync_claim_project

                    result.outputs["projectSync"] = await sync_claim_project(
                        IssueClaimStore(), receipt, github_service_factory(),
                    )
                    binding = receipt.project_binding_json
                    result.outputs["projectSelection"] = {
                        "url": binding["projectUrl"], "column": binding["sourceColumn"],
                        "itemId": binding["itemId"],
                    }
                    result.outputs["summary"] += f" Selected from project column {binding['sourceColumn']}."
        except ActiveIssueClaimConflict as exc:
            result = ToolResult(status="FAILED", outputs={"candidateDisposition": "ineligible",
                "reasonCode": str(exc).split(":")[0], "error": str(exc)})
        except ValueError as exc:
            result = ToolResult(status="FAILED", outputs={"reasonCode": str(exc).split(":")[0], "error": str(exc)})
        finally:
            # A reservation is not an external claim until POST intent is
            # committed. Release it on every unsuccessful exit, including a
            # failed retry's initial evidence read or an unexpected exception.
            # The store locks and rechecks current mutation evidence so a
            # concurrent announcement can never be released by this cleanup.
            if owner and (result is None or result.status == "FAILED"):
                receipt = receipt or await IssueClaimStore().get(owner)
                if receipt is not None and receipt.owner == owner:
                    abandoned = await IssueClaimStore().abandon_unannounced(
                        owner, receipt.attempt_id
                    )
        if ("issueSearch" not in authored_inputs or result.status != "FAILED"
                or result.outputs.get("candidateDisposition") != "ineligible"):
            return result
        if not abandoned:
            return result
        rejected.add(receipt.issue_number)
    return ToolResult(status="FAILED", outputs={"reasonCode": "candidate_selection_exhausted",
        "error": "Three candidates changed before announcement; selection retry budget exhausted."})


_PROVIDER_PROFILE_MANAGER_QUERY_TIMEOUT_SECONDS = 2.0


async def _provider_profile_manager_state(runtime_id: str) -> Mapping[str, Any] | None:
    """Query the runtime's ProviderProfileManager; ``None`` when unobservable."""
    import asyncio

    from moonmind.workflows.temporal.client import TemporalClientAdapter
    from moonmind.workflows.temporal.workflows.provider_profile_manager import (
        workflow_id_for_runtime,
    )

    client = await TemporalClientAdapter().get_client()
    state = await asyncio.wait_for(
        client.get_workflow_handle(workflow_id_for_runtime(runtime_id)).query(
            "get_state"
        ),
        timeout=_PROVIDER_PROFILE_MANAGER_QUERY_TIMEOUT_SECONDS,
    )
    return state if isinstance(state, Mapping) else None


async def _local_capacity_deferral(
    context: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Idle evidence when the run's provider profile observably cannot start work.

    Claiming an issue this deployment cannot start only announces, waits, and
    backs off with ``ISSUE_CLAIM_CAPACITY_BLOCKED``. The run's own runtime
    selection names the profile its agent steps will request, and the
    manager's snapshot rules decide whether that request would be admitted.
    Unknown capacity is not saturation: selection proceeds and admission keeps
    its existing backoff, which also covers a slot taken after this check.
    """
    from api_service.services.provider_profile_runtime import (
        load_provider_profile_for_runtime,
        resolve_launch_target_profile_selection,
    )
    from moonmind.runtime_identity import normalize_runtime_id
    from moonmind.workflows.temporal.workflows.provider_profile_manager import (
        snapshot_admits_new_execution,
    )

    selection = _mapping((context or {}).get("runtime_selection"))
    selected = resolve_launch_target_profile_selection(selection)
    if not selected.runtime_ids:
        return None
    runtime_id = selected.runtime_ids[0]
    profile_ref = selected.profile_id or ""
    try:
        if runtime_id == "omnigent":
            # Omnigent is the Backend. Capacity belongs to the selected
            # Provider Profile's harness, as it does at AgentRun admission.
            if not profile_ref:
                return None
            from api_service.db.base import async_session_maker

            async with async_session_maker() as session:
                profile = await load_provider_profile_for_runtime(
                    session=session,
                    profile_id=profile_ref,
                    selected_runtime=runtime_id,
                )
                profile_runtime = _string(getattr(profile, "runtime_id", None))
            if not profile_runtime:
                return None
            runtime_id = normalize_runtime_id(profile_runtime.replace("-", "_"))
        state = await _provider_profile_manager_state(runtime_id)
    except Exception:  # noqa: BLE001 - an unobservable manager is not saturation
        return None
    admitted = snapshot_admits_new_execution(
        state, execution_profile_ref=profile_ref, now=datetime.now(timezone.utc)
    )
    if admitted is not False:
        return None
    pending = (state or {}).get("pending_requests")
    queued = len(pending) if isinstance(pending, list) else 0
    profile = (
        f"provider profile {profile_ref}"
        if profile_ref
        else "the default provider profile"
    )
    return {
        "disposition": "idle",
        "reasonCode": "local_capacity_unavailable",
        "summary": (
            f"Search deferred: {profile} for {runtime_id} cannot start new work "
            f"now ({queued} request(s) already queued). No issue was claimed; a "
            "later run selects once capacity frees."
        ),
        "capacityEvidence": {
            "runtimeId": runtime_id,
            "profileId": profile_ref or None,
            "queuedRequests": queued,
        },
    }


async def _load_github_issue_preset_brief(
    inputs: Mapping[str, Any],
    _context: Mapping[str, Any] | None = None,
    *,
    github_service_factory: Callable[[], GitHubService] = GitHubService,
) -> ToolResult:
    """Load a compact GitHub issue preset brief through trusted GitHub data."""

    search_evidence: dict[str, Any] = {}
    project_source = inputs.get("projectSource") or {}
    if not isinstance(project_source, Mapping):
        return ToolResult(status="FAILED", outputs={"reasonCode": "invalid_project_source", "error": "Project source must be an object."})
    prerequisite_lookup = PrerequisiteLookup()
    recovery_handoff: dict[str, Any] = _github_brief_recovery_handoff(inputs, _context)
    existing_receipt = (_context or {}).get("issue_claim_receipt")
    verification_subject = (existing_receipt.finalization_json or {}).get("verification_input") if isinstance(existing_receipt, ClaimReceipt) else None
    verification_candidates: dict[int, dict[str, Any]] = {}

    async def resolve_recovery_candidate(number):
        from moonmind.workflows.temporal.github_issue_claim_recovery import released_verification_subject

        subject = await released_verification_subject(
            repository, number, IssueClaimStore(), github_service_factory(),
            completion_target=_string(inputs.get("completionTargetRef")),
            admitted_workflow_id=claim_owner(_context).split("/", 1)[1],
        )
        if subject is None:
            verification_candidates.pop(number, None)
            return None
        verification_candidates[number] = subject
        return {"predecessor_stopped": True, "handoff_usable": True}

    include_all_authors = _parse_include_all_authors(inputs)
    if isinstance(include_all_authors, ToolResult):
        return include_all_authors
    newest_first = _parse_newest_first(inputs)
    if isinstance(newest_first, ToolResult):
        return newest_first

    async def blockers_for_issue(issue: Mapping[str, Any]) -> list[dict[str, Any]]:
        return await _resolved_github_blockers(
            issue,
            repository=repository,
            github_service=github_service_factory(),
            prerequisite_lookup=prerequisite_lookup,
        )

    async def reserve_candidate(issue_number: int) -> bool:
        if issue_number in (_context or {}).get("rejected_claim_candidates", ()):
            return False
        await _prepare_github_issue_claim(
            inputs=inputs, context=_context, repository=repository,
            issue_number=issue_number, service=github_service_factory(),
            verification_subject=verification_candidates.get(issue_number),
        )
        return True

    async def reconcile_candidate(issue_number: int) -> dict[str, Any]:
        """Reassess an advisory status label against current attempt evidence."""
        from moonmind.workflows.temporal.github_issue_claim_lease import (
            reconcile_expired_issue,
        )

        pending = await IssueClaimStore().pending_publication_for_issue(repository, issue_number)
        if pending:
            return {"reclaimed": False, "reasonCode": "publication_review_pending",
                "owner": pending.owner,
                "prUrl": pending.finalization_json["publication"]["prUrl"]}
        try:
            return await reconcile_expired_issue(service=github_service_factory(),
                repository=repository, issue_number=issue_number)
        except ValueError as exc:
            return {"reclaimed": False, "reasonCode": str(exc).split(":", 1)[0]}

    if "issueSearch" in inputs:
        repository = _string(inputs.get("repository"))
        deferral = await _local_capacity_deferral(_context)
        if deferral is not None:
            return ToolResult(
                status="COMPLETED",
                outputs={"repository": repository, **deferral},
                completion_disposition="idle",
            )
        # A recovery candidate without usable handoff evidence would fail
        # deterministically at the start transition (it requires
        # predecessor_stopped plus handoff_usable); the routed handoff above
        # lets the selector admit it, otherwise the selector scans on for an
        # Available candidate.
        try:
            # Forward the full Req-1 evidence bundle from the trusted input
            # channel so the query path can trigger blocker / PR-identity /
            # retry-policy / read-failure denies exactly like the explicit
            # and start paths (issue #4178). Absent bundle entries stay
            # absent rather than becoming an empty owner set.
            _search_bundle = _github_admission_bundle(inputs, _context)
            _recandidate = _github_recandidate_context(inputs, _context)
            issue_number, search_evidence = await resolve_issue(
                repository=repository,
                query=_string(inputs.get("issueSearch")),
                github_service=github_service_factory(),
                blockers_from_issue=blockers_for_issue,
                reconcile_candidate=reconcile_candidate,
                reserve_candidate=reserve_candidate,
                recovery_handoff=recovery_handoff or None,
                resolve_recovery_candidate=resolve_recovery_candidate,
                # Same shared exact-issue admission boundary as explicit /
                # orchestration / continuation paths (issue #4178): the
                # selector admits the search entrypoint with this pinned
                # identity plus the full trusted evidence bundle.
                attempt_context=_github_status_attempt_context(inputs, _context),
                pr_identities=_search_bundle.get("pr_identities"),
                retry_policy=_search_bundle.get("retry_policy"),
                reads_complete=_search_bundle.get("reads_complete"),
                active_attempt_comments=_search_bundle.get("active_attempt_comments"),
                own_announcement_abandoned=_recandidate.get("own_announcement_abandoned")
                if _recandidate.get("present")
                else None,
                writers_settled=_recandidate.get("writers_settled")
                if _recandidate.get("present")
                else None,
                include_all_authors=bool(include_all_authors),
                newest_first=newest_first,
                project_source=project_source or None,
                evidence=search_evidence,
            )
        except ValueError as exc:
            issue_number = None
            search_evidence["error"] = str(exc)
            # Claim reads raise "code: detail"; plain sentences carry no code.
            reason = getattr(exc, "reason_code", None) or str(exc).split(":")[0]
            if re.fullmatch(r"[a-z_]+", reason):
                search_evidence["reasonCode"] = reason
        explanation = (
            explain_search(search_evidence, repository)
            if issue_number is None
            else None
        )
        # Up to 500 rows that only the verdict needs; the samples stay.
        (search_evidence.get("searchEvidence") or {}).pop("skippedIssues", None)
        if explanation is not None:
            return ToolResult(
                status="COMPLETED" if search_evidence.get("disposition") == "idle" else "FAILED",
                outputs={
                    "repository": repository,
                    **search_evidence,
                    "issueSearchExplanation": explanation,
                },
                completion_disposition="idle" if search_evidence.get("disposition") == "idle" else None,
            )
    else:
        repository, issue_number = _github_issue_inputs(inputs)
    if issue_number in verification_candidates:
        verification_subject = verification_candidates[issue_number]
    if verification_subject:
        recovery_handoff = {"predecessor_stopped": True, "handoff_usable": True}
        inputs = {**inputs, **recovery_handoff}
    selected_project = search_evidence.pop("selectedProjectItem", None)
    if project_source:
        from moonmind.workflows.temporal.github_project import ProjectError, discover_project_queue

        store = IssueClaimStore()
        project_receipt = await store.for_execution(claim_owner(_context))
        if project_receipt is None:
            return ToolResult(status="FAILED", outputs={"reasonCode": "project_claim_missing", "error": "Project selection requires a durable issue reservation."})
        if not project_receipt.project_binding_json:
            if selected_project is None:
                # A retry after reservation but before binding may revalidate
                # only this pinned issue; it cannot select a different card.
                try:
                    queue = await discover_project_queue(github_service_factory(), repository, project_source)
                except ProjectError as exc:
                    return ToolResult(status="FAILED", outputs={"reasonCode": exc.code, "error": str(exc)})
                selected_project = queue.bindings.get(issue_number)
            if selected_project is None:
                return ToolResult(status="FAILED", outputs={"reasonCode": "project_item_changed", "error": "Reserved issue is no longer in the admitted project source."})
            await store.bind_project(project_receipt.owner, {
                **selected_project, "completionTargetRef": _string(inputs.get("completionTargetRef")),
            })
            project_receipt = await store.get(project_receipt.owner)
        _context = {**dict(_context or {}), "issue_claim_receipt": project_receipt}
    issue_data = search_evidence.pop("selectedIssue", None)
    error = None
    if issue_data is None:
        issue_data, error = await _fetch_github_issue(
            repository=repository,
            issue_number=issue_number,
            github_service_factory=github_service_factory,
        )
    if issue_data and not search_evidence and has_in_progress_status(issue_data) and not (_context or {}).get("verified_issue_claim"):
        if (await reconcile_candidate(issue_number)).get("reclaimed"):
            issue_data, error = await _fetch_github_issue(repository=repository,
                issue_number=issue_number, github_service_factory=github_service_factory)
    if issue_data is None:
        return ToolResult(
            status="FAILED",
            outputs={
                "error": error or "Could not load GitHub issue preset brief.",
                "repository": repository,
                "issueNumber": issue_number,
            },
        )
    live_comments = await _github_live_comments_readable(
        repository=repository,
        issue_number=issue_number,
        github_service_factory=github_service_factory,
    )
    if live_comments is not None and not live_comments.get("ok"):
        return ToolResult(
            status="FAILED",
            outputs={
                "error": str(live_comments.get("summary") or "Issue comment evidence unreadable."),
                "repository": repository,
                "issueNumber": issue_number,
                "reasonCode": "read_failure",
                "decision": "blocked",
            },
        )
    completion_lookup = PrerequisiteLookup()
    try:
        selected_blockers = (
            await _resolved_github_blockers(
                _github_issue_payload(issue_data, repository),
                repository=repository,
                github_service=github_service_factory(),
                prerequisite_lookup=completion_lookup,
                include_completion=True,
            )
            if search_evidence
            else []
        )
    except ValueError as exc:
        return ToolResult(status="FAILED", outputs={"error": str(exc)})
    # Blocked from completing is not blocked from starting: the open
    # dependencies travel with the brief so the completion gate can hold
    # closure without stopping implementation.
    completion_dependencies = list(completion_lookup.completion_dependencies)
    # Fresh-detail author revalidation happens before the trusted brief /
    # admission handoff so a wrong-author or unverifiable candidate is never
    # announced, labeled, or dispatched. Explicit issue-number paths keep
    # their existing behavior and are not self-scoped.
    if search_evidence and not include_all_authors:
        fresh_author = issue_data.get("user") if isinstance(issue_data, Mapping) else None
        if not isinstance(fresh_author, Mapping) or type(fresh_author.get("id")) is not int:
            return ToolResult(
                status="FAILED",
                outputs={
                    **search_evidence,
                    "error": (
                        "Selected GitHub issue author could not be verified from fresh "
                        "issue detail."
                    ),
                    "reasonCode": "invalid_author_evidence",
                },
            )
        expected = _mapping(
            _mapping(search_evidence.get("searchEvidence")).get("authenticatedUser")
        )
        if expected and fresh_author.get("id") != expected.get("id"):
            return ToolResult(
                status="FAILED",
                outputs={
                    **search_evidence,
                    "error": (
                        "Selected GitHub issue was not created by the authenticated "
                        "search account."
                    ),
                    "reasonCode": "author_mismatch",
                },
            )
    if search_evidence and (
        not is_complete_open_issue(issue_data, repository)
        or issue_data["number"] != issue_number
        or selected_blockers
        or has_in_progress_status(issue_data)
        or not is_lifecycle_selectable_candidate(issue_data)
        or not _github_shared_admission_decision(
            inputs=inputs,
            context=_context,
            repository=repository,
            issue_number=issue_number,
            issue=issue_data,
            search_selected=True,
        ).allowed
    ):
        return ToolResult(
            status="FAILED",
            outputs={
                **search_evidence,
                "error": "Selected GitHub issue changed or could not be confirmed before brief loading.",
                "candidateDisposition": "ineligible",
            },
        )
    own_claim = bool((_context or {}).get("verified_issue_claim"))
    if not search_evidence and not own_claim:
        admission = _github_shared_admission_decision(
            inputs=inputs,
            context=_context,
            repository=repository,
            issue_number=issue_number,
            issue=issue_data,
        )
        valid_issue = (
            is_complete_open_issue(issue_data, repository)
            and issue_data["number"] == issue_number
        )
        selectable = is_lifecycle_selectable_candidate(
            issue_data, _github_status_attempt_context(inputs, _context)
        )
        if not admission.allowed or not valid_issue or not selectable:
            decision = admission.to_dict()
            if admission.allowed:
                decision.update(
                    allowed=False,
                    reasonCode=(
                        "invalid_issue_evidence"
                        if not valid_issue
                        else "active_attempt_conflict"
                    ),
                    summary=(
                        "Trusted issue detail is incomplete or does not match the requested identity."
                        if not valid_issue
                        else "Unresolved active-attempt evidence blocks admission."
                    ),
                )
            return ToolResult(
                status="FAILED",
                outputs={
                    "error": "Direct GitHub issue load failed lifecycle admission: "
                    + decision["summary"],
                    "repository": repository,
                    "issueNumber": issue_number,
                    "candidateDisposition": "ineligible",
                    "reasonCode": decision["reasonCode"],
                    "decision": "blocked",
                    "admissionDecision": decision,
                },
            )
    issue = _github_issue_payload(issue_data, repository)
    receipt = (_context or {}).get("issue_claim_receipt")
    if own_claim:
        settled = interpret_issue(issue).settled
        if settled == "in_progress" and isinstance(receipt, ClaimReceipt) and not receipt.confirmed:
            # Label write completed before the worker acknowledged it. The
            # persisted announcement and current read prove the same claim.
            async with IssueClaimStore().locked(receipt.owner) as row:
                row.confirmed = True
            receipt = await IssueClaimStore().get(receipt.owner)
            _context = {**dict(_context or {}), "issue_claim_receipt": receipt}
        elif settled != "in_progress" and (receipt.confirmed or settled not in {"available", "recovery_needed"}):
            return ToolResult(status="FAILED", outputs={"reasonCode": "claim_state_changed", "error": "Claimed issue changed lifecycle state; re-admission is required."})
    issue_ref = f"{repository}#{issue['number'] or issue_number}"
    # Route usable recovery handoff evidence with the brief so the later
    # start transition can satisfy its predecessor_stopped/handoff_usable
    # guards for a Recovery-needed selection, and so the existing-PR
    # resolution step receives the exact prior PR selector it requires
    # (a safely released partial PR from the stopped predecessor).
    recovery_routing: dict[str, Any] = {}
    if recovery_handoff and interpret_issue(
        {"state": issue.get("state", "open"), "labels": issue.get("labels") or []}
    ).settled == "recovery_needed":
        recovery_routing = {
            "predecessor_stopped": recovery_handoff.get("predecessor_stopped"),
            "handoff_usable": recovery_handoff.get("handoff_usable"),
        }
        prior_work_pr = _github_brief_prior_work_pr(inputs, _context)
        if prior_work_pr and not verification_subject:
            recovery_routing["prior_work_pull_request"] = prior_work_pr
            recovery_routing["priorWorkPullRequest"] = prior_work_pr
    if verification_subject:
        recovery_routing["mergedVerificationSubject"] = verification_subject
    body = _string(issue.get("body"))
    title = _string(issue.get("title"))
    labels = issue.get("labels") if isinstance(issue.get("labels"), list) else []
    brief_parts = [f"{issue_ref}: {title}".strip()]
    if body:
        brief_parts.append(body)
    if labels:
        brief_parts.append("Labels: " + ", ".join(str(label) for label in labels))
    if verification_subject:
        brief_parts.append("Verified merged source; verification-only continuation. "
            f"Merge: {verification_subject['mergeSha']}; exact original PR: {verification_subject['prUrl']}. "
            "Continue the retained missing acceptance proof without repository edits or another PR. "
            "Prior verification requirements: " + "; ".join(verification_subject["remainingRequirements"]))
    preset_brief = "\n\n".join(part for part in brief_parts if part)
    artifact_path = _first_string(
        inputs.get("artifactPath"),
        inputs.get("artifact_path"),
        inputs.get("briefArtifactPath"),
        inputs.get("brief_artifact_path"),
        "artifacts/github-issue-implement-brief.json",
    )
    # Req 2 + Req 3 (issue #4178): for eligible Available / Recovery-needed
    # work, announce the stable attempt and apply in-progress BEFORE expensive
    # assessment/implementation, then re-read after the announcement. Advisory
    # only: a claim never bypasses prerequisite/authority/readiness checks, and
    # the persisted identity flows forward so retry/replay/recovery cannot
    # silently substitute a different issue. substitution_denied blocks the
    # brief; contender/resume observations block the announcement write.
    brief_settled = interpret_issue(
        {"state": issue.get("state", "open"), "labels": issue.get("labels") or []}
    ).settled
    receipt = (_context or {}).get("issue_claim_receipt")
    admission_handoff: dict[str, Any] = receipt.handoff() if isinstance(receipt, ClaimReceipt) else {}
    if brief_settled in {"available", "recovery_needed"}:
        receipt = await _prepare_github_issue_claim(
            inputs=inputs, context=_context, repository=repository,
            issue_number=issue_number, service=github_service_factory(),
            verification_subject=verification_subject,
        )
        inputs = {**inputs, **receipt.handoff()}
        _context = {**dict(_context or {}), "issue_claim_receipt": receipt}
        admission_handoff = _github_admission_claim_and_identity(
            inputs=inputs,
            context=_context,
            repository=repository,
            issue_number=int(issue.get("number") or issue_number),
            settled=brief_settled,
            current_labels=[str(label) for label in labels],
        )
        admission_handoff.update(receipt.handoff())
        persisted_check = _mapping(admission_handoff.get("admissionPersisted"))
        if _string(persisted_check.get("reasonCode")) == "substitution_denied":
            return ToolResult(
                status="FAILED",
                outputs={
                    "repository": repository,
                    "issueNumber": int(issue.get("number") or issue_number),
                    "reasonCode": "substitution_denied",
                    "decision": "blocked",
                    **admission_handoff,
                    "error": str(
                        persisted_check.get("summary")
                        or "Retry/replay candidate differs from the persisted admitted identity."
                    ),
                },
            )
        claim_check = _mapping(admission_handoff.get("admissionClaim"))
        if bool(claim_check.get("planned")):
            claim_execution = await _execute_brief_admission_claim(
                repository=repository,
                issue_number=int(issue.get("number") or issue_number),
                settled=brief_settled,
                current_labels=[str(label) for label in labels],
                claim=dict(claim_check),
                inputs=inputs,
                context=_context,
                github_service_factory=github_service_factory,
            )
            admission_handoff["admissionClaimExecuted"] = claim_execution
            if not claim_execution.get("blocked"):
                receipt = await IssueClaimStore().get(receipt.owner)
                admission_handoff.update(receipt.handoff())
            if bool(claim_execution.get("blocked")):
                return ToolResult(
                    status="FAILED",
                    outputs={
                        "repository": repository,
                        "issueNumber": int(issue.get("number") or issue_number),
                        "reasonCode": str(claim_execution.get("reasonCode") or "claim_blocked"),
                        "decision": "blocked",
                        **admission_handoff,
                        "error": str(
                            claim_execution.get("summary") or "Advisory claim execution blocked."
                        ),
                    },
                )
    if isinstance(receipt, ClaimReceipt):
        attempt = parse_attempt_comment(receipt.comment_body).handoff
        if attempt and attempt.lease_expires_at:
            preset_brief += (
                "\n\nGitHub claim lease: "
                f"https://github.com/{repository}/issues/{issue_number}"
                f"#issuecomment-{receipt.comment_id}. "
                "Before shared issue, branch, or PR writes, reread this attempt comment "
                "and competing attempt comments. Proceed only while this lease is "
                "unexpired and no live competing claim or hold exists. The workflow "
                "owner renews this lease; do not extend it yourself. If evidence is "
                "unreadable or ownership is lost, stop shared writes and retain local "
                "work for recovery. An expired attempt cannot resume publication."
            )
        if attempt and attempt.predecessor_comment_id:
            preset_brief += (
                "\n\nPrior attempt evidence: "
                f"https://github.com/{repository}/issues/{issue_number}"
                f"#issuecomment-{attempt.predecessor_comment_id}. "
                "Read the retained attempt history and inspect its linked PRs and branches "
                "before editing. Claim expiry proves neither stopped writers nor absence "
                "of prior work. Preserve existing work and implement only verified gaps."
            )
    return ToolResult(
        status="COMPLETED",
        outputs={
            **_normalized_issue_brief(
                provider="github",
                issue_ref=issue_ref,
                issue_url=issue["url"],
                title=issue["title"],
                description=issue["body"],
                acceptance_criteria="",
                labels=labels,
                preset_brief=preset_brief,
                constraints=_source_text(inputs.get("constraints")),
                unrecovered_fields=[
                    normalized
                    for native, normalized in (
                        ("title", "title"),
                        ("body", "description"),
                    )
                    if native not in issue_data
                ],
            ),
            "trustedSource": "moonmind.github.get_issue",
            "issue": issue,
            **search_evidence,
            **recovery_routing,
            **admission_handoff,
            "admissionEntrypoint": _github_admission_entrypoint(
                inputs, search_selected=bool(search_evidence)
            ),
            "presetBrief": preset_brief,
            "artifactPath": artifact_path,
            **(
                {"completionDependencies": completion_dependencies}
                if completion_dependencies
                else {}
            ),
            "summary": f"Loaded GitHub issue preset brief for {issue_ref} from trusted GitHub data.",
        },
    )


def _github_blockers_from_issue(issue: Mapping[str, Any]) -> list[dict[str, Any]]:
    labels = [str(label).strip().lower() for label in issue.get("labels") or []]
    blockers: list[dict[str, Any]] = []
    for label in labels:
        if (
            label in {"blocked", "status: blocked", "status/blocked", GITHUB_MANUAL_ONLY_LABEL}
            or label.startswith("blocked:")
        ):
            blockers.append({"source": "label", "label": label, "statusKnown": False, "done": False})
    body = _string(issue.get("body"))
    match = re.search(r"(?im)^#+\s*block(?:ed|ers|ing)\b(?P<section>.*?)(?:^#+\s|\Z)", body, flags=re.DOTALL)
    if match:
        section = match.group("section").strip()
        if section and not re.search(r"(?i)\b(none|n/a|no blockers?)\b", section):
            blockers.append({"source": "body", "section": section[:1000], "statusKnown": False, "done": False})
    return blockers


async def _resolved_github_blockers(
    issue: Mapping[str, Any],
    *,
    repository: str,
    github_service: GitHubService,
    prerequisite_lookup: PrerequisiteLookup | None = None,
    include_completion: bool = False,
) -> list[dict[str, Any]]:
    """Resolve what blocks *starting* this issue.

    Completion dependencies are recorded on the lookup instead of denying
    selection: a parent's unfinished children do not stop its independently
    useful work. ``include_completion`` authorizes those extra reads once the
    candidate is selected rather than for every scanned candidate.
    """
    blockers = _github_blockers_from_issue(issue)
    return blockers or await check_prerequisites(
        issue=issue,
        repository=repository,
        github_service=github_service,
        lookup=prerequisite_lookup,
        include_completion=include_completion,
    )


async def check_github_issue_blockers(
    inputs: Mapping[str, Any],
    _context: Mapping[str, Any] | None = None,
    *,
    github_service_factory: Callable[[], GitHubService] = GitHubService,
) -> ToolResult:
    repository, issue_number = _github_issue_inputs(inputs)
    issue_data, error = await _fetch_github_issue(
        repository=repository,
        issue_number=issue_number,
        github_service_factory=github_service_factory,
    )
    issue_ref = f"{repository}#{issue_number}"
    # Carry the assessment verdict + durable ref forward so the In Progress step
    # (which sits after this blocker step) can resolve the verdict by ref without
    # sharing the assessment agent's filesystem. Use the shared assessment
    # resolver (durable ref first, then local/compact/text fallback) so GitHub
    # and Jira stay on one canonical verdict path.
    assessment_verdict, assessment_available, assessment_payload = (
        await _resolve_issue_assessment(inputs, _context)
    )
    assessment_ref = _assessment_artifact_ref(inputs, _context)
    assessment_output: dict[str, Any] = {}
    if assessment_verdict:
        assessment_output["assessmentVerdict"] = assessment_verdict
    if assessment_ref:
        assessment_output["assessmentArtifactRef"] = assessment_ref
    if issue_data is None:
        assessment_failure = _github_assessment_failure(
            inputs,
            _context,
            issue_ref=issue_ref,
            verdict=assessment_verdict,
            available=assessment_available,
            payload=assessment_payload,
        )
        if assessment_failure is not None:
            assessment_failure.outputs["summary"] += (
                " GitHub blocker check also failed: "
                + redact_comment_body(error or "Issue data unavailable.")[:1000]
            )
            return assessment_failure
        return ToolResult(
            status="FAILED",
            outputs={
                "issueRef": issue_ref,
                "decision": "blocked",
                "summary": error or "GitHub blocker check failed.",
                **assessment_output,
            },
        )
    issue = _github_issue_payload(issue_data, repository)
    from temporalio import activity
    receipt = None
    if activity.in_activity() or (_context or {}).get("execution_owner"):
        receipt = await IssueClaimStore().for_execution(claim_owner(_context))
    verification_only = isinstance(receipt, ClaimReceipt) and bool((receipt.finalization_json or {}).get("verification_input"))
    if (
        not verification_only
        and _normalize_assessment_verdict(assessment_verdict)
        and assessment_verdict != "FULLY_IMPLEMENTED"
    ):
        manual_only = _manual_only_declaration(assessment_payload)
        if manual_only is not None:
            return await _mark_github_issue_manual_only(
                repository=repository,
                issue_number=issue_number,
                issue=issue,
                manual_only=manual_only,
                context=_context,
                service=github_service_factory(),
                assessment_output=assessment_output,
            )
    assessment_failure = _github_assessment_failure(
        inputs,
        _context,
        issue_ref=issue_ref,
        verdict=assessment_verdict,
        available=assessment_available,
        payload=assessment_payload,
    )
    if assessment_failure is not None and not (
        verification_only and assessment_available and _normalize_assessment_verdict(assessment_verdict)
    ):
        return assessment_failure
    # This step runs before implementation. Keep completion-only dependencies
    # visible without treating them as start blockers. The final status and
    # post-merge boundaries re-read their state before accepting completion.
    completion_lookup = PrerequisiteLookup()
    try:
        blockers = await _resolved_github_blockers(
            issue,
            repository=repository,
            github_service=github_service_factory(),
            prerequisite_lookup=completion_lookup,
            include_completion=True,
        )
    except ValueError as exc:
        return ToolResult(
            status="FAILED",
            outputs={
                "issueRef": issue_ref,
                "decision": "blocked",
                "summary": str(exc),
                **assessment_output,
            },
        )
    if blockers:
        return ToolResult(
            status="COMPLETED",
            outputs={
                "issueRef": issue_ref,
                "decision": "blocked",
                "blockingIssues": blockers,
                "summary": f"GitHub issue {issue_ref} has unresolved blocker evidence.",
                **assessment_output,
            },
        )
    return ToolResult(
        status="COMPLETED",
        outputs={
            "issueRef": issue_ref,
            "decision": "continue",
            "blockingIssues": [],
            "completionDependencies": list(completion_lookup.completion_dependencies),
            "summary": f"GitHub issue {issue_ref} has no start-blocking evidence.",
            **assessment_output,
        },
    )


def _blocked_by_external_prerequisite(payload: Mapping[str, Any]) -> bool:
    """A partial issue can still have independent work in this runtime."""
    if (
        payload.get("recommendedNextAction") != "needs_human"
        or payload.get("recoverableInCurrentRuntime") is not False
    ):
        return False
    admission = _mapping(payload.get("admission"))
    blocked = _list(admission.get("blockedRequirementIds"))
    ready = _list(admission.get("readyRequirementIds"))
    accounted_for = set()
    has_handoff = False
    for row in _list(payload.get("requirements")):
        if not isinstance(row, Mapping):
            return False
        requirement_id = _string(row.get("id"))
        status = _string(row.get("status")).lower()
        if status in {"met", "unverifiable", "unverified"}:
            accounted_for.add(requirement_id)
            continue
        if not requirement_id or requirement_id in ready or requirement_id not in blocked:
            return False
        if status == "needs_human":
            has_handoff = True
    return has_handoff and all(_string(item) in accounted_for for item in ready)


def _github_assessment_failure(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
    *,
    issue_ref: str,
    verdict: str,
    available: bool,
    payload: Mapping[str, Any] | None,
) -> ToolResult | None:
    """Stop before implementation with the assessment's own bounded diagnostic.

    Both the blocker step and the defensive start gate use the same failed
    outcome. Durable workflow finalization still owns claim/attempt cleanup.
    """
    ref = _assessment_artifact_ref(inputs, context)
    path = _string(
        inputs.get("assessmentArtifactPath") or inputs.get("assessment_artifact_path")
    )
    required = bool(ref or path)
    verdict = _normalize_assessment_verdict(verdict)
    prerequisite = (
        verdict in {"PARTIALLY_IMPLEMENTED", "NOT_IMPLEMENTED"}
        and payload is not None
        and _blocked_by_external_prerequisite(payload)
    )
    if not (prerequisite or verdict == "BLOCKED" or (required and (not available or not verdict))):
        return None
    outputs: dict[str, Any] = {"issueRef": issue_ref, "decision": "blocked"}
    location = ""
    if ref:
        outputs["assessmentArtifactRef"] = ref
        location += f" assessment ref {ref}"
    if path:
        # A host path may contain private auth directories or credentials.
        # Keep only a redacted filename in persisted diagnostics.
        artifact_name = redact_comment_body(Path(path).name)
        outputs["assessmentArtifactName"] = artifact_name
        location += f" (local artifact {artifact_name})"
    if verdict == "BLOCKED" or prerequisite:
        outputs["assessmentVerdict"] = verdict
        if prerequisite:
            outputs["blockedPrerequisite"] = True
        # A fallback verdict must not inherit a contradictory artifact's reason.
        from moonmind.workflows.temporal.assessment_verdict import (
            normalize_assessment_payload,
        )

        reason = ""
        if (
            payload is not None
            and normalize_assessment_payload(payload)[0] == verdict
        ):
            reason = redact_comment_body(_string(payload.get("summary")).strip())[:2000]
            requirements = payload.get("requirements")
            if isinstance(requirements, list):
                remaining: list[str] = []
                for row in requirements:
                    if not isinstance(row, Mapping) or str(
                        row.get("status") or ""
                    ).lower() not in {
                        "partially_met", "not_met", "unverifiable",
                        "partial", "missing", "conflict", "unverified", "needs_human",
                    }:
                        continue
                    description = _string(row.get("description")).strip()
                    if not description:
                        continue
                    requirement_id = _string(row.get("id")).strip()
                    remaining.append(
                        redact_comment_body(
                            f"{requirement_id}: {description}"
                            if requirement_id else description
                        )
                    )
                outputs["remainingRequirements"] = remaining
        outputs["summary"] = (
            f"GitHub issue {issue_ref} is blocked by its assessment. "
            + (reason or "The assessment did not provide a readable blocker summary.")
            + (f" See{location}." if location else "")
        )
    else:
        outputs["summary"] = (
            f"GitHub issue {issue_ref} requires a usable assessment, but it was unavailable"
            f" or had no valid verdict{location}. Re-run the assessment step so it writes "
            "a JSON object with verdict as exactly one of FULLY_IMPLEMENTED, "
            "PARTIALLY_IMPLEMENTED, NOT_IMPLEMENTED, or BLOCKED."
        )
    return ToolResult(status="FAILED", outputs=outputs)


def _manual_only_declaration(payload: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Read the assessment's judgment that no unmet requirement is container work.

    Only a complete declaration counts: the person taking over needs both the
    reason and the actions, so anything less leaves the issue to automation.
    Its text is posted on the issue, so it is redacted like attempt comments.
    """
    raw = payload.get("manualOnly") if isinstance(payload, Mapping) else None
    if not isinstance(raw, Mapping):
        return None
    reason = raw.get("reason").strip() if isinstance(raw.get("reason"), str) else ""
    actions = [
        action.strip()
        for action in _list(raw.get("manualActions"))
        if isinstance(action, str) and action.strip()
    ]
    if not reason or not actions:
        return None
    return {
        "reason": redact_comment_body(reason[:1000]),
        "manualActions": [redact_comment_body(action[:500]) for action in actions[:20]],
    }


async def _mark_github_issue_manual_only(
    *,
    repository: str,
    issue_number: int,
    issue: Mapping[str, Any],
    manual_only: Mapping[str, Any],
    context: Mapping[str, Any] | None,
    service: GitHubService,
    assessment_output: Mapping[str, Any],
) -> ToolResult:
    """Hand the issue to people and end this run without implementation.

    The label keeps automatic selection away until a person removes it, and the
    comment says why and what to do. A retried call reuses both writes.
    """
    issue_ref = f"{repository}#{issue_number}"
    outputs: dict[str, Any] = {
        "issueRef": issue_ref,
        # A caller that ignores the idle disposition still stops here.
        "decision": "blocked",
        "manualOnly": dict(manual_only),
        "blockingIssues": [
            {"source": "manual_only", "label": GITHUB_MANUAL_ONLY_LABEL, "statusKnown": True, "done": False}
        ],
        "summary": f"Marked {issue_ref} manual-only: {manual_only['reason']}",
        **assessment_output,
    }
    labels = {str(label).strip().lower() for label in issue.get("labels") or []}
    if GITHUB_MANUAL_ONLY_LABEL in labels:
        return ToolResult(status="COMPLETED", outputs=outputs, completion_disposition="idle")
    try:
        owner = claim_owner(context)
    except ValueError:
        owner = ""
    marker = f"<!-- moonmind-manual-only {owner} -->" if owner else "<!-- moonmind-manual-only -->"

    async def explained() -> bool | None:
        listed = await service.list_issue_comments(repo=repository, issue_number=issue_number)
        if not listed.get("ok") or not isinstance(listed.get("comments"), list):
            return None
        return any(marker in str(comment.get("body") or "") for comment in listed["comments"])

    def stopped(summary: str) -> ToolResult:
        # Never label without the explanation: the label alone would hide the
        # issue from automation with no word on why or what a person must do.
        return ToolResult(status="FAILED", outputs={**outputs, "summary": summary})

    found = await explained()
    if found is None:
        return stopped(f"Could not read {issue_ref} comments before marking it manual-only.")
    if not found:
        body = "\n".join([
            f"MoonMind marked this issue `{GITHUB_MANUAL_ONLY_LABEL}`: its remaining work "
            "cannot be done by automation running in a Linux container.",
            "",
            f"**Why:** {manual_only['reason']}",
            "",
            "**Manual actions:**",
            *(f"- {action}" for action in manual_only["manualActions"]),
            "",
            f"Automatic issue selection skips this issue while the `{GITHUB_MANUAL_ONLY_LABEL}` "
            "label is present. Remove the label once the manual work is done or when "
            "automation should try again.",
            "",
            marker,
        ])
        created = await service.create_issue_comment(
            repo=repository, issue_number=issue_number, body=body
        )
        if not created.get("ok"):
            # A lost response is unknown, not failure: reconcile by the marker.
            if created.get("reasonCode") != "outcome_unknown" or not await explained():
                return stopped(
                    f"Could not post the manual-only explanation on {issue_ref}: "
                    f"{created.get('summary') or 'comment create failed'}"
                )
    await service.ensure_lifecycle_label(
        repo=repository,
        label=GITHUB_MANUAL_ONLY_LABEL,
        color="5319e7",
        description="Needs Windows, special hardware, or other work outside a Linux container",
    )
    added = await service.add_issue_labels(
        repo=repository, issue_number=issue_number, labels=[GITHUB_MANUAL_ONLY_LABEL]
    )
    if not added.get("ok"):
        return ToolResult(status="FAILED", outputs={
            **outputs,
            "summary": f"Could not label {issue_ref} manual-only: {added.get('summary') or 'label add failed'}",
        })
    return ToolResult(status="COMPLETED", outputs=outputs, completion_disposition="idle")


async def resolve_pull_request_target(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None = None,
    *,
    github_service_factory: Callable[[], GitHubService] = GitHubService,
) -> ToolResult:
    """Resolve one existing pull request into canonical publish-context values.

    Workflows that operate on an already published pull request (rather than
    creating one) need the same durable identity a publish step would emit:
    URL, exact head SHA, head branch, and base branch. Emitting them from a
    trusted tool keeps merge automation head-SHA-sensitive from the first cycle.
    """

    repository = _github_repository_slug(
        inputs.get("repository") or inputs.get("repo")
    )
    selector = _string(inputs.get("pullRequest") or inputs.get("pull_request"))
    if not repository:
        return ToolResult(
            status="FAILED",
            outputs={
                "summary": (
                    "Pull request target resolution requires a repository and a "
                    "pull request number, URL, or head branch."
                ),
            },
        )
    if not selector:
        # Best-effort continuation: a fresh search run carries no prior-work
        # PR selector. Report a successful skip so the workflow runner does
        # not treat an ordinary fresh run as a failure that stops
        # implementation and all remaining nodes.
        return ToolResult(
            status="COMPLETED",
            outputs={
                "repository": repository,
                "skipped": True,
                "summary": (
                    "No prior-work pull request selector was supplied; "
                    "existing-PR resolution skipped without failure."
                ),
            },
        )

    # Only the trusted workflow context may supply repository authority;
    # tool inputs and selectors cannot choose a credential or plan. Review-only
    # merge automation supplies its frozen authority; every other run reads
    # with the connection admitted for it (MoonLadderStudios/MoonMind#4010).
    if isinstance(context, Mapping) and "repositoryAuthority" in context:
        from moonmind.workflows.temporal.merge_automation_repository_access import (
            merge_automation_repository_token,
        )

        async with merge_automation_repository_token(
            context["repositoryAuthority"], repository=repository, operation="read"
        ) as github_token:
            return await _resolve_pull_request_target(
                repository=repository,
                selector=selector,
                credential={"github_token": github_token},
                github_service_factory=github_service_factory,
            )
    return await _resolve_pull_request_target(
        repository=repository,
        selector=selector,
        credential={"admitted_workflow_id": _admitted_repository_workflow(context)},
        github_service_factory=github_service_factory,
    )


async def _read_pull_request_with_token(
    service: GitHubService, *, repository: str, pr_number: int, github_token: str
) -> Any:
    headers = service._github_headers(github_token)
    async with httpx.AsyncClient(timeout=_GITHUB_ISSUE_FETCH_TIMEOUT_SECONDS) as client:
        response = await client.get(
            f"https://api.github.com/repos/{repository}/pulls/{pr_number}",
            headers=headers,
        )
        response.raise_for_status()
        return response.json()


async def _resolve_pull_request_target(
    *,
    repository: str,
    selector: str,
    credential: Mapping[str, str],
    github_service_factory: Callable[[], GitHubService],
) -> ToolResult:
    """Resolve and read the pull request with exactly one credential source.

    ``credential`` is either the review-only ``github_token`` or the
    ``admitted_workflow_id`` whose recorded connection both reads use; a
    connection that cannot read fails here and no ambient token is tried.
    """
    service = github_service_factory()
    resolution = await service.resolve_pull_request_selector(
        repo=repository, selector=selector, **credential
    )
    if not resolution.resolved or not resolution.pr_number:
        return ToolResult(
            status="FAILED",
            outputs={
                "repository": repository,
                "reasonCode": resolution.reason_code,
                "summary": resolution.summary,
            },
        )

    try:
        if "github_token" in credential:
            pr_data = await _read_pull_request_with_token(
                service,
                repository=repository,
                pr_number=resolution.pr_number,
                github_token=credential["github_token"],
            )
        else:
            pr_data = await service.read_pull_request(
                repository,
                f"https://github.com/{repository}/pull/{resolution.pr_number}",
                admitted_workflow_id=credential["admitted_workflow_id"],
            )
    except httpx.HTTPStatusError as exc:
        return ToolResult(
            status="FAILED",
            outputs={
                "repository": repository,
                "prNumber": resolution.pr_number,
                "summary": (
                    "GitHub pull request fetch failed with HTTP "
                    f"{exc.response.status_code}."
                ),
            },
        )
    except (httpx.TransportError, httpx.TimeoutException) as exc:
        return ToolResult(
            status="FAILED",
            outputs={
                "repository": repository,
                "prNumber": resolution.pr_number,
                "summary": (
                    "GitHub pull request fetch failed: "
                    f"{exc.__class__.__name__}."
                ),
            },
        )
    except Exception as exc:
        if "github_token" in credential:
            raise
        from moonmind.utils.logging import redact_sensitive_text

        return ToolResult(
            status="FAILED",
            outputs={
                "repository": repository,
                "prNumber": resolution.pr_number,
                "summary": (
                    "The admitted repository connection could not read pull "
                    f"request {repository}#{resolution.pr_number} "
                    f"({type(exc).__name__}: {redact_sensitive_text(str(exc))}); "
                    "no other GitHub credential is used."
                ),
            },
        )

    if not isinstance(pr_data, dict):
        return ToolResult(
            status="FAILED",
            outputs={
                "repository": repository,
                "prNumber": resolution.pr_number,
                "summary": "GitHub returned an unexpected pull request payload.",
            },
        )
    head = pr_data.get("head") if isinstance(pr_data.get("head"), dict) else {}
    base = pr_data.get("base") if isinstance(pr_data.get("base"), dict) else {}
    head_sha = _string(head.get("sha"))
    if not head_sha:
        return ToolResult(
            status="FAILED",
            outputs={
                "repository": repository,
                "prNumber": resolution.pr_number,
                "summary": "GitHub pull request payload has no head SHA.",
            },
        )
    # GitHub's pull-request lifecycle value, not a MoonMind workflow state.
    # It only gates open/closed validation here and is echoed back unchanged.
    provider_pr_state = _string(pr_data.get("state")).lower()
    merged = bool(pr_data.get("merged"))
    pr_url = _string(pr_data.get("html_url")) or (resolution.pr_url or "")
    if merged or provider_pr_state != "open":
        return ToolResult(
            status="FAILED",
            outputs={
                "repository": repository,
                "prNumber": resolution.pr_number,
                "pullRequestUrl": pr_url,
                "prState": "merged" if merged else provider_pr_state,
                "summary": (
                    f"Pull request {repository}#{resolution.pr_number} is not open; "
                    "there is nothing to review and merge."
                ),
            },
        )

    return ToolResult(
        status="COMPLETED",
        outputs={
            "repository": repository,
            "prNumber": resolution.pr_number,
            "pull_request_url": pr_url,
            "pullRequestUrl": pr_url,
            "head_sha": head_sha,
            "headSha": head_sha,
            "branch": _string(head.get("ref")),
            "push_base_ref": _string(base.get("ref")),
            "prState": provider_pr_state,
            "isDraft": bool(pr_data.get("draft")),
            "operator_summary": (
                f"Targeting pull request {pr_url} at head {head_sha[:12]}."
            ),
            "summary": (
                f"Resolved {repository}#{resolution.pr_number} at head {head_sha}."
            ),
        },
    )


_GITHUB_STATUS_ACTIONS = {
    # New-path lifecycle actions. No todo/ready/claiming label is required or
    # emitted: Available is the absence of a lifecycle status label. The
    # legacy "status: todo" value is retained history only and is never added
    # or removed by these transitions.
    "start": {"labelsToAdd": ["status: in-progress"], "labelsToRemove": [], "comment": True},
    "in_progress": {"labelsToAdd": ["status: in-progress"], "labelsToRemove": [], "comment": True},
    "code_review": {"labelsToAdd": ["status: code-review"], "labelsToRemove": ["status: in-progress"], "commentPullRequestUrl": True},
    "done": {"labelsToAdd": ["status: done"], "labelsToRemove": ["status: code-review"], "closeIssue": True},
    "recovery_needed": {"labelsToAdd": ["status: recovery-needed"], "labelsToRemove": ["status: in-progress"], "comment": True},
    "needs_attention": {"labelsToAdd": ["status: needs-attention"], "labelsToRemove": [], "comment": True},
    "available": {"labelsToAdd": [], "labelsToRemove": ["status: in-progress", "status: recovery-needed", "status: code-review", "status: needs-attention"], "comment": True},
}

# Legacy mode aliases map onto lifecycle transition targets. One shared policy
# entrypoint (github_issue_lifecycle.plan_transition) owns the decision; this
# table only routes historical tool modes to transition targets.
_GITHUB_STATUS_MODE_TO_TARGET = {
    "start": "to_in_progress",
    "in_progress": "to_in_progress",
    "code_review": "to_code_review",
    "done": "to_closed",
    "recovery_needed": "to_recovery_needed",
    "needs_attention": "to_needs_attention",
    "available": "to_available",
}


def _github_status_mode(inputs: Mapping[str, Any]) -> str:
    mode = _string(inputs.get("mode")).lower().replace(" ", "_")
    if mode:
        return mode
    target = _string(inputs.get("targetStatus")).lower().replace(" ", "_")
    return target or "start"


def _pull_request_url_from_artifact_path(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> str:
    artifact_path = _string(
        inputs.get("pullRequestArtifactPath")
        or inputs.get("pull_request_artifact_path")
    )
    if not artifact_path:
        return ""
    raw_path = Path(artifact_path).expanduser()
    candidate_paths: list[Path] = []
    if raw_path.is_absolute():
        candidate_paths.append(raw_path.resolve())
    else:
        for root in _repo_root_candidates(inputs, context):
            candidate = (root / raw_path).resolve()
            if candidate.is_relative_to(root):
                candidate_paths.append(candidate)
    for candidate in candidate_paths:
        if not candidate.exists() or not candidate.is_file():
            continue
        try:
            payload = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, Mapping):
            continue
        nested_pull_request = _mapping(payload.get("pullRequest") or payload.get("pull_request"))
        return _first_string(
            payload.get("pullRequestUrl"),
            payload.get("pull_request_url"),
            payload.get("prUrl"),
            payload.get("url"),
            nested_pull_request.get("url"),
        )
    return ""


def _local_json_artifact_from_path(
    *,
    artifact_path: str,
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    raw_path = Path(artifact_path).expanduser()
    candidate_paths: list[Path] = []
    if raw_path.is_absolute():
        candidate_paths.append(raw_path.resolve())
    else:
        for root in _repo_root_candidates(inputs, context):
            candidate = (root / raw_path).resolve()
            if candidate.is_relative_to(root):
                candidate_paths.append(candidate)
    for candidate in candidate_paths:
        if not candidate.exists() or not candidate.is_file():
            continue
        try:
            payload = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(payload, Mapping):
            return dict(payload)
    return None


def _assessment_verdict_from_artifact(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> tuple[str, bool, Mapping[str, Any] | None]:
    artifact_path = _string(
        inputs.get("assessmentArtifactPath")
        or inputs.get("assessment_artifact_path")
    )
    if not artifact_path:
        return "", True, None
    payload = _local_json_artifact_from_path(
        artifact_path=artifact_path,
        inputs=inputs,
        context=context,
    )
    if payload is None:
        return "", False, None
    verdict = _string(payload.get("verdict")).upper()
    return verdict, True, payload


def _normalize_assessment_verdict(value: Any) -> str:
    # Canonical implementation lives in assessment_verdict.py; this wrapper
    # keeps one verdict path for GitHub/Jira callers in this module.
    from moonmind.workflows.temporal.assessment_verdict import (
        normalize_verdict as _canonical_normalize,
    )

    return _canonical_normalize(value)


def _assessment_verdict_from_mapping(payload: Mapping[str, Any]) -> str:
    from moonmind.workflows.temporal.assessment_verdict import (
        verdict_from_mapping as _canonical_from_mapping,
    )

    return _canonical_from_mapping(payload)


def _assessment_verdict_from_text(value: Any) -> str:
    from moonmind.workflows.temporal.assessment_verdict import (
        verdict_from_text as _canonical_from_text,
    )

    return _canonical_from_text(value)


def _jira_assessment_verdict(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> tuple[str, bool, Mapping[str, Any] | None]:
    artifact_path = _string(
        inputs.get("assessmentArtifactPath")
        or inputs.get("assessment_artifact_path")
    )
    payload = None
    if artifact_path:
        artifact_verdict, artifact_available, payload = _assessment_verdict_from_artifact(
            inputs,
            context,
        )
        if artifact_available and artifact_verdict:
            return artifact_verdict, True, payload

    verdict = _assessment_verdict_from_mapping(inputs)
    if verdict:
        return verdict, True, payload

    previous_outputs = _mapping(
        inputs.get("previousOutputs")
        or inputs.get("previous_outputs")
        or (context or {}).get("previousOutputs")
        or (context or {}).get("previous_outputs")
    )
    verdict = _assessment_verdict_from_mapping(previous_outputs)
    if verdict:
        return verdict, True, payload
    for key in ("lastAssistantText", "assistantText", "summary", "operator_summary"):
        verdict = _assessment_verdict_from_text(previous_outputs.get(key))
        if verdict:
            return verdict, True, payload

    for key in ("lastAssistantText", "assistantText", "summary", "operator_summary"):
        verdict = _assessment_verdict_from_text(inputs.get(key))
        if verdict:
            return verdict, True, payload

    if artifact_path:
        return "", False, payload
    return "", True, payload


def _assessment_artifact_ref(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> str:
    """Return the durable artifact ref for the assessment verdict, if present.

    The assessment agent step publishes its structured verdict JSON to the
    MoonMind artifact store and surfaces the ref as ``assessmentArtifactRef``.
    That ref rides ``previousOutputs`` between steps, so downstream deterministic
    tools can read the verdict without sharing the agent's filesystem — the
    bridge-compatible channel that keeps working when agentic compute runs on an
    Omnigent host rather than a co-located worker volume.
    """

    previous_outputs = _mapping(
        inputs.get("previousOutputs")
        or inputs.get("previous_outputs")
        or (context or {}).get("previousOutputs")
        or (context or {}).get("previous_outputs")
    )
    for source in (inputs, previous_outputs, _mapping(context)):
        ref = _first_string(
            source.get("assessmentArtifactRef"),
            source.get("assessment_artifact_ref"),
        )
        if ref:
            return ref
    return ""


async def _read_json_artifact_by_ref(
    ref: str,
    context: Mapping[str, Any] | None,
    *,
    acceptance_projection: Mapping[str, Any] | None = None,
) -> Mapping[str, Any] | None:
    """Read a JSON artifact payload by ref using the injected artifact service.

    Returns ``None`` when no service is available (for example a fleet without an
    artifact binding, or unit tests) or the artifact cannot be read/parsed, so
    callers degrade to their other verdict sources instead of failing.
    """

    service = (context or {}).get("temporal_artifact_service")
    if service is None or not ref:
        return None
    owner = _admitted_repository_workflow(context)
    if acceptance_projection is not None and not owner:
        return None
    access = (
        ArtifactAccessContext.for_execution(owner, principal="system:agent_runtime")
        if owner
        else ArtifactAccessContext.for_service("system:agent_runtime")
    )
    try:
        _artifact, payload = await service.read(
            artifact_id=ref.removeprefix("artifact://"), access=access
        )
    except Exception:
        return None
    if acceptance_projection is not None:
        try:
            return hydrate_acceptance_projection(
                acceptance_projection, report_bytes=payload, report_ref=ref,
            )
        except (TypeError, ValueError):
            return None
    if isinstance(payload, Mapping):
        return payload
    try:
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode("utf-8")
        data = json.loads(payload)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, Mapping) else None


async def _augment_assessment_verdict_with_ref(
    base: tuple[str, bool, Mapping[str, Any] | None],
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> tuple[str, bool, Mapping[str, Any] | None]:
    """Fall back to the published assessment artifact ref when no verdict is found.

    The ref path can only UPGRADE a missing verdict to a real one; it never
    downgrades an existing ``(verdict, available)`` result, keeping behavior
    identical for in-flight runs that carry no ref. This is the bridge-compatible
    channel: it resolves via the artifact store, so it works even when the
    assessment ran on an Omnigent host whose workspace the tool cannot mount.

    Resilience: when the ref payload omits the declared ``verdict`` key but
    carries the agent's unanimous requirements / assistant text, normalize via
    the shared assessment-verdict module instead of returning unavailable for a
    minor schema difference.
    """

    verdict, available, source_payload = base
    if verdict:
        return verdict, True, source_payload
    ref = _assessment_artifact_ref(inputs, context)
    if ref:
        payload = await _read_json_artifact_by_ref(ref, context)
        if payload is None:
            return verdict, False, source_payload
        if payload is not None:
            ref_verdict = _normalize_assessment_verdict(payload.get("verdict"))
            if ref_verdict:
                return ref_verdict, True, payload
            try:
                from moonmind.workflows.temporal.assessment_verdict import (
                    normalize_assessment_payload,
                )
            except Exception:  # pragma: no cover - import guard
                normalize_assessment_payload = None  # type: ignore[assignment]
            if normalize_assessment_payload is not None:
                # Collect assistant text hints from compact previousOutputs so
                # text-recovered verdicts work without mounting the producer FS.
                assistant_hint = ""
                for source in (
                    _mapping(inputs.get("previousOutputs")),
                    _mapping(inputs.get("previous_outputs")),
                    _mapping((context or {}).get("previousOutputs")),
                    _mapping((context or {}).get("previous_outputs")),
                    inputs,
                    (context or {}),
                ):
                    for _k in (
                        "lastAssistantText",
                        "assistantText",
                        "summary",
                        "operator_summary",
                    ):
                        _v = source.get(_k)
                        if isinstance(_v, str) and _v.strip():
                            assistant_hint = _v
                            break
                    if assistant_hint:
                        break
                norm_verdict, _prov, _ev = normalize_assessment_payload(
                    payload,
                    assistant_text=assistant_hint,
                )
                if norm_verdict:
                    return norm_verdict, True, payload
    return verdict, available, source_payload


async def _resolve_jira_assessment_verdict(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> tuple[str, bool]:
    verdict, available, _payload = await _resolve_issue_assessment(inputs, context)
    return verdict, available


async def _resolve_issue_assessment(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> tuple[str, bool, Mapping[str, Any] | None]:
    """Resolve the issue-implement assessment verdict, preferring durable ref.

    Shared by Jira and GitHub flows. When ``assessmentArtifactRef`` is present,
    the durable artifact is read and preferred over compact
    ``previousOutputs.assessmentVerdict`` projections, which can go stale across
    replay / context restoration. Only when no usable durable verdict exists
    does resolution fall back to synchronous sources (local handoff file,
    compact mapping, free text). Histories carrying no ref behave identically
    to before. Return the resolved payload snapshot as well, so diagnostics and
    manual-only handling cannot lose evidence through a second artifact read.
    """

    ref = _assessment_artifact_ref(inputs, context)
    if ref:
        payload = await _read_json_artifact_by_ref(ref, context)
        if payload is not None:
            try:
                from moonmind.workflows.temporal.assessment_verdict import (
                    normalize_assessment_payload as _normalize_payload,
                )
            except Exception:  # pragma: no cover - import guard
                _normalize_payload = None  # type: ignore[assignment]
            if _normalize_payload is not None:
                assistant_hint = ""
                for source in (
                    _mapping(inputs.get("previousOutputs")),
                    _mapping(inputs.get("previous_outputs")),
                    _mapping((context or {}).get("previousOutputs")),
                    _mapping((context or {}).get("previous_outputs")),
                ):
                    for _k in (
                        "lastAssistantText",
                        "assistantText",
                        "summary",
                        "operator_summary",
                    ):
                        _v = source.get(_k)
                        if isinstance(_v, str) and _v.strip():
                            assistant_hint = _v
                            break
                    if assistant_hint:
                        break
                ref_verdict, _prov, _ev = _normalize_payload(
                    payload,
                    assistant_text=assistant_hint,
                )
                if ref_verdict:
                    return ref_verdict, True, payload
            else:
                ref_verdict = _normalize_assessment_verdict(
                    payload.get("verdict") if isinstance(payload, Mapping) else ""
                )
                if ref_verdict:
                    return ref_verdict, True, payload
        # Ref present but unreadable/unusable: fall through to sync sources so
        # a valid compact verdict can still proceed; ultimate unavailable is
        # decided by the sync path (which returns False when artifact path set).
    return await _augment_assessment_verdict_with_ref(
        _jira_assessment_verdict(inputs, context), inputs, context
    )


def _verification_verdict_from_payload(payload: Mapping[str, Any]) -> str:
    for key in (
        "verdict",
        "gateVerdict",
        "gate_verdict",
        "moonSpecVerdict",
        "moonspecVerdict",
        "verificationVerdict",
        "verification_verdict",
    ):
        verdict = _string(payload.get(key)).upper()
        if verdict:
            return verdict
    return ""


def _github_status_previous_outputs(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> dict[str, Any]:
    input_previous_outputs = _mapping(
        inputs.get("previousOutputs") or inputs.get("previous_outputs")
    )
    context_previous_outputs = _mapping(
        (context or {}).get("previousOutputs")
        or (context or {}).get("previous_outputs")
    )
    previous_outputs: dict[str, Any] = {}
    previous_outputs.update(context_previous_outputs)
    previous_outputs.update(input_previous_outputs)
    return previous_outputs


def _github_status_verification_payload_from_previous_outputs(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    previous_outputs = _github_status_previous_outputs(inputs, context)
    candidates = [
        inputs.get("verificationPayload"),
        inputs.get("verification_payload"),
        inputs.get("moonSpecVerify"),
        inputs.get("moonspec_verify"),
        previous_outputs.get("moonSpecVerify"),
        previous_outputs.get("moonspecVerify"),
        previous_outputs.get("moonspec_verify"),
    ]
    metadata = _mapping(previous_outputs.get("metadata"))
    candidates.extend(
        [
            metadata.get("moonSpecVerify"),
            metadata.get("moonspecVerify"),
            metadata.get("moonspec_verify"),
        ]
    )
    for candidate in candidates:
        payload = _mapping(candidate)
        if payload:
            return payload
    return None


def _github_status_verification_ref_from_previous_outputs(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> str:
    previous_outputs = _github_status_previous_outputs(inputs, context)
    metadata = _mapping(previous_outputs.get("metadata"))
    return _first_string(
        inputs.get("verificationArtifactRef"),
        inputs.get("verification_artifact_ref"),
        inputs.get("moonSpecVerifyArtifactRef"),
        inputs.get("moonspec_verify_artifact_ref"),
        previous_outputs.get("moonSpecVerifyArtifactRef"),
        previous_outputs.get("moonspecVerifyArtifactRef"),
        previous_outputs.get("moonspec_verify_artifact_ref"),
        previous_outputs.get("gateResultRef"),
        previous_outputs.get("gate_result_ref"),
        metadata.get("moonSpecVerifyArtifactRef"),
        metadata.get("moonspecVerifyArtifactRef"),
        metadata.get("moonspec_verify_artifact_ref"),
        metadata.get("gateResultRef"),
        metadata.get("gate_result_ref"),
    )


def _github_status_verification_verdict(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> tuple[str, bool]:
    artifact_path = _string(
        inputs.get("verificationArtifactPath")
        or inputs.get("verification_artifact_path")
    )
    if artifact_path:
        payload = _local_json_artifact_from_path(
            artifact_path=artifact_path,
            inputs=inputs,
            context=context,
        )
        if payload is not None:
            return _verification_verdict_from_payload(payload), True

    payload = _github_status_verification_payload_from_previous_outputs(
        inputs,
        context,
    )
    if payload is not None:
        return _verification_verdict_from_payload(payload), True

    if _github_status_verification_ref_from_previous_outputs(inputs, context):
        return "", False

    if not artifact_path:
        return "", True
    return "", False


async def _objective_verification_payload(
    inputs: Mapping[str, Any], context: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    """Resolve the existing verifier handoff without falling back from a bad ref.

    Initial assessment and assistant prose are never objective proof. A durable
    reference is authoritative over a stale local file or compact projection.
    """
    ref = _github_status_verification_ref_from_previous_outputs(inputs, context)
    payload = _github_status_verification_payload_from_previous_outputs(inputs, context)
    refs = _mapping(_mapping(payload).get("validatedRefs"))
    projection = refs.get("acceptanceProjection")
    if isinstance(projection, Mapping):
        report_ref = _string(projection.get("reportRef"))
        allowed_refs = {
            _string(value).removeprefix("artifact://")
            for value in (
                report_ref, _mapping(payload).get("gateResultRef"),
                _mapping(payload).get("sourceMoonSpecVerifyArtifactRef"),
            ) if value
        }
        if not report_ref or (ref and ref.removeprefix("artifact://") not in allowed_refs):
            return None
        return await _read_json_artifact_by_ref(
            report_ref, context, acceptance_projection=payload,
        )
    if ref:
        return await _read_json_artifact_by_ref(ref, context)
    if payload:
        return payload
    path = _string(inputs.get("verificationArtifactPath") or inputs.get("verification_artifact_path"))
    if path:
        return _local_json_artifact_from_path(artifact_path=path, inputs=inputs, context=context)
    return None


def _admitted_repository_workflow(context: Mapping[str, Any] | None) -> str:
    """The run whose recorded repository authority governs these reads.

    A child gate acting for its parent run names it; otherwise the owning
    Activity supplies it, never a tool's authored inputs.
    """
    admitted = _string(_mapping(context).get("admittedWorkflowId"))
    if admitted:
        return admitted
    if temporal_activity.in_activity():
        return temporal_activity.info().workflow_id
    return _string(_mapping(context).get("workflow_id"))


async def _read_bound_issue_pull_request(
    service: GitHubService, *, repository: str, url: str, issue_ref: str,
    head_sha: str, branch: str = "", admitted_workflow_id: str = "",
    propagate_read_errors: bool = False,
) -> tuple[Mapping[str, Any], str | None]:
    """Validate the existing publication owner's handoff against GitHub facts."""
    if not repository or not head_sha:
        return {}, "Resolve the published candidate repository and exact head before finalizing its issue"
    try:
        pr = await service.read_pull_request(
            repository, url, admitted_workflow_id=admitted_workflow_id
        )
    except Exception as exc:
        if propagate_read_errors:
            raise
        return {}, (
            "Read the matching GitHub pull request through the authorized "
            f"repository reader ({type(exc).__name__})"
        )
    head = _mapping(pr.get("head"))
    head_repository = _string(_mapping(head.get("repo")).get("full_name"))
    if (
        head.get("sha") != head_sha
        or (branch and head.get("ref") != branch)
        or head_repository.casefold() != repository.casefold()
    ):
        return {}, "The pull request does not match the current published candidate"
    text = f"{pr.get('title') or ''}\n{pr.get('body') or ''}"
    references = [issue_ref]
    if issue_ref.startswith(repository + "#"):
        number = issue_ref.rsplit("#", 1)[1]
        references.extend([f"#{number}", f"https://github.com/{repository}/issues/{number}"])
    if not any(
        re.search(r"(?<![\w/#-])" + re.escape(ref) + r"(?![\w-])", text, re.IGNORECASE)
        for ref in references
    ):
        return {}, "The confirmed pull request does not reference the current issue"
    return pr, None


@dataclass(frozen=True)
class _MergedUnverified:
    remaining_evidence: str
    merge_sha: str
    remaining_requirements: tuple[str, ...] = ()
    # Prerequisites are live GitHub observations, not revision-bound verifier
    # obligations. Record their current state in the claim summary and read it
    # again on retry rather than importing it into retained disclosure rows.
    recheckable_prerequisites: bool = False
    summary = (
        "The pull request merged into the completion target. Unverified criteria "
        "remain, so MoonMind withheld issue completion."
    )


def _disclosure_preview(
    source: str, section: str, merge_sha: str, *, recheckable_prerequisites: bool = False,
) -> _MergedUnverified:
    # Keep PR prose out of the decision. Redact before truncating so a split
    # credential cannot slip through, and leave the full report on the PR.
    text = " ".join(redact_comment_body(section).split())
    if len(text) > 500:
        text = text[:500].rstrip() + "…"
    requirements = tuple(
        redact_comment_body(line[2:].strip())[:300]
        for line in section.splitlines() if line.startswith("- ") and line[2:].strip()
    )[:20]
    return _MergedUnverified(
        f"{source}: {text}" if text else f"See {source}.", merge_sha, requirements,
        recheckable_prerequisites,
    )


async def _github_completion_dependency_requirements(
    service: GitHubService, *, repository: str, issue_number: int, issue: Mapping[str, Any],
    admitted_workflow_id: str | None = None,
) -> tuple[tuple[str, ...], bool]:
    """Return closure gaps and whether only confirmed completion blockers remain."""
    if (
        issue.get("number") != issue_number or "body" not in issue
        or not isinstance(issue["body"], (str, type(None)))
    ):
        return ("Current issue prerequisite declarations are unavailable.",), False
    lookup = PrerequisiteLookup()
    try:
        start = await check_prerequisites(
            issue=issue, repository=repository, github_service=service,
            lookup=lookup, include_completion=True,
            admitted_workflow_id=admitted_workflow_id,
        )
    except ValueError as exc:
        return (f"Prerequisite evidence unavailable: {redact_comment_body(str(exc))[:300]}",), False
    return tuple(
        f"Prerequisite {entry['repository']}#{entry['number']} must be satisfied before completion."
        for entry in (*start, *lookup.completion_dependencies)
    ), not start and bool(lookup.completion_dependencies)


async def _validate_post_merge_issue_handoff(
    service: GitHubService, *, repository: str, issue_ref: str,
    pull_request: Mapping[str, Any],
    expected_ref: str = "",
    admitted_workflow_id: str = "",
    retained_requirements: tuple[str, ...] = (),
    retained_verification_pending: bool = False,
) -> str | _MergedUnverified | None:
    """Validate an actual merge, independently of assessment/verification prose.

    Only the existing merge-automation Activity supplies this handoff. The
    remote merge must be for its exact tracked head, and the completion target
    must still contain that merge. Later merges onto the target are expected.
    """
    if pull_request.get("repo") != repository:
        return "The merged pull request repository does not match the issue"
    pr, reason = await _read_bound_issue_pull_request(
        service, repository=repository, url=_string(pull_request.get("url")),
        issue_ref=issue_ref, head_sha=_string(pull_request.get("headSha")),
        branch=_string(pull_request.get("headBranch")),
        admitted_workflow_id=admitted_workflow_id,
    )
    if reason:
        return reason
    if pr.get("number") != pull_request.get("number"):
        return "The merged pull request does not match the tracked pull request number"
    merge_commit = _string(pr.get("merge_commit_sha"))
    if pr.get("merged") is not True or pr.get("state") != "closed" or not merge_commit:
        return "GitHub has not confirmed the exact candidate was merged"
    # A merge proves source delivery, not every criterion of acceptance.
    # The immutable disclosure is revision-bound. Fail closed when a PR
    # promises disclosure but the evidence is unreadable or still outstanding.
    body = _string(pr.get("body"))
    _, marked, snapshot = body.partition("<!-- moonmind:unverified:start -->")
    promised = "MoonMind publishes the current Unverified criteria" in body
    try:
        disclosure = await service.read_pull_request_verification_disclosure(
            repository, _string(pull_request.get("url")),
            head_sha=_string(pull_request.get("headSha")),
            admitted_workflow_id=admitted_workflow_id,
        )
    except Exception:
        return "Unverified criteria: the merged candidate's current disclosure could not be read; preserve the issue for verification"
    if promised and disclosure is None and not retained_requirements:
        return "Unverified criteria: the promised disclosure for the merged revision is missing"
    # An outstanding check can coexist with confirmed delivery. Validate the
    # destination before distinguishing that case from a failed merge.
    # Workspaces record their publish base as a remote-tracking name
    # ("origin/main"); the remote branch is its short name.
    base_branch = _string(pull_request.get("baseBranch"))
    for prefix in ("refs/remotes/origin/", "refs/heads/", "origin/"):
        base_branch = base_branch.removeprefix(prefix)
    try:
        target = await service.read_repository_target(
            repository, expected_ref or (f"refs/heads/{base_branch}" if base_branch else ""),
            admitted_workflow_id=admitted_workflow_id,
        )
        if target.get("ref") != f"refs/heads/{_mapping(pr.get('base')).get('ref', '')}":
            return "The pull request merged into a different branch than the completion target"
        contained = target.get("revision") == merge_commit or await service.commit_is_ancestor(
            repository, merge_commit, _string(target.get("revision")),
            admitted_workflow_id=admitted_workflow_id,
        )
    except Exception as exc:
        return (
            "Re-read the merged completion target through the authorized repository "
            f"reader ({type(exc).__name__})"
        )
    if not contained:
        return "The completion target no longer contains the merge; verify its current content before finalizing the issue"
    if retained_verification_pending:
        return _disclosure_preview(
            "Retained verification obligations (repair proof unavailable)",
            "\n".join(f"- {row}" for row in retained_requirements)
            or "Exact accepted-repair proof of the original obligations is unavailable.",
            merge_commit,
        )
    if disclosure is None and retained_requirements:
        # An unmarked PR is not evidence of clearance when this exact
        # controlling claim already recorded unmet verification obligations.
        return _disclosure_preview(
            "Retained claim (current revision disclosure missing)",
            "\n".join(f"- {requirement}" for requirement in retained_requirements),
            merge_commit,
        )
    if disclosure:
        return _disclosure_preview(
            f"Verification comment for {pull_request['headSha']}", disclosure, merge_commit,
        )
    if marked and disclosure is None:
        section, end, _ = snapshot.partition("<!-- moonmind:unverified:end -->")
        return _disclosure_preview("PR description", section if end else "", merge_commit)
    # Even a fully verified candidate must not complete a ticket whose declared
    # prerequisites remain open. Bind any such gap to this exact confirmed merge
    # so the existing owner-checked native-closure reconciliation can retain it.
    issue_number = int(issue_ref.rsplit("#", 1)[1])
    try:
        read = await service.get_issue(
            repo=repository, issue_number=issue_number,
            admitted_workflow_id=admitted_workflow_id,
        )
        requirements, _ = await _github_completion_dependency_requirements(
            service, repository=repository, issue_number=issue_number,
            issue=_mapping(read.get("issue")) if read.get("ok") is True else {},
            admitted_workflow_id=admitted_workflow_id,
        )
    except Exception:
        requirements = ("Current issue prerequisite declarations are unavailable.",)
    if requirements:
        return _disclosure_preview(
            "Current issue prerequisites",
            "\n".join(f"- {requirement}" for requirement in requirements),
            merge_commit,
            recheckable_prerequisites=True,
        )
    return None


async def _reconcile_merged_unverified_issue(
    service: GitHubService, *, repository: str, issue_number: int,
    pull_request: Mapping[str, Any], reason: _MergedUnverified,
    context: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Retain the controlling claim's proof gap and repair only native closure.

    The validated merge and disclosure are not enough to override an independent
    close or hold. Confirm the existing claim points to this very PR before
    writing its same attempt marker, and recheck provider closure attribution
    after that durable write. No issue-label or retry-budget changes are made.
    """
    from dataclasses import replace

    receipt = (context or {}).get("issue_claim_receipt")
    if (
        not isinstance(receipt, ClaimReceipt)
        or (context or {}).get("verified_issue_claim") is not True
        or receipt.released or receipt.ownership_ended
        or receipt.repository.casefold() != repository.casefold()
        or receipt.issue_number != issue_number
    ):
        return {"ok": False, "reasonCode": "controlling_claim_unavailable"}
    prior = parse_attempt_comment(receipt.comment_body).handoff
    url = _string(pull_request.get("url"))
    head = _string(pull_request.get("headSha"))
    number = pull_request.get("number")
    if (
        prior is None or prior.operator_hold or prior.activity != ATTEMPT_ACTIVITY_AWAITING_REVIEW
        or prior.pr_url != url or (prior.pr_head and prior.pr_head != head)
        or not isinstance(number, int) or number <= 0
    ):
        return {"ok": False, "reasonCode": "claim_candidate_or_hold_changed"}
    binding = {"repo": repository, "issue_number": issue_number,
               "pr_number": number, "merge_sha": reason.merge_sha}
    try:
        observed = await service.read_issue_merge_closure(**binding)
        if not observed.get("ok"):
            return observed
        # Retain exact names where the authenticated report supplies bullet
        # rows. Sparse/legacy prose still yields a pointer to the full report.
        remaining = prior.remaining_requirements
        if not reason.recheckable_prerequisites:
            remaining = tuple(dict.fromkeys((
                *remaining,
                *(reason.remaining_requirements or (reason.remaining_evidence[:300],)),
            )))[:20]
        handoff = replace(
            prior, pr_head=head, next_action="verify", remaining_requirements=remaining,
            verification_summary=(
                f"Confirmed merge {reason.merge_sha}; {reason.remaining_evidence}"
            )[:1000],
        )
        store = IssueClaimStore()
        await publish_claim_comment(store, receipt, service, render_attempt_comment(handoff))
        updated = await store.get(receipt.owner)
        if updated is None or not await verify_claim(updated, service):
            return {"ok": False, "reasonCode": "controlling_claim_changed"}
        if observed.get("reasonCode") == "already_open":
            return observed
        return await service.reopen_issue_closed_by_merge(
            **binding, expected_closure_event_id=observed.get("closureEventId"),
        )
    except Exception as exc:
        # Keep the confirmed merge and original missing evidence visible even
        # if this follow-on repair cannot obtain/confirm its own authority.
        return {"ok": False, "reasonCode": "closure_reconciliation_unconfirmed",
                "errorType": type(exc).__name__}


def _github_status_pull_request_url(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> str:
    previous_outputs = _github_status_previous_outputs(inputs, context)
    previous_metadata = _mapping(previous_outputs.get("metadata"))
    publish_context = _mapping(previous_outputs.get("publishContext"))
    snake_publish_context = _mapping(previous_outputs.get("publish_context"))
    return _first_string(
        inputs.get("pullRequestUrl"),
        inputs.get("pull_request_url"),
        previous_outputs.get("pullRequestUrl"),
        previous_outputs.get("pull_request_url"),
        previous_outputs.get("prUrl"),
        previous_outputs.get("pr_url"),
        previous_metadata.get("pullRequestUrl"),
        previous_metadata.get("pull_request_url"),
        previous_metadata.get("prUrl"),
        previous_metadata.get("pr_url"),
        publish_context.get("pullRequestUrl"),
        publish_context.get("pull_request_url"),
        publish_context.get("prUrl"),
        publish_context.get("pr_url"),
        snake_publish_context.get("pullRequestUrl"),
        snake_publish_context.get("pull_request_url"),
        snake_publish_context.get("prUrl"),
        snake_publish_context.get("pr_url"),
        _pull_request_url_from_artifact_path(inputs, context),
    )


def _github_status_requires_verification(inputs: Mapping[str, Any]) -> bool:
    if "requireVerification" not in inputs:
        return True
    value = inputs.get("requireVerification")
    if isinstance(value, bool):
        return value
    if value is None:
        return True
    if isinstance(value, (int, float)):
        return value != 0
    normalized = str(value).strip().lower()
    if not normalized:
        return True
    return normalized not in {"0", "false", "no", "off"}


def _github_status_attempt_context(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Collect supplied validated attempt context for admission decisions.

    Forwards the top-level ``linkedAttempts`` history into the retry
    admission context so exhausted failures, cooldowns, lineage gaps, and
    operator holds supplied there reach ``derive_retry_state`` instead of
    being admitted as fresh.
    """
    collected: dict[str, Any] = {}
    for source in (inputs, _mapping((context or {}).get("previousOutputs")), context or {}):
        if not isinstance(source, Mapping):
            continue
        for key in (
            "hasUnresolvedActiveAttempt",
            "has_unresolved_active_attempt",
            "unresolvedActiveAttempt",
            "unresolved_active_attempt",
            "attemptContext",
            "attempt_context",
            "linkedAttempts",
            "linked_attempts",
        ):
            if key in source:
                value = source.get(key)
                if isinstance(value, Mapping):
                    collected.update(dict(value))
                else:
                    collected[key] = value
        nested = source.get("attemptContext", source.get("attempt_context"))
        if isinstance(nested, Mapping):
            for key in ("linkedAttempts", "linked_attempts"):
                if key in nested and key not in collected:
                    collected[key] = nested.get(key)
    return collected


def _github_admission_entrypoint(
    inputs: Mapping[str, Any],
    *,
    search_selected: bool = False,
) -> str:
    """Select the pinned admission entrypoint for one GitHub issue boundary call.

    Search-selected work, explicit implementation/orchestration, retries, and
    operator continuations invoke the same shared admission boundary with
    pinned identities (issue #4178). A caller-supplied entrypoint is honored
    only when it names that shared boundary. When no explicit entrypoint is
    supplied, trusted workflow signals select the real orchestration /
    continuation / retry call site: usable recovery handoff evidence means an
    operator continuation, retry linkage means a retry, and orchestration
    linkage means orchestration. Otherwise direct loads use explicit admission
    and search selections use search admission. There are no preset-name
    exemptions: an unknown entrypoint value falls back to the path default
    and the boundary itself rejects unknown entrypoints.
    """
    explicit = _string(
        inputs.get("entrypoint")
        or inputs.get("admissionEntrypoint")
        or inputs.get("admission_entrypoint")
    )
    if explicit in ENTRYPOINTS:
        return explicit
    previous = _mapping(inputs.get("previousOutputs"))
    for source in (inputs, previous):
        if not isinstance(source, Mapping):
            continue
        if _string(source.get("orchestrationRunId") or source.get("orchestration_run_id")):
            return ENTRYPOINT_ORCHESTRATION
        if _string(source.get("parentWorkflowId") or source.get("parent_workflow_id")):
            return ENTRYPOINT_ORCHESTRATION
        if source.get("nestedImplement") is True or source.get("nested_implement") is True:
            return ENTRYPOINT_ORCHESTRATION
    for source in (inputs, previous):
        if not isinstance(source, Mapping):
            continue
        stopped = source.get("predecessorStopped", source.get("predecessor_stopped"))
        usable = source.get("handoffUsable", source.get("handoff_usable"))
        if _truthy_like(stopped) and _truthy_like(usable):
            return ENTRYPOINT_CONTINUATION
        if _string(source.get("predecessorAttemptId") or source.get("predecessor_attempt_id")):
            return ENTRYPOINT_CONTINUATION
    for source in (inputs, previous):
        if not isinstance(source, Mapping):
            continue
        if _string(source.get("retryOf") or source.get("retry_of")):
            return ENTRYPOINT_RETRY
        if source.get("attemptRetry") is True or source.get("attempt_retry") is True:
            return ENTRYPOINT_RETRY
        linked = source.get("linkedAttempts", source.get("linked_attempts"))
        if isinstance(linked, list) and any(
            isinstance(item, Mapping)
            and _string(item.get("outcome")).lower()
            in {"failed", "abandoned", "released", "superseded"}
            for item in linked
        ):
            return ENTRYPOINT_RETRY
    return ENTRYPOINT_SEARCH if search_selected else ENTRYPOINT_EXPLICIT


def _truthy_like(value: Any) -> bool:
    if value is True:
        return True
    if isinstance(value, str) and value.strip().lower() in {"1", "true", "yes"}:
        return True
    if isinstance(value, Mapping):
        return bool(value)
    return False


def _github_admission_bundle(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Collect caller-supplied Req-1 evidence for the shared admission boundary.

    Sources are the trusted workflow input channel only (direct inputs,
    previous step outputs, and workflow context) — never discovery results or
    local caches. Absent evidence stays absent rather than becoming an empty
    owner set: ``admit_exact_issue`` treats missing bundle entries as no
    evidence, while an explicit ``reads_complete`` failure blocks admission as
    unknown evidence. Known upstream producers: the blocker check step emits
    ``blockingIssues`` for the later In Progress step, and resume/observation
    signals arrive as explicit workflow inputs.
    """
    previous = _mapping(inputs.get("previousOutputs"))
    context_previous = _mapping((context or {}).get("previousOutputs"))
    sources: tuple[Any, ...] = (inputs, previous, context_previous, context or {})

    def _first_list(*names: str) -> list[dict[str, Any]] | None:
        for source in sources:
            if not isinstance(source, Mapping):
                continue
            for name in names:
                value = source.get(name)
                if isinstance(value, list):
                    return [dict(item) for item in value if isinstance(item, Mapping)]
        return None

    def _first_mapping(*names: str) -> dict[str, Any] | None:
        for source in sources:
            if not isinstance(source, Mapping):
                continue
            for name in names:
                value = source.get(name)
                if isinstance(value, Mapping):
                    return dict(value)
        return None

    def _first_raw(*names: str) -> Any:
        for source in sources:
            if not isinstance(source, Mapping):
                continue
            for name in names:
                if name in source:
                    return source.get(name)
        return None

    bundle: dict[str, Any] = {}
    blockers = _first_list("blockingIssues", "blocking_issues", "blockers")
    if blockers is not None:
        bundle["blockers"] = blockers
    pr_identities = _first_list("prIdentities", "pr_identities", "pullRequests", "pull_requests")
    if pr_identities is not None:
        bundle["pr_identities"] = pr_identities
    retry_policy = _first_mapping("retryPolicy", "retry_policy")
    if retry_policy is not None:
        bundle["retry_policy"] = retry_policy
    reads_complete = _first_mapping("readsComplete", "reads_complete")
    if reads_complete is not None:
        bundle["reads_complete"] = reads_complete
    active_comments = _first_list("activeAttemptComments", "active_attempt_comments")
    if active_comments is not None:
        bundle["active_attempt_comments"] = active_comments
    contenders = _first_list("observedContenders", "observed_contenders")
    if contenders is not None:
        bundle["observed_contenders"] = contenders
    for key, names in (
        ("known_successor_attempt_id", ("knownSuccessorAttemptId", "known_successor_attempt_id")),
        ("released", ("released",)),
        ("superseded", ("superseded",)),
        ("operator_hold", ("operatorHold", "operator_hold")),
        ("contradictory_evidence", ("contradictoryEvidence", "contradictory_evidence")),
        ("own_attempt_id", ("attemptId", "attempt_id")),
    ):
        value = _first_raw(*names)
        if value is not None:
            bundle[key] = value
    return bundle


async def _github_live_comments_readable(
    *,
    repository: str,
    issue_number: int,
    github_service_factory: Callable[[], GitHubService] = GitHubService,
) -> dict[str, Any] | None:
    """Verify live issue-comment readability at the Activity boundary.

    Returns None when readability cannot be checked (no list method or no
    credential); callers keep the existing trusted-channel behavior in that
    case. Otherwise returns {ok, reasonCode, summary}: unreadable or
    incompletely paginated evidence must block admission as unknown rather
    than being interpreted as an empty owner set.
    """
    try:
        service = github_service_factory()
    except Exception:
        return None
    if not hasattr(service, "list_issue_comments"):
        return None
    try:
        listed = await service.list_issue_comments(repo=repository, issue_number=issue_number)
    except Exception as exc:
        return {"ok": False, "reasonCode": "outcome_unknown",
                "summary": f"Issue comment list result unknown: {exc}."}
    if not isinstance(listed, Mapping):
        return {"ok": False, "reasonCode": "outcome_unknown",
                "summary": "Issue comment list returned malformed evidence."}
    if listed.get("ok"):
        return {"ok": True, "reasonCode": "listed", "summary": str(listed.get("summary") or "listed")}
    code = str(listed.get("reasonCode") or "list_failed")
    if code in {"auth_unavailable", "denied"}:
        return None
    return {"ok": False, "reasonCode": code,
            "summary": str(listed.get("summary") or "Issue comment listing failed.")}


def _github_shared_admission_decision(
    *,
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
    repository: str,
    issue_number: int,
    issue: Mapping[str, Any] | None,
    search_selected: bool = False,
) -> Any:
    """Invoke the one shared exact-issue admission boundary (issue #4178).

    Forwards the pinned identity plus the full Req-1 evidence bundle collected
    from the trusted input channel. Callers keep their existing
    prerequisite/authority/readiness checks intact; this boundary only adds the
    shared ownership/conflict decision.
    """
    bundle = _github_admission_bundle(inputs, context)
    return admit_for_entrypoint(
        _github_admission_entrypoint(inputs, search_selected=search_selected),
        repository=repository,
        issue_number=issue_number,
        issue=issue,
        attempt_context=_github_status_attempt_context(inputs, context),
        blockers=bundle.get("blockers"),
        pr_identities=bundle.get("pr_identities"),
        retry_policy=bundle.get("retry_policy"),
        reads_complete=bundle.get("reads_complete"),
        active_attempt_comments=bundle.get("active_attempt_comments"),
    )


def _github_admission_claim_and_identity(
    *,
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
    repository: str,
    issue_number: int,
    settled: str,
    current_labels: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Plan the Req-2 advisory claim and Req-3 persist-once identity (issue #4178).

    Called on the eligible Available / Recovery-needed path BEFORE expensive
    assessment/implementation. Callers re-read after the announcement and
    immediately before launching work; prerequisite/authority/readiness checks
    stay intact. Claiming for assessment never authorizes changing blocked
    code or bypassing completion gates. The persist-once identity pins the
    selected issue + predecessor from the trusted input context so activity
    retry / workflow replay / failed-step recovery cannot silently substitute
    a different issue.
    """
    bundle = _github_admission_bundle(inputs, context)
    own_attempt_id = _string(bundle.get("own_attempt_id"))
    if not own_attempt_id:
        own_attempt_id = _string(
            _github_status_attempt_context(inputs, context).get("attemptId")
        ) or _string(
            _mapping(inputs.get("previousOutputs")).get("attemptId")
        )
    if not own_attempt_id:
        raise ValueError("claim_receipt_required: admission needs the persisted attempt identity")
    handoff = _github_brief_recovery_handoff(inputs, context)
    claim = announce_before_assessment(
        settled=settled,
        repository=repository,
        issue_number=issue_number,
        attempt_id=own_attempt_id,
        current_labels=list(current_labels or []),
        predecessor_stopped=handoff.get("predecessor_stopped"),
        handoff_usable=handoff.get("handoff_usable"),
    )
    persisted = persist_admission_identity(
        {
            "repository": repository,
            "issueNumber": issue_number,
            "predecessorAttemptId": _string(
                inputs.get("predecessorAttemptId")
                or inputs.get("predecessor_attempt_id")
                or _mapping(inputs.get("previousOutputs")).get("predecessorAttemptId")
            ),
        },
        _mapping(inputs.get("previousOutputs")).get("admittedIdentity")
        or _mapping((context or {}).get("previousOutputs")).get("admittedIdentity"),
    )
    return {"admissionClaim": claim, "admittedIdentity": persisted["identity"],
            "admissionPersisted": persisted}


def _brief_claim_stop(*, repository, issue_number, inputs, context):
    issue_ref = f"{repository}#{issue_number}"
    bundle = _github_admission_bundle(inputs, context)
    own_attempt_id = _string(bundle.get("own_attempt_id")) or _string(
        _mapping(inputs.get("previousOutputs")).get("attemptId")
    )
    if bundle.get("released") or bundle.get("superseded") or bundle.get(
        "known_successor_attempt_id"
    ) or bundle.get("operator_hold"):
        gate = should_stop_on_resume(
            own_attempt_id=own_attempt_id,
            released=bool(bundle.get("released")),
            superseded=bool(bundle.get("superseded")),
            known_successor_attempt_id=_string(bundle.get("known_successor_attempt_id")),
            operator_hold=bool(bundle.get("operator_hold")),
        )
        if gate["stop"]:
            return {
                "executed": False,
                "blocked": True,
                "reasonCode": str(gate.get("reasonCode") or "resume_blocked"),
                "summary": str(gate.get("summary") or "Resume blocked; claim not executed."),
                "issueRef": issue_ref,
            }
    if bundle.get("observed_contenders") or bundle.get("contradictory_evidence"):
        gate = contender_quiesce_decision(
            own_attempt_id=own_attempt_id,
            observed_contenders=bundle.get("observed_contenders"),
            operator_hold=bool(bundle.get("operator_hold")),
            contradictory_evidence=bool(bundle.get("contradictory_evidence")),
        )
        if gate["quiesce"]:
            return {
                "executed": False,
                "blocked": True,
                "reasonCode": str(gate.get("reasonCode") or "contender_observed"),
                "summary": str(gate.get("summary") or "Contender observed; claim not executed."),
                "issueRef": issue_ref,
            }
    return None


async def _execute_brief_admission_claim(
    *,
    repository: str,
    issue_number: int,
    settled: str,
    current_labels: Sequence[str] | None = None,
    claim: Mapping[str, Any],
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
    github_service_factory: Callable[[], GitHubService] = GitHubService,
) -> dict[str, Any]:
    """Serialize this attempt and reconcile its announcement before label writes."""
    receipt = (context or {}).get("issue_claim_receipt")
    if not isinstance(receipt, ClaimReceipt):
        return {"executed": False, "blocked": True, "reasonCode": "claim_receipt_required"}
    stopped = _brief_claim_stop(repository=repository, issue_number=issue_number, inputs=inputs, context=context)
    if stopped is not None:
        return stopped
    service = github_service_factory()
    store = IssueClaimStore()
    async with store.locked(receipt.owner) as row:
        if row.attempt_id != receipt.attempt_id:
            raise ActiveIssueClaimConflict("claim_changed: stale reservation cannot announce")
        receipt = ClaimReceipt.from_row(row)
        if (receipt.repository, receipt.issue_number) != (repository.casefold(), issue_number):
            raise ValueError("claim_changed: stale reservation cannot mutate a different candidate")
        listed = await service.list_issue_comments(repo=repository, issue_number=issue_number)
        if not listed.get("ok") or not isinstance(listed.get("comments"), list):
            return {"executed": False, "blocked": True, "reasonCode": "read_failure"}
        comment_id = inspect_claim_comments(receipt, listed["comments"])
        if not comment_id:
            # Validate before recording intent, then retain serialization across
            # the durable commit and remote write. A rejected pre-POST read can
            # abandon a fresh reservation; an older uncertain intent survives.
            await store.start_announcement(row)
            created = await service.create_issue_comment(repo=repository, issue_number=issue_number, body=receipt.comment_body)
            # Always reread, including a lost create acknowledgment. Never infer
            # absence from a transport error and issue a second create here.
            if not created.get("ok") and created.get("reasonCode") != "outcome_unknown":
                return {"executed": False, "blocked": True, "reasonCode": created.get("reasonCode", "claim_write_failed")}
            listed = await service.list_issue_comments(repo=repository, issue_number=issue_number)
            if not listed.get("ok") or not isinstance(listed.get("comments"), list):
                return {"executed": False, "blocked": True, "reasonCode": "read_failure"}
            comment_id = inspect_claim_comments(receipt, listed["comments"])
            if not comment_id:
                return {"executed": False, "blocked": True, "reasonCode": "claim_not_confirmed"}
        row.comment_id = comment_id
        result = await _apply_brief_claim_labels(
            repository=repository, issue_number=issue_number, settled=settled,
            current_labels=current_labels, claim=claim, inputs=inputs, context=context,
            github_service_factory=github_service_factory,
        )
        if not result.get("blocked"):
            # Recheck contenders after mutation, not just before it.
            if not await verify_claim(ClaimReceipt.from_row(row), service):
                raise ValueError("claim_not_confirmed: announcement disappeared")
            row.confirmed = True
        return result


async def _prepare_github_issue_claim(*, inputs, context, repository, issue_number, service, verification_subject=None):
    from moonmind.workflows.temporal.github_issue_claim_lease import (
        blocks_new_work,
        reservation_status,
        with_lease,
    )
    owner = claim_owner(context)
    existing = (context or {}).get("issue_claim_receipt") or await IssueClaimStore().for_execution(owner)
    if existing:
        if (existing.repository, existing.issue_number) != (repository.casefold(), issue_number):
            raise ValueError("substitution_denied: execution already selected a different issue")
        return existing
    pending_publication = await IssueClaimStore().pending_publication_for_issue(repository, issue_number)
    if pending_publication is not None:
        raise ActiveIssueClaimConflict(
            "publication_review_pending: accepted candidate awaits status recovery",
            evidence={"reasonCode": "publication_review_pending", "owner": pending_publication.owner,
                "prUrl": pending_publication.finalization_json["publication"]["prUrl"]},
        )
    actor = await service.issue_claim_actor(repo=repository)
    if not actor.get("ok"):
        raise ValueError("claim_actor_unavailable: authenticated GitHub poster could not be verified")
    # A random ID is persisted before any side effect and never taken from inputs.
    attempt_id = new_attempt_id(repository=repository, issue_number=issue_number)
    handoff = _github_attempt_handoff_for_transition(
        mode="start", repository=repository, issue_number=issue_number,
        inputs={**inputs, "attemptId": attempt_id, "workflowId": owner},
        context=context, pull_request_url="",
    )
    comments = await read_claim_comments(service, repository, issue_number)
    prior_attempts = [(comment, parse_attempt_comment(comment.get("body"))) for comment in comments]
    prior_attempts = [(comment, parsed) for comment, parsed in prior_attempts if parsed.status != "no_marker"]
    # Carry portable lineage into a fresh ID instead of resetting its budget.
    if prior_attempts and not any(
        blocks_new_work(reservation_status(parsed, comment))
        for comment, parsed in prior_attempts
    ):
        from dataclasses import replace

        from moonmind.workflows.temporal.activities.github_issue_reconciliation_activities import (
            _trusted_posters,
        )
        from moonmind.workflows.temporal.github_issue_attempts import (
            reconstruct_from_comments,
        )

        trusted = _trusted_posters(service=service) + [str((comment.get("user") or {}).get("login") or "")
            for comment in comments if str((comment.get("user") or {}).get("id")) == actor["actorId"]
            or comment.get("author_association") in {"OWNER", "MEMBER", "COLLABORATOR"}]
        # A real clock here enforces the portable back-off a runtime-unavailable
        # attempt recorded, so a deployment that cannot launch rotates past the
        # candidate instead of re-announcing on it every scheduled tick.
        # Only this deployment's authenticated account can post a retry reset
        # that counts; collaborators are trusted for provenance, not resets.
        lineage = reconstruct_from_comments(comments, expected_repository=repository,
            expected_issue_number=issue_number, trusted_posters=trusted, max_attempts=handoff.retry_allowance,
            now_epoch=_time.time(), reset_authorizer_id=actor["actorId"])
        if lineage.outcome != "reconstructed":
            # The retry explanation (allowance, charged attempts and outcomes,
            # unfinished accounting) is what makes a budget rejection actionable.
            raise ActiveIssueClaimConflict("retry_lineage_blocks_admission", evidence={
                "reasonCode": lineage.reason_code, "source": "github_comments",
                **({"retry": lineage.retry} if lineage.retry else {})})
        comment, prior = prior_attempts[-1]
        handoff = replace(handoff, predecessor_attempt_id=prior.attempt_id,
            predecessor_comment_id=str(comment["id"]), retry_remaining=lineage.retry_remaining,
            retry_history=tuple(parsed.attempt_id for _, parsed in prior_attempts))
    if verification_subject:
        if (handoff.predecessor_attempt_id != verification_subject.get("attemptId")
            or (repository.casefold(), issue_number) != (verification_subject.get("repository"), verification_subject.get("issueNumber"))):
            raise ActiveIssueClaimConflict("merged_verification_lineage_changed", evidence={"reasonCode": "merged_verification_lineage_changed"})
        from dataclasses import replace
        handoff = replace(handoff, next_action="verify",
            remaining_requirements=tuple(verification_subject["remainingRequirements"]),
            pr_url=verification_subject["prUrl"], pr_head=verification_subject["headSha"],
            pr_base=verification_subject["baseRef"].removeprefix("refs/heads/"))
    handoff = with_lease(handoff)
    values = dict(owner=owner, repository=repository,
        issue_number=issue_number, attempt_id=attempt_id, actor_id=actor["actorId"],
        comment_body=render_attempt_comment(handoff))
    # Remote attempts survive deployment replacement and may have no local SQL
    # receipt or in-progress label. Check the same authoritative comment rules
    # before reserving this candidate so a search can continue without effects.
    await verify_claim(ClaimReceipt(**values, comment_id=None, confirmed=False,
        pending_comment_body=None, released=False), service)
    # A local receipt is a cache of GitHub ownership. Its expired lease must
    # not block a new consumer that sees the same expired comment remotely.
    store = IssueClaimStore()
    prior = await store.active_for_issue(repository, issue_number)
    if prior is not None:
        # A migration or another authorized owner can retire the GitHub
        # reservation without updating this deployment's cached comment.
        # Bind the fresh remote evidence to the cached attempt and poster;
        # a missing comment or changed identity grants no release authority.
        observed = [
            (comment, parsed.handoff)
            for comment, parsed in prior_attempts
            if parsed.handoff is not None and parsed.attempt_id == prior.attempt_id
        ]
        if len(observed) == 1:
            comment, remote = observed[0]
            if (
                remote.repository.casefold() == prior.repository
                and remote.issue_number == prior.issue_number
                and str((comment.get("user") or {}).get("id")) == prior.actor_id
                and (not prior.comment_id or str(comment.get("id")) == prior.comment_id)
                and not blocks_new_work(
                    reservation_status(parse_attempt_comment(comment.get("body")), comment)
                )
            ):
                # Preserve the receipt and pending bookkeeping; end only the
                # reservation whose retirement GitHub has confirmed.
                await store.end_ownership(
                    prior.owner, prior.attempt_id, reason="reservation_expired"
                )
    return await IssueClaimStore().prepare(**values, verification_subject=verification_subject)


async def _apply_brief_claim_labels(
    *, repository: str, issue_number: int, settled: str,
    current_labels: Sequence[str] | None = None, claim: Mapping[str, Any],
    inputs: Mapping[str, Any], context: Mapping[str, Any] | None,
    github_service_factory: Callable[[], GitHubService] = GitHubService,
) -> dict[str, Any]:
    """Execute the Req-2 advisory claim write and re-read (issue #4178).

    The brief path announces a stable attempt and applies in-progress BEFORE
    expensive assessment/implementation, then re-reads after the announcement.
    Prerequisite/authority/readiness checks stay intact: contender and resume
    observations block the write, readiness gates the label mutation, and a
    failed re-read blocks launching work on unknown evidence. The mutation is
    the planned add-before-remove ops from ``announce_before_assessment``;
    read-back mismatch is recorded honestly (unfenced race) without claiming
    exclusivity.
    """
    issue_ref = f"{repository}#{issue_number}"
    mutation = _mapping(claim.get("mutation"))
    labels_to_add = [str(item) for item in _list(mutation.get("labelsToAdd")) if _string(item)]
    labels_to_remove = [
        str(item) for item in _list(mutation.get("labelsToRemove")) if _string(item)
    ]
    if not labels_to_add and not labels_to_remove:
        reread_data, reread_error = await _fetch_github_issue(
            repository=repository,
            issue_number=issue_number,
            github_service_factory=github_service_factory,
        )
        if reread_data is None:
            return {
                "executed": False,
                "blocked": True,
                "reasonCode": "read_failure",
                "summary": (
                    f"Advisory claim for {issue_ref} has no label change but the "
                    f"re-read failed ({reread_error or 'unknown'}); unknown evidence "
                    "blocks launching work."
                ),
                "issueRef": issue_ref,
            }
        reread_issue = _github_issue_payload(reread_data, repository)
        return {
            "executed": True,
            "blocked": False,
            "reasonCode": "already_applied",
            "summary": f"Advisory claim for {issue_ref} already applied; re-read confirmed.",
            "issueRef": issue_ref,
            "appliedActions": [],
            "rereadLabels": reread_issue.get("labels"),
            "rereadSettled": interpret_issue(reread_issue).settled,
            "rereadOk": True,
        }
    service = github_service_factory()
    if hasattr(service, "check_issue_label_readiness"):
        try:
            readiness = await service.check_issue_label_readiness(
                repo=repository, issue_number=issue_number, required_labels=labels_to_add
            )
        except Exception as exc:
            return {
                "executed": False,
                "blocked": True,
                "reasonCode": "readiness_failed",
                "summary": f"Advisory claim readiness check failed for {issue_ref}: {exc}.",
                "issueRef": issue_ref,
            }
        if isinstance(readiness, Mapping) and not readiness.get("ready"):
            return {
                "executed": False,
                "blocked": True,
                "reasonCode": str(readiness.get("reasonCode") or "readiness_failed"),
                "summary": str(
                    readiness.get("summary")
                    or f"Advisory claim readiness failed for {issue_ref}."
                ),
                "issueRef": issue_ref,
                "readiness": dict(readiness),
            }
    applied: list[str] = []
    warnings: list[str] = []
    for label in labels_to_add:
        try:
            result = await service.add_issue_labels(
                repo=repository, issue_number=issue_number, labels=[label]
            )
        except Exception as exc:
            return {
                "executed": False,
                "blocked": True,
                "reasonCode": "claim_write_failed",
                "summary": f"Advisory claim label add failed for {issue_ref}: {exc}.",
                "issueRef": issue_ref,
                "appliedActions": applied,
            }
        if not (isinstance(result, Mapping) and result.get("ok")):
            code = _string(result.get("reasonCode") if isinstance(result, Mapping) else "")
            summary = _string(result.get("summary") if isinstance(result, Mapping) else "")
            if code == "outcome_unknown" and await _github_issue_label_present(
                repository=repository, issue_number=issue_number, label=label,
                github_service_factory=github_service_factory,
            ) is True:
                applied.append(f"add_label:{label}")
                warnings.append(f"Label add for {label} confirmed on read-back after an ambiguous response.")
                continue
            return {
                "executed": False,
                "blocked": True,
                "reasonCode": code or "claim_write_failed",
                "summary": summary or f"Advisory claim label add denied for {issue_ref}.",
                "issueRef": issue_ref,
                "appliedActions": applied,
            }
        applied.append(f"add_label:{label}")
    for label in labels_to_remove:
        try:
            result = await service.remove_issue_label(
                repo=repository, issue_number=issue_number, label=label
            )
        except Exception as exc:
            return {
                "executed": False,
                "blocked": True,
                "reasonCode": "claim_write_failed",
                "summary": f"Advisory claim label remove failed for {issue_ref}: {exc}.",
                "issueRef": issue_ref,
                "appliedActions": applied,
            }
        if not (isinstance(result, Mapping) and result.get("ok")):
            # A failed removal after a successful add leaves the destination
            # applied; report honestly without rolling back shared state.
            code = _string(result.get("reasonCode") if isinstance(result, Mapping) else "")
            summary = _string(result.get("summary") if isinstance(result, Mapping) else "")
            if code == "outcome_unknown" and await _github_issue_label_present(
                repository=repository, issue_number=issue_number, label=label,
                github_service_factory=github_service_factory,
            ) is False:
                applied.append(f"remove_label:{label}")
                warnings.append(f"Label remove for {label} confirmed on read-back after an ambiguous response.")
                continue
            reread_data, _ = await _fetch_github_issue(
                repository=repository,
                issue_number=issue_number,
                github_service_factory=github_service_factory,
            )
            reread_labels: list[str] = []
            reread_settled = settled
            if reread_data is not None:
                reread_issue = _github_issue_payload(reread_data, repository)
                reread_labels = [str(item) for item in reread_issue.get("labels") or []]
                try:
                    reread_settled = interpret_issue(reread_issue).settled
                except Exception:
                    # Keep the pre-write settled value: a failed
                    # reinterpretation must not mask the remove failure.
                    pass
            return {
                "executed": True,
                "blocked": True,
                "reasonCode": code or "claim_remove_failed",
                "summary": summary or f"Advisory claim removal failed for {issue_ref}.",
                "issueRef": issue_ref,
                "appliedActions": applied,
                "rereadLabels": reread_labels,
                "rereadSettled": reread_settled,
                "rereadOk": reread_data is not None,
            }
        applied.append(f"remove_label:{label}")
    reread_data, reread_error = await _fetch_github_issue(
        repository=repository,
        issue_number=issue_number,
        github_service_factory=github_service_factory,
    )
    if reread_data is None:
        return {
            "executed": True,
            "blocked": True,
            "reasonCode": "read_failure",
            "summary": (
                f"Advisory claim for {issue_ref} applied {applied} but the re-read "
                f"failed ({reread_error or 'unknown'}); unknown evidence blocks "
                "launching work."
            ),
            "issueRef": issue_ref,
            "appliedActions": applied,
            "rereadOk": False,
        }
    reread_issue = _github_issue_payload(reread_data, repository)
    try:
        reread_settled = interpret_issue(reread_issue).settled
    except Exception:
        reread_settled = settled
    if reread_settled != "in_progress":
        return {
            "executed": True,
            "blocked": True,
            "reasonCode": "claim_not_confirmed",
            "summary": (
                f"Advisory claim for {issue_ref} applied {applied} but the re-read "
                f"settled as {reread_settled!r}; the in-progress claim was not "
                "confirmed, so work does not launch."
            ),
            "issueRef": issue_ref,
            "appliedActions": applied,
            "rereadLabels": reread_issue.get("labels"),
            "rereadSettled": reread_settled,
            "rereadOk": True,
        }
    return {
        "executed": True,
        "blocked": False,
        "reasonCode": "claim_executed",
        "warnings": warnings,
        "summary": (
            f"Announced attempt for {issue_ref} and applied in-progress before "
            "assessment; re-read after the announcement. GitHub offers no "
            "conditional ownership acquisition, so the remaining check-to-write "
            "race stays unfenced."
        ),
        "issueRef": issue_ref,
        "appliedActions": applied,
        "rereadLabels": reread_issue.get("labels"),
        "rereadSettled": reread_settled,
        "rereadOk": True,
    }


def _github_recandidate_context(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Collect the trusted recandidate gate signals for the search path (Req 4).

    A search may consider another candidate only after its own abandoned
    announcement and writers are conclusively settled. Absent signals mean an
    ordinary first selection; present-but-unsettled signals block recandidacy.
    """
    for source in (inputs, _mapping(inputs.get("previousOutputs")),
                   _mapping((context or {}).get("previousOutputs"))):
        if not isinstance(source, Mapping):
            continue
        if "ownAnnouncementAbandoned" in source or "own_announcement_abandoned" in source:
            abandoned = source.get("ownAnnouncementAbandoned", source.get("own_announcement_abandoned"))
            settled_writers = source.get("writersSettled", source.get("writers_settled"))
            return {
                "own_announcement_abandoned": abandoned is True,
                "writers_settled": settled_writers is True,
                "present": True,
            }
    return {"present": False}


def _github_child_attempt_gate(
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Enforce the Req-6 ownership handoff for remediation/review children.

    Internal child retries share the controlling issue attempt; a legitimate
    review wait is not a disappeared owner. Existing-PR repair requires an
    admitted route plus an exact PR target, never fresh permission from a
    code-review label. Returns None when the caller is not a child activity.
    """
    child_kind = _string(inputs.get("childKind") or inputs.get("child_kind"))
    if not child_kind:
        return None
    bundle = _github_admission_bundle(inputs, context)
    # Controlling-attempt sourcing fallback chain (Req 6): explicit
    # controlling id first, then the shared attempt id from the trusted
    # channel (direct inputs, previous outputs, workflow context), then
    # attempt ids carried in previous/context outputs. The first non-empty
    # value wins; an empty chain denies the handoff.
    previous = _mapping(inputs.get("previousOutputs"))
    context_previous = _mapping((context or {}).get("previousOutputs"))
    controlling = (
        _string(bundle.get("own_attempt_id"))
        or _string(
            inputs.get("controllingAttemptId") or inputs.get("controlling_attempt_id")
        )
        or _string(
            previous.get("controllingAttemptId")
            or previous.get("controlling_attempt_id")
            or previous.get("attemptId")
            or previous.get("attempt_id")
        )
        or _string(
            context_previous.get("controllingAttemptId")
            or context_previous.get("controlling_attempt_id")
            or context_previous.get("attemptId")
            or context_previous.get("attempt_id")
        )
        or _string((context or {}).get("controllingAttemptId"))
    )
    pr_url = _string(
        inputs.get("pullRequestUrl") or inputs.get("pull_request_url") or inputs.get("prUrl")
    ) or _string((_github_status_pull_request_url(inputs, context) or ""))
    decision = child_attempt_context(controlling, child_kind=child_kind, pr_url=pr_url)
    return {"childKind": child_kind, "controllingAttemptId": controlling,
            "prUrl": pr_url, "decision": decision}


def _github_status_transition_reason(
    mode: str,
    inputs: Mapping[str, Any],
    issue_ref: str,
) -> str:
    explicit = _string(inputs.get("reason") or inputs.get("transitionReason") or inputs.get("transition_reason"))
    if explicit:
        return explicit
    defaults = {
        "start": f"Admitted implementation attempt for {issue_ref}.",
        "in_progress": f"Continuing active attempt for {issue_ref}.",
        "code_review": f"Publishing verified implementation for {issue_ref}.",
        "done": f"Applying authorized completion policy for {issue_ref}.",
        "recovery_needed": f"Recording portable continuation handoff for {issue_ref}.",
        "needs_attention": f"Recording required intervention for {issue_ref}.",
        "available": f"Releasing lifecycle status with terminal proof for {issue_ref}.",
    }
    return defaults.get(mode, f"Lifecycle transition for {issue_ref}.")


def _github_status_lifecycle_comment(*, mode: str, issue_ref: str) -> str:
    """Render attempt evidence for the lifecycle mode that just applied.

    Each terminal mode leaves its own disposition and next action instead of
    a shared started-implementation claim.

    Retained for backward compatibility; the trusted Activity path now
    publishes the versioned bounded handoff from
    ``moonmind.workflows.temporal.github_issue_attempts`` (which embeds
    these same readable summaries plus machine-readable metadata).
    """
    comments = {
        "start": f"MoonMind started implementation for {issue_ref}.",
        "in_progress": f"MoonMind started implementation for {issue_ref}.",
        "recovery_needed": (
            f"MoonMind recorded a continuation handoff for {issue_ref}; "
            "resume from the preserved work instead of starting fresh."
        ),
        "needs_attention": (
            f"MoonMind flagged {issue_ref} as needing attention; "
            "operator resolution is required before automatic work continues."
        ),
        "available": (
            f"MoonMind released {issue_ref} to available with terminal proof; "
            "it is eligible for fresh admission."
        ),
    }
    return comments.get(mode, f"MoonMind updated lifecycle status for {issue_ref}.")


def _github_attempt_handoff_for_transition(
    *,
    mode: str,
    repository: str,
    issue_number: int,
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
    pull_request_url: str,
    assessment_verdict: str = "",
    verification_summary: str = "",
) -> Any:
    """Build the bounded portable handoff for one lifecycle transition.

    The real Activity/adapter path publishes this record (readable summary
    plus machine-readable metadata) instead of plain prose. All fields are
    bounded and redacted at render time; local workflow links stay optional
    diagnostics and are never the sole recoverability evidence.
    """
    import os as _os

    previous = _mapping((context or {}).get("previousOutputs"))
    receipt = (context or {}).get("issue_claim_receipt")
    admitted = (
        parse_attempt_comment(receipt.comment_body).handoff
        if isinstance(receipt, ClaimReceipt)
        else None
    )
    if admitted and (admitted.repository.casefold(), admitted.issue_number) != (
        repository.casefold(),
        issue_number,
    ):
        raise ValueError("substitution_denied: handoff targets another issue")
    retained = admitted.to_dict() if admitted else {}
    # Identity and lineage belong to the durable claim, not stale tool inputs.
    identity_keys = {
        "attemptId",
        "workflowId",
        "runId",
        "deploymentId",
        "predecessorAttemptId",
        "predecessorCommentId",
    }
    # Activity/outcome and next action are transition decisions. Other omitted
    # evidence must survive sparse status updates of this same attempt.
    for key in (
        "activity",
        "outcome",
        "nextAction",
        "writersStopped",
        "pendingDisposition",
    ):
        retained.pop(key, None)

    evidence_sources = (
        inputs,
        _mapping(inputs.get("previousOutputs")),
        previous,
        retained,
    )

    def _first(*keys: str, default: Any = "") -> Any:
        if admitted and keys[0] in identity_keys:
            return retained.get(keys[0], default)
        for source in evidence_sources:
            for key in keys:
                value = source.get(key)
                if isinstance(value, (bool, int, float, list, tuple)):
                    return value
                if _string(value):
                    return value
        return default

    def _bound_field(
        reference: str,
        reference_keys: tuple[str, ...],
        *keys: str,
    ) -> str:
        retained_reference = _first_string(
            *(retained.get(key) for key in reference_keys)
        )
        for index, source in enumerate(evidence_sources):
            source_reference = _first_string(
                *(source.get(key) for key in reference_keys)
            )
            if source_reference:
                if source_reference != reference:
                    continue
            elif index > 0 and reference != retained_reference:
                # Historical evidence without a reference cannot prove a
                # replacement candidate. Current inputs may supply a revision
                # alone, but older evidence needs its own matching reference.
                continue
            # Shared head aliases belong only to a reference supplied alongside
            # them, never to an unnamed retained PR or branch. Specific SHA
            # fields can still update their own retained candidate directly.
            # The resolved URL argument may come from historical metadata and
            # therefore supplies no current-input revision provenance.
            value = _first_string(
                *(
                    source.get(key)
                    for key in keys
                    if source_reference or key not in {"headSha", "head_sha"}
                )
            )
            if value:
                return value
        return ""

    explicit_attempt = _string(_first("attemptId", "attempt_id"))
    workflow_id = _string(_first("workflowId", "workflow_id", "workflowID"))
    run_id = _string(_first("runId", "run_id"))
    attempt_id = explicit_attempt or new_attempt_id(
        repository=repository,
        issue_number=issue_number,
        workflow_id=workflow_id,
        run_id=run_id,
    )
    explicit_deployment = _string(
        _first("deploymentId", "deployment_id", "installationId", "installation_id")
    )
    deployment_id = resolve_installation_id(explicit_deployment) or resolve_installation_id(
        _os.getenv("MOONMIND_INSTALLATION_ID")
    )
    if not deployment_id:
        # Activity-boundary persistence: stable across restart/retry.
        # Explicit inputs and env take precedence; this path only runs
        # when the deployment has not configured an identity yet.
        try:
            deployment_id = get_or_create_installation_id()
        except Exception:
            deployment_id = "inst-unconfigured"
    pr_reference_keys = ("prUrl", "pr_url", "pullRequestUrl", "pull_request_url")
    pr_url = pull_request_url or _string(_first(*pr_reference_keys))
    pr_head = _bound_field(
        pr_url,
        pr_reference_keys,
        "prHead",
        "pr_head",
        "headSha",
        "head_sha",
    )
    pr_base = _bound_field(
        pr_url,
        pr_reference_keys,
        "prBase",
        "pr_base",
        "baseBranch",
        "base_branch",
        "base",
    )
    branch_reference_keys = ("savedBranch", "saved_branch", "branch")
    saved_branch = _string(_first(*branch_reference_keys))
    saved_sha = _bound_field(
        saved_branch,
        branch_reference_keys,
        "savedSha",
        "saved_sha",
        "headSha",
        "head_sha",
    )
    writers_stopped_raw = _first("writersStopped", "writers_stopped", default=False)
    writers_stopped = bool(
        writers_stopped_raw is True
        or (isinstance(writers_stopped_raw, str) and writers_stopped_raw.strip().lower() in {"1", "true", "yes"})
    )
    if mode in {"recovery_needed", "needs_attention", "available", "done"} and _truthy_terminal_proof(inputs):
        writers_stopped = True
    operator_hold_raw = _first("operatorHold", "operator_hold", "holdIntent", "hold_intent", default=False)
    operator_hold = bool(
        operator_hold_raw is True
        or (isinstance(operator_hold_raw, str) and operator_hold_raw.strip().lower() in {"1", "true", "yes", "hold"})
    )
    remaining = _first("remainingRequirements", "remaining_requirements", default=[])
    if isinstance(remaining, str):
        remaining = [remaining]
    retry_history = _first("retryHistory", "retry_history", default=[])
    if isinstance(retry_history, str):
        retry_history = [retry_history]
    if admitted:
        # Admission records predecessor IDs here. New progress extends that
        # evidence without erasing it or changing the controlling identity.
        retry_history = list(
            dict.fromkeys(
                _string(item)
                for item in (*admitted.retry_history, *_list(retry_history))
                if _string(item)
            )
        )
    try:
        retry_allowance = int(_first("retryAllowance", "retry_allowance", default=3))
    except (TypeError, ValueError):
        retry_allowance = 3
    try:
        retry_remaining = int(_first("retryRemaining", "retry_remaining", default=retry_allowance))
    except (TypeError, ValueError):
        retry_remaining = retry_allowance
    try:
        internal_retries = int(_first("internalRetryCount", "internal_retry_count", default=0) or 0)
    except (TypeError, ValueError):
        internal_retries = 0
    outcome_default = "in_progress"
    if mode == "code_review":
        outcome_default = "implemented"
    elif mode in {"available", "done"}:
        outcome_default = "no_work" if not pull_request_url else "implemented"
    elif mode == "needs_attention":
        outcome_default = "failed"
    next_default = admitted.next_action if admitted else "continue_implementation"
    if mode == "code_review":
        next_default = "continue_review"
    elif mode == "needs_attention":
        next_default = "obtain_attention"
    elif mode in {"available", "done"}:
        next_default = "finalize_status"
    verification_text = _string(verification_summary) or _string(
        _first("verificationSummary", "verification_summary")
    )
    if assessment_verdict and assessment_verdict != "FULLY_IMPLEMENTED" and not verification_text:
        verification_text = f"Assessment: {assessment_verdict}."
    return build_attempt_handoff(
        attempt_id=attempt_id,
        deployment_id=deployment_id,
        repository=repository,
        issue_number=issue_number,
        activity=activity_for_lifecycle_mode(mode),
        workflow_id=workflow_id,
        run_id=run_id,
        predecessor_attempt_id=_string(_first("predecessorAttemptId", "predecessor_attempt_id")),
        predecessor_comment_id=_string(_first("predecessorCommentId", "predecessor_comment_id")),
        last_report=_string(_first("lastReport", "last_report", "reason", "transitionReason", "transition_reason")),
        writers_stopped=writers_stopped,
        pending_disposition=(
            _GITHUB_STATUS_MODE_TO_TARGET[mode]
            if mode in {"available", "needs_attention", "recovery_needed", "code_review", "done"}
            else _string(_first("pendingDisposition", "pending_disposition"))
        ),
        pr_url=pr_url,
        pr_head=pr_head,
        pr_base=pr_base,
        saved_branch=saved_branch,
        saved_sha=saved_sha,
        outcome=_string(_first("outcome")) or outcome_default,
        remaining_requirements=list(remaining) if isinstance(remaining, (list, tuple)) else [],
        verification_summary=verification_text,
        next_action=_string(_first("nextAction", "next_action")) or next_default,
        retry_history=list(retry_history) if isinstance(retry_history, (list, tuple)) else [],
        retry_allowance=retry_allowance,
        retry_remaining=retry_remaining,
        cooldown_until=_string(_first("cooldownUntil", "cooldown_until")),
        operator_hold=operator_hold,
        operator_hold_reason=_string(_first("operatorHoldReason", "operator_hold_reason")),
        reset_authorization=_string(_first("resetAuthorization", "reset_authorization")),
        internal_retry_count=internal_retries,
    )

def _github_status_transition_evidence(
    *,
    mode: str,
    inputs: Mapping[str, Any],
    pull_request_url: str,
    verification_verdict: str = "",
    verification_available: bool = False,
) -> dict[str, Any]:
    """Derive GitHub-visible transition evidence for the shared policy entrypoint."""
    evidence: dict[str, Any] = {
        "admission_passed": True,
        "prior_work_inspected": True,
        "same_attempt_active": True,
    }
    if pull_request_url:
        evidence["pr_url_verified"] = pull_request_url
        evidence["gates_satisfied"] = True
    if verification_available and verification_verdict == "FULLY_IMPLEMENTED":
        evidence["gates_satisfied"] = True
    for key in (
        "writersStopped", "writers_stopped",
        "terminalProof", "terminal_proof",
        "handoffPublished", "handoff_published",
        "handoffUsable", "handoff_usable",
        "predecessorStopped", "predecessor_stopped",
        "blockingReason", "blocking_reason",
        "holdIntent", "hold_intent",
        "authorizedResolution", "authorized_resolution",
        "preservedWorkDisposition", "preserved_work_disposition",
        "admittedRepair", "admitted_repair",
        "ownerEnded", "owner_ended",
        "nextActionRecorded", "next_action_recorded",
    ):
        value = inputs.get(key)
        if value is None and isinstance(inputs.get("previousOutputs"), Mapping):
            value = _mapping(inputs.get("previousOutputs")).get(key)
        if isinstance(value, bool):
            evidence[key] = value
        elif isinstance(value, str) and value.strip():
            evidence[key] = value.strip()
    # Canonical snake_case keys the policy table reads.
    canonical: dict[str, Any] = dict(evidence)
    mapping = {
        "writersStopped": "writers_stopped",
        "terminalProof": "terminal_proof",
        "handoffPublished": "handoff_published",
        "handoffUsable": "handoff_usable",
        "predecessorStopped": "predecessor_stopped",
        "blockingReason": "blocking_reason",
        "holdIntent": "hold_intent",
        "authorizedResolution": "authorized_resolution",
        "preservedWorkDisposition": "preserved_work_disposition",
        "admittedRepair": "admitted_repair",
        "ownerEnded": "owner_ended",
        "nextActionRecorded": "next_action_recorded",
    }
    for camel, snake in mapping.items():
        if camel in evidence:
            canonical[snake] = evidence[camel]
    if _truthy_terminal_proof(inputs):
        canonical["terminal_proof"] = True
        # A trustworthy stopped/no-preserved-work handoff asserts its writers
        # are stopped; the proof carries both guards together.
        canonical["writers_stopped"] = True
    return canonical


def _truthy_terminal_proof(inputs: Mapping[str, Any]) -> bool:
    for key in ("terminalProof", "terminal_proof", "terminalHandoffProof", "terminal_handoff_proof"):
        value = inputs.get(key)
        if isinstance(value, bool) and value:
            return True
        if isinstance(value, str) and value.strip():
            return True
        if isinstance(value, Mapping) and value:
            return True
    previous = _mapping(inputs.get("previousOutputs"))
    for key in ("terminalProof", "terminal_proof"):
        value = previous.get(key)
        if isinstance(value, bool) and value:
            return True
        if isinstance(value, str) and value.strip():
            return True
    return False


async def _github_issue_label_present(
    *,
    repository: str,
    issue_number: int,
    label: str,
    github_service_factory: Callable[[], GitHubService] = GitHubService,
) -> bool | None:
    """Check one label via exact read-back; ``None`` when the issue is unreadable."""
    current, _error = await _fetch_github_issue(
        repository=repository,
        issue_number=issue_number,
        github_service_factory=github_service_factory,
    )
    if current is None:
        return None
    present = {
        str(name).strip().lower()
        for name in _github_issue_payload(current, repository).get("labels") or []
    }
    return label.strip().lower() in present


async def _finalize_blocked_to_needs_attention(
    *,
    repository: str,
    issue_number: int,
    issue_ref: str,
    issue: Mapping[str, Any],
    current_labels: Sequence[str],
    interpretation: Any,
    pull_request_url: str,
    assessment_verdict: str,
    inputs: Mapping[str, Any],
    context: Mapping[str, Any] | None,
    service: Any,
    headers: Mapping[str, str],
    github_service_factory: Callable[[], GitHubService] = GitHubService,
) -> ToolResult:
    """Steer a finalize blocked by mixed/unknown labels to needs-attention.

    Applies an add-only ``status: needs-attention`` transition (existing
    canonical labels are preserved per design section 2.1), posts the PR-link
    handoff comment, and returns ``COMPLETED``/``attention`` so the workflow
    completes as degraded instead of failed. GitHub write denials or missing
    terminal evidence keep the ``FAILED``/``blocked`` outcome.
    """
    from moonmind.workflows.temporal.github_issue_attempts import (
        redacted_error_summary as _redacted_summary,
    )

    destination = "status: needs-attention"
    observed_labels = [str(label) for label in (current_labels or [])]
    blocked_reason = str(getattr(interpretation, "blocked_reason", "") or "")
    previous_settled = str(getattr(interpretation, "settled", "") or "")
    reason = (
        f"Finalize steered to needs-attention for {issue_ref}: {blocked_reason} "
        f"Pull request {pull_request_url} was already published."
    ).strip()
    readiness = await service.check_issue_label_readiness(
        repo=repository,
        issue_number=issue_number,
        required_labels=[destination],
    )
    if not readiness.get("ready"):
        return ToolResult(
            status="FAILED",
            outputs={
                "issueRef": issue_ref,
                "decision": "blocked",
                "lifecycleSettled": previous_settled,
                "observedLabels": observed_labels,
                "pullRequestUrl": pull_request_url,
                "reasonCode": str(readiness.get("reasonCode") or "readiness_failed"),
                "summary": (
                    f"Skipped GitHub issue finalize steering for {issue_ref}: "
                    f"{readiness.get('summary')}"
                ),
            },
        )
    applied: list[str] = []
    warnings: list[str] = []
    present = {str(name).strip().lower() for name in observed_labels}
    mutation_outcome = "already_applied"
    if destination.lower() not in present:
        add_result = await service.add_issue_labels(
            repo=repository,
            issue_number=issue_number,
            labels=[destination],
        )
        if not add_result.get("ok"):
            if add_result.get("reasonCode") == "outcome_unknown":
                confirmed = await _github_issue_label_present(
                    repository=repository,
                    issue_number=issue_number,
                    label=destination,
                    github_service_factory=github_service_factory,
                )
                if confirmed is True:
                    warnings.append(
                        f"Label add for {destination} confirmed on read-back after "
                        f"ambiguous result: {add_result.get('summary')}"
                    )
                    applied.append(f"add_label:{destination}")
                    mutation_outcome = "applied"
                else:
                    return ToolResult(
                        status="FAILED",
                        outputs={
                            "issueRef": issue_ref,
                            "decision": "blocked",
                            "lifecycleSettled": previous_settled,
                            "observedLabels": observed_labels,
                            "pullRequestUrl": pull_request_url,
                            "appliedActions": applied,
                            "mutationOutcome": "outcome_unknown",
                            "reasonCode": "mutation_unknown",
                            "summary": (
                                f"GitHub issue finalize steering for {issue_ref} has no "
                                f"authoritative terminal evidence: {add_result.get('summary')}"
                            ),
                        },
                    )
            else:
                return ToolResult(
                    status="FAILED",
                    outputs={
                        "issueRef": issue_ref,
                        "decision": "blocked",
                        "lifecycleSettled": previous_settled,
                        "observedLabels": observed_labels,
                        "pullRequestUrl": pull_request_url,
                        "appliedActions": applied,
                        "mutationOutcome": "denied",
                        "reasonCode": str(add_result.get("reasonCode") or "mutation_denied"),
                        "summary": (
                            f"GitHub issue finalize steering denied for {issue_ref}: "
                            f"{add_result.get('summary')}"
                        ),
                    },
                )
        else:
            applied.append(f"add_label:{destination}")
            mutation_outcome = "applied"
    read_back_data, read_back_error = await _fetch_github_issue(
        repository=repository,
        issue_number=issue_number,
        github_service_factory=github_service_factory,
    )
    if read_back_data is None:
        return ToolResult(
            status="FAILED",
            outputs={
                "issueRef": issue_ref,
                "decision": "blocked",
                "lifecycleSettled": previous_settled,
                "observedLabels": observed_labels,
                "pullRequestUrl": pull_request_url,
                "appliedActions": applied,
                "mutationOutcome": "outcome_unknown",
                "reasonCode": "mutation_unknown",
                "summary": (
                    f"GitHub issue finalize steering for {issue_ref} has no authoritative "
                    f"terminal evidence ({read_back_error or 'response loss'})."
                ),
            },
        )
    updated_issue = _github_issue_payload(read_back_data, repository)
    confirmed_labels = [str(label) for label in updated_issue.get("labels") or []]
    confirmed_present = {label.strip().lower() for label in confirmed_labels}
    if destination.lower() not in confirmed_present:
        return ToolResult(
            status="FAILED",
            outputs={
                "issueRef": issue_ref,
                "decision": "blocked",
                "issueUrl": updated_issue.get("url") or issue.get("url"),
                "appliedActions": applied,
                "confirmedState": updated_issue.get("state"),
                "confirmedLabels": confirmed_labels,
                "lifecycleSettled": previous_settled,
                "observedLabels": observed_labels,
                "pullRequestUrl": pull_request_url,
                "mutationOutcome": "incomplete",
                "reasonCode": "mutation_incomplete",
                "summary": (
                    f"GitHub issue finalize steering for {issue_ref} did not observe "
                    f"{destination} on read-back."
                ),
            },
        )
    # Existing canonical labels are deliberately preserved (add-only steering);
    # no removal is attempted here.
    handoff = _github_attempt_handoff_for_transition(
        mode="needs_attention",
        repository=repository,
        issue_number=issue_number,
        inputs=inputs,
        context=context,
        pull_request_url=pull_request_url,
        assessment_verdict=assessment_verdict,
    )
    comment_body = render_attempt_comment(handoff)
    if pull_request_url and pull_request_url not in comment_body:
        comment_body = f"{comment_body.rstrip()}\n\nImplementation pull request: {pull_request_url}"
    attempt_comment_id: Any = None
    receipt = (context or {}).get("issue_claim_receipt")
    if isinstance(receipt, ClaimReceipt):
        attempt_comment_id = await publish_claim_comment(IssueClaimStore(), receipt, service, comment_body)
        applied.append("comment")
        comment_body = ""
    if comment_body and hasattr(service, "list_issue_comments"):
        try:
            listed = await service.list_issue_comments(repo=repository, issue_number=issue_number)
        except Exception:
            listed = {"ok": False, "comments": []}
        observed = listed.get("comments") if isinstance(listed, Mapping) else []
        if isinstance(observed, list):
            reconciliation = reconcile_uncertain_creation(observed, handoff.attempt_id)
            if reconciliation.outcome == "already_created" and reconciliation.comment_id:
                warnings.append(reconciliation.summary)
                applied.append("comment")
                attempt_comment_id = reconciliation.comment_id
                comment_body = ""
    if comment_body and hasattr(service, "create_issue_comment"):
        create_result = await service.create_issue_comment(
            repo=repository, issue_number=issue_number, body=comment_body
        )
        if create_result.get("ok"):
            applied.append("comment")
            attempt_comment_id = create_result.get("commentId")
            comment_body = ""
        elif str(create_result.get("reasonCode") or "") == "outcome_unknown":
            warnings.append(
                "GitHub needs-attention status was updated, but the PR handoff comment "
                "result could not be confirmed; reconcile by stable attempt "
                "marker before retrying creation."
            )
            comment_body = ""
        else:
            summary_text = _redacted_summary(str(create_result.get("summary") or "comment rejected"))
            return ToolResult(
                status="FAILED",
                outputs={
                    "issueRef": issue_ref,
                    "issueUrl": updated_issue.get("url") or issue.get("url"),
                    "decision": "blocked",
                    "appliedActions": applied,
                    "confirmedState": updated_issue.get("state"),
                    "confirmedLabels": confirmed_labels,
                    "lifecycleSettled": previous_settled,
                    "observedLabels": observed_labels,
                    "pullRequestUrl": pull_request_url,
                    "commentStatus": "rejected",
                    "reasonCode": str(create_result.get("reasonCode") or "comment_denied"),
                    "summary": (
                        "GitHub issue finalize steering was updated, but the PR handoff "
                        f"comment failed. {summary_text}"
                    ).strip(),
                },
            )
    if comment_body:
        async with httpx.AsyncClient(timeout=_GITHUB_ISSUE_MUTATION_TIMEOUT_SECONDS) as client:
            try:
                comment_response = await client.post(
                    f"https://api.github.com/repos/{repository}/issues/{issue_number}/comments",
                    headers=dict(headers),
                    json={"body": comment_body},
                )
                comment_response.raise_for_status()
                applied.append("comment")
            except httpx.HTTPStatusError as exc:
                summary = service._github_permission_summary(exc.response)
                return ToolResult(
                    status="FAILED",
                    outputs={
                        "issueRef": issue_ref,
                        "issueUrl": updated_issue.get("url") or issue.get("url"),
                        "decision": "blocked",
                        "appliedActions": applied,
                        "confirmedState": updated_issue.get("state"),
                        "confirmedLabels": confirmed_labels,
                        "lifecycleSettled": previous_settled,
                        "observedLabels": observed_labels,
                        "pullRequestUrl": pull_request_url,
                        "commentStatus": "rejected",
                        "reasonCode": "comment_denied",
                        "summary": (
                            "GitHub issue finalize steering was updated, but the PR handoff "
                            f"comment failed with HTTP {exc.response.status_code}. {summary}"
                        ).strip(),
                    },
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                warnings.append(
                    "GitHub needs-attention status was updated, but the PR handoff comment "
                    f"result could not be confirmed after {exc.__class__.__name__}; "
                    "the comment was not retried to avoid a duplicate."
                )
    confirmed_settled = previous_settled
    try:
        confirmed_settled = interpret_issue(updated_issue).settled
    except Exception:
        # Keep the pre-mutation settlement when re-interpretation fails;
        # read-back labels are already confirmed above.
        pass
    transition = {
        "allowed": True,
        "fromSettled": previous_settled,
        "toTarget": "to_needs_attention",
        "reason": reason,
        "reasonCode": "finalize_attention_steering",
        "requiredEvidence": ["blocking_reason", "pr_url_verified"],
        "missingEvidence": [],
        "summary": (
            f"Finalize steered {previous_settled} -> to_needs_attention after PR publication; "
            "existing labels preserved pending reconciliation."
        ),
    }
    summary = (
        f"GitHub issue {issue_ref} completed degraded: finalize observed conflicting "
        f"labels {sorted(observed_labels)} ({blocked_reason}) after publishing {pull_request_url}; "
        f"added {destination} (existing labels preserved) and posted the PR handoff comment. "
        "Operator reconciliation is required before automatic work continues."
    )
    outputs: dict[str, Any] = {
        "issueRef": issue_ref,
        "issueUrl": updated_issue.get("url") or issue.get("url"),
        "decision": "attention",
        "degraded": True,
        "lifecycleSettled": confirmed_settled,
        "previousLifecycleSettled": previous_settled,
        "observedLabels": observed_labels,
        "blockingReason": blocked_reason,
        "pullRequestUrl": pull_request_url,
        "appliedActions": applied,
        "confirmedState": updated_issue.get("state"),
        "confirmedLabels": confirmed_labels,
        "transition": transition,
        "mutationOutcome": mutation_outcome,
        "reasonCode": "reconciliation_required",
        "summary": summary,
        "attemptId": handoff.attempt_id if handoff is not None else "",
        "deploymentId": handoff.deployment_id if handoff is not None else "",
        "attemptActivity": handoff.activity if handoff is not None else "",
        "attemptCommentId": attempt_comment_id,
        "attemptHandoff": handoff.to_dict() if handoff is not None else None,
        "sideEffect": {
            "effectClass": "external_non_idempotent",
            "kind": "github",
            "operation": "github.issue.update",
            "target": updated_issue.get("url") or issue.get("url"),
            "summary": summary,
        },
    }
    if warnings:
        outputs["warnings"] = warnings
        outputs["commentStatus"] = "unconfirmed"
    return ToolResult(status="COMPLETED", outputs=outputs)


def _retained_review_requirements(receipt, *, url: str, head: str) -> tuple[str, ...]:
    """Only same-candidate durable evidence can withhold a merged completion."""
    if not isinstance(receipt, ClaimReceipt):
        return ()
    prior = parse_attempt_comment(receipt.comment_body).handoff
    result = []
    if prior and prior.pr_url == url and prior.pr_head == head:
        result.extend(prior.remaining_requirements)
    gap = (receipt.finalization_json or {}).get("publication_gap") or {}
    if gap.get("prUrl") == url and gap.get("headSha") == head:
        result.extend(gap.get("remainingRequirements") or ())
    return tuple(dict.fromkeys(result))[:20]


def _accepted_review_publication(inputs, context, receipt):
    """Freeze the workflow-owned accepted head, not raw authored PR metadata."""
    if _github_status_mode(inputs) != "finalize_after_pr_or_done":
        return None
    previous = _mapping((context or {}).get("previousOutputs"))
    published = _mapping(previous.get("publishContext"))
    accepted = _mapping(published.get("acceptedPublishedHead"))
    url = _string(published.get("pullRequestUrl"))
    head = _string(accepted.get("headSha"))
    branch = _string(accepted.get("branch"))
    base = _string(accepted.get("baseBranch") or published.get("baseRef"))
    base = re.sub(r"^(?:refs/remotes/origin/|refs/heads/|origin/)", "", base)
    if not (
        url and previous.get("pullRequestUrl") == url and branch and base and branch != base
        and re.fullmatch(r"[0-9a-f]{40,64}", head)
        and re.fullmatch(
            r"https://github\.com/" + re.escape(receipt.repository) + r"/pull/[1-9][0-9]*",
            url, flags=re.IGNORECASE,
        )
    ):
        return None
    if _github_status_pull_request_url(inputs, context) != url:
        raise ValueError("claim_publication_conflict: finalization targets another PR")
    # Preserve the existing verification gate. An unverified candidate can
    # be retained, but maintenance must not silently move it to review.
    required = _github_status_requires_verification(inputs)
    verdict, available = _github_status_verification_verdict(inputs, context)
    review_eligible = not required or (
        bool(inputs.get("verificationArtifactPath") or inputs.get("verification_artifact_path"))
        and available and verdict == "FULLY_IMPLEMENTED"
    )
    publication = {
        "repository": receipt.repository, "issueNumber": receipt.issue_number,
        "attemptId": receipt.attempt_id, "prUrl": url, "headSha": head,
        "branch": branch, "baseBranch": base,
    }
    # The native workflow inserts these already-redacted rows only after
    # synchronizing the disclosure for its exact validated candidate.
    gap = None
    rows = previous.get("remainingRequirements")
    if isinstance(rows, list) and rows:
        if previous.get("prUrl") != url or previous.get("prHead") != head:
            raise ValueError("claim_publication_conflict: verification gap targets another candidate")
        requirements = list(dict.fromkeys(
            redact_comment_body(row)[:300] for row in rows if isinstance(row, str) and row.strip()
        ))[:20]
        if requirements:
            gap = {
                "prUrl": url, "headSha": head,
                "remainingRequirements": requirements,
                **retained_verification_bindings(
                    requirements, previous.get("retainedObligations") or (),
                ),
                "verificationSummary": redact_comment_body(
                    _string(previous.get("verificationSummary"))
                )[:1000],
            }
    return publication, review_eligible, gap


def _retained_repair_identity(receipt, publication, gate):
    """Positive proof for a new repair is bound to its exact accepted PR head."""
    original = (receipt.finalization_json or {}).get("verification_input")
    if not original or not publication or not isinstance(gate, Mapping):
        return None
    evidence = acceptance_evidence(gate)
    if not (
        gate.get("verdict") == "FULLY_IMPLEMENTED" and not gate.get("invalid")
        and not gate.get("degraded") and evidence
        and evidence.scope.source_ref.casefold() == f"{receipt.repository}#{receipt.issue_number}".casefold()
        and evidence.subject.revision == publication["headSha"]
        and evidence.subject.repository.casefold() == receipt.repository.casefold()
        and evidence.is_current(datetime.now(timezone.utc))
        and not validate_retained_verification(gate, original)
    ):
        return None
    return {
        "publication": publication,
        "validUntil": evidence.freshness.valid_until.isoformat() if evidence.freshness.valid_until else None,
    }


def _valid_retained_repair_proof(recorded, pull_request) -> bool:
    candidate = recorded.get("publication") or {}
    proof = recorded.get("retained_verification_repair_proof") or {}
    if not (
        candidate and proof.get("publication") == candidate
        and (candidate.get("prUrl"), candidate.get("headSha"))
        == (pull_request.get("url"), pull_request.get("headSha"))
    ):
        return False
    try:
        expiry = proof.get("validUntil")
        return expiry is None or datetime.fromisoformat(expiry) > datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return False


async def update_github_issue_status(
    inputs: Mapping[str, Any],
    _context: Mapping[str, Any] | None = None,
    *,
    github_service_factory: Callable[[], GitHubService] | None = None,
    merged_pull_request: Mapping[str, Any] | None = None,
) -> ToolResult:
    try:
        receipt = await IssueClaimStore().for_execution(claim_owner(_context))
        if github_service_factory is None:
            # A merge child finishes the parent's issue using its durable claim.
            github_service_factory = (
                partial(GitHubService, claim_owner=receipt.owner)
                if receipt else GitHubService
            )
        context = {**dict(_context or {}), "verified_issue_claim": False}
        if receipt:
            repository, number = _github_issue_inputs(inputs)
            if (repository.casefold(), number) != (receipt.repository, receipt.issue_number):
                raise ValueError("substitution_denied: lifecycle transition targets another issue")
            accepted_review = _accepted_review_publication(inputs, context, receipt)
            publication = None
            if accepted_review:
                publication, review_eligible, gap = accepted_review
                original = (receipt.finalization_json or {}).get("verification_input")
                # Journal the accepted identity before reading the objective
                # report, so an artifact outage cannot lose publication.
                await IssueClaimStore().record_finalization(
                    receipt.owner, "publication", publication, publication_review_eligible=review_eligible,
                    publication_gap=gap,
                )
                if original:
                    try:
                        gate = await _objective_verification_payload(inputs, context)
                        repair_proof = _retained_repair_identity(receipt, publication, gate)
                    except Exception:
                        repair_proof = None
                    if repair_proof:
                        await IssueClaimStore().record_finalization(
                            receipt.owner, "publication", publication,
                            publication_retained_proof=repair_proof,
                        )
                receipt = await IssueClaimStore().get(receipt.owner)
            elif _github_status_mode(inputs) == "finalize_after_pr_or_done":
                publication = (receipt.finalization_json or {}).get("publication")
                if publication:
                    requested = _github_status_pull_request_url(inputs, context)
                    if requested and requested != publication["prUrl"]:
                        raise ValueError("claim_publication_conflict: retry targets another PR")
            if publication:
                inputs = {**inputs, "pullRequestUrl": publication["prUrl"],
                    "prHead": publication["headSha"], "prBase": publication["baseBranch"]}
                gap = (receipt.finalization_json or {}).get("publication_gap") or {}
                if gap.get("prUrl") == publication["prUrl"] and gap.get("headSha") == publication["headSha"]:
                    inputs = {**inputs, "remainingRequirements": gap["remainingRequirements"],
                              "verificationSummary": gap["verificationSummary"]}
            context["verified_issue_claim"] = receipt.confirmed and await verify_claim(receipt, github_service_factory())
            if publication:
                from moonmind.workflows.temporal.github_issue_claim_recovery import _read_accepted_review_candidate

                await _read_accepted_review_candidate(receipt, publication, github_service_factory())
            context["issue_claim_receipt"] = receipt
            inputs = {**inputs, **receipt.handoff()}
        result = await _update_github_issue_status(
            inputs, context, github_service_factory=github_service_factory,
            merged_pull_request=merged_pull_request,
        )
        if receipt and result.status == "COMPLETED" and result.outputs.get("lifecycleSettled") == "code_review":
            publication = (await IssueClaimStore().get(receipt.owner)).finalization_json or {}
            candidate = publication.get("publication")
            handoff = _mapping(result.outputs.get("attemptHandoff"))
            if candidate and publication.get("publication_gate") == candidate and (
                handoff.get("prUrl"), handoff.get("prHead"), handoff.get("prBase")
            ) == (candidate["prUrl"], candidate["headSha"], candidate["baseBranch"]):
                await IssueClaimStore().record_finalization(receipt.owner, "publication_review", candidate)
        if receipt and getattr(receipt, "project_binding_json", None) and result.status == "COMPLETED":
            from moonmind.workflows.temporal.github_project import sync_claim_project

            result.outputs["projectSync"] = await sync_claim_project(
                IssueClaimStore(), receipt, github_service_factory(), lifecycle_result=result.outputs,
            )
        return result
    except ValueError as exc:
        return ToolResult(status="FAILED", outputs={"reasonCode": str(exc).split(":")[0], "summary": str(exc)})


async def _update_github_issue_status(
    inputs: Mapping[str, Any], _context: Mapping[str, Any] | None = None, *,
    github_service_factory: Callable[[], GitHubService] = GitHubService,
    merged_pull_request: Mapping[str, Any] | None = None,
) -> ToolResult:
    repository, issue_number = _github_issue_inputs(inputs)
    mode = _github_status_mode(inputs)
    requested_mode = mode
    was_finalize_after_pr = requested_mode == "finalize_after_pr_or_done"
    # Use the shared assessment resolver (durable ref first, then local/compact/
    # text fallback) so GitHub start/in-progress gating stays
    # on one canonical verdict path with the Jira assessment flow. The ref is the
    # bridge-compatible channel when the assessment ran on an Omnigent host whose
    # workspace this tool cannot mount.
    assessment_verdict, assessment_available, assessment_payload = (
        await _resolve_issue_assessment(inputs, _context)
    )
    issue_ref = f"{repository}#{issue_number}"
    require_verification = _github_status_requires_verification(inputs)
    receipt = (_context or {}).get("issue_claim_receipt")
    verification_input = (receipt.finalization_json or {}).get("verification_input") if isinstance(receipt, ClaimReceipt) else None
    if verification_input and (_context or {}).get("verified_issue_claim") is not True:
        return ToolResult(status="FAILED", outputs={"reasonCode": "controlling_claim_unavailable", "summary": "Verification continuation has no confirmed claim."})
    if mode in {"start", "in_progress"}:
        if verification_input and assessment_available and _normalize_assessment_verdict(assessment_verdict):
            return ToolResult(status="COMPLETED", outputs={
                "issueRef": issue_ref, "decision": "skipped", "assessmentVerdict": assessment_verdict,
                "summary": "The trusted brief already claimed this verification-only continuation.",
            })
        assessment_failure = _github_assessment_failure(
            inputs,
            _context,
            issue_ref=issue_ref,
            verdict=assessment_verdict,
            available=assessment_available,
            payload=assessment_payload,
        )
        if assessment_failure is not None:
            return assessment_failure
        if assessment_verdict == "FULLY_IMPLEMENTED" and (
            inputs.get("assessmentArtifactPath")
            or inputs.get("assessment_artifact_path")
            or _assessment_artifact_ref(inputs, _context)
        ):
            return ToolResult(
                status="COMPLETED",
                outputs={
                    "issueRef": issue_ref,
                    "decision": "skipped",
                    "assessmentVerdict": assessment_verdict,
                    "summary": f"Skipped GitHub issue In Progress update for {issue_ref} because assessment verdict is FULLY_IMPLEMENTED.",
                },
            )
    pull_request_url = _github_status_pull_request_url(inputs, _context)
    completion_verified = False
    if mode in {"done", "finalize_after_pr_or_done"}:
        if verification_input and pull_request_url and mode != "done":
            # A URL in a verifier report is not a new source publication.
            accepted = (receipt.finalization_json or {}).get("publication") or {}
            if accepted.get("prUrl") != pull_request_url:
                return ToolResult(status="FAILED", outputs={"reasonCode": "verification_only_publication_denied", "summary": "No accepted source-repair candidate; a verification-only continuation cannot publish another PR."})
        if mode == "done" or not pull_request_url:
            if merged_pull_request is not None:
                retained = _retained_review_requirements(
                    (_context or {}).get("issue_claim_receipt"),
                    url=_string(merged_pull_request.get("url")),
                    head=_string(merged_pull_request.get("headSha")),
                )
                repair_pending = False
                if verification_input:
                    repair_pending = not _valid_retained_repair_proof(
                        receipt.finalization_json or {}, merged_pull_request,
                    )
                    if repair_pending:
                        retained = tuple(dict.fromkeys([*retained, *verification_input.get("remainingRequirements", ())]))
                reason = await _validate_post_merge_issue_handoff(
                    github_service_factory(), repository=repository,
                    issue_ref=issue_ref, pull_request=merged_pull_request,
                    expected_ref=_string(inputs.get("completionTargetRef")),
                    admitted_workflow_id=_admitted_repository_workflow(_context),
                    retained_requirements=retained,
                    retained_verification_pending=repair_pending,
                )
            else:
                gate = await _objective_verification_payload(inputs, _context)
                async def read_completion_target(repo, ref):
                    reader = github_service_factory()
                    owner = _admitted_repository_workflow(_context)
                    expected_ref = verification_input["baseRef"] if verification_input else ref
                    if verification_input and ref and ref != expected_ref:
                        raise ValueError("Verification continuation cannot change its completion target")
                    target = await reader.read_repository_target(repo, expected_ref, admitted_workflow_id=owner)
                    if verification_input and (
                        target.get("ref") != expected_ref or not (
                            target.get("revision") == verification_input["mergeSha"] or
                            await reader.commit_is_ancestor(repo, verification_input["mergeSha"], target.get("revision", ""), admitted_workflow_id=owner)
                        )
                    ):
                        raise ValueError("Completion target no longer contains the original merge")
                    return target

                reason = await validate_completion_target(
                    gate or {}, repository=repository, source_ref=issue_ref,
                    expected_ref=_string(inputs.get("completionTargetRef")),
                    require_verified=True, read_target=read_completion_target,
                )
                if not reason and verification_input:
                    reason = validate_retained_verification(gate or {}, verification_input)
            if isinstance(reason, _MergedUnverified):
                reconciliation = await _reconcile_merged_unverified_issue(
                    github_service_factory(), repository=repository, issue_number=issue_number,
                    pull_request=merged_pull_request or {}, reason=reason, context=_context,
                )
                return ToolResult(status="FAILED", outputs={
                    "issueRef": issue_ref,
                    "decision": "blocked",
                    "reasonCode": "merged_unverified",
                    "summary": reason.summary,
                    "remainingEvidence": reason.remaining_evidence,
                    "closureReconciliation": reconciliation,
                })
            if reason:
                return ToolResult(status="FAILED", outputs={
                    "issueRef": issue_ref, "decision": "blocked", "summary": reason,
                    "remainingEvidence": reason,
                })
            completion_verified = True
        if pull_request_url and require_verification and not completion_verified:
            if not (
                inputs.get("verificationArtifactPath")
                or inputs.get("verification_artifact_path")
            ):
                return ToolResult(
                    status="FAILED",
                    outputs={
                        "issueRef": issue_ref,
                        "decision": "blocked",
                        "summary": "GitHub issue Code Review update requires a verification artifact path.",
                    },
                )
            verification_verdict, verification_available = (
                _github_status_verification_verdict(inputs, _context)
            )
            if not verification_available:
                return ToolResult(
                    status="FAILED",
                    outputs={
                        "issueRef": issue_ref,
                        "decision": "blocked",
                        "summary": "GitHub issue Code Review update requires a verification artifact, but it was unavailable.",
                    },
                )
            if (
                inputs.get("verificationArtifactPath")
                or inputs.get("verification_artifact_path")
            ) and verification_verdict != "FULLY_IMPLEMENTED":
                return ToolResult(
                    status="FAILED",
                    outputs={
                        "issueRef": issue_ref,
                        "decision": "blocked",
                        "verificationVerdict": verification_verdict,
                        "summary": f"Skipped GitHub issue Code Review update for {issue_ref} because verification verdict is not FULLY_IMPLEMENTED.",
                    },
                )
        mode = "done" if completion_verified else "code_review"
    actions = _GITHUB_STATUS_ACTIONS.get(mode, {})
    if not actions:
        return ToolResult(
            status="FAILED",
            outputs={
                "issueRef": issue_ref,
                "decision": "blocked",
                "summary": f"Unsupported GitHub issue status mode: {mode}.",
            },
        )
    target = _GITHUB_STATUS_MODE_TO_TARGET.get(mode, "to_in_progress")
    service = github_service_factory()
    token, resolution_error = await service.resolve_github_token(
        repo=repository, operations=ISSUE_OPERATIONS
    )
    if not token:
        return ToolResult(status="FAILED", outputs={"issueRef": issue_ref, "summary": resolution_error or "GitHub issue update is unavailable."})
    headers = service._github_headers(token)
    issue_data, error = await _fetch_github_issue(
        repository=repository,
        issue_number=issue_number,
        github_service_factory=github_service_factory,
    )
    if issue_data is None:
        return ToolResult(status="FAILED", outputs={"issueRef": issue_ref, "summary": error or "GitHub issue update fetch failed."})
    live_comments = await _github_live_comments_readable(
        repository=repository,
        issue_number=issue_number,
        github_service_factory=github_service_factory,
    )
    if live_comments is not None and not live_comments.get("ok"):
        return ToolResult(
            status="FAILED",
            outputs={
                "issueRef": issue_ref,
                "decision": "blocked",
                "reasonCode": "read_failure",
                "summary": (
                    f"Skipped GitHub issue update for {issue_ref}: {live_comments.get('summary')}; "
                    "unknown comment evidence blocks admission."
                ),
            },
        )
    issue = _github_issue_payload(issue_data, repository)
    if target == "to_closed" and merged_pull_request is None:
        requirements, completion_only = await _github_completion_dependency_requirements(
            service, repository=repository, issue_number=issue_number, issue=issue_data,
        )
        if requirements:
            return ToolResult(status="FAILED", outputs={
                "issueRef": issue_ref, "decision": "blocked",
                "reasonCode": "completion_prerequisite_pending",
                # Search already skips open start prerequisites. A read failure
                # cannot establish that a prerequisite is still outstanding.
                "blockedPrerequisite": completion_only,
                "summary": f"Cannot complete {issue_ref}. {requirements[0]}",
                "remainingRequirements": list(requirements),
                "remainingEvidence": "; ".join(requirements),
            })
    current_labels = [str(label) for label in issue.get("labels") or []]
    interpretation = interpret_issue({"state": issue.get("state", "open"), "labels": current_labels})
    # Re-read validated attempt context before mutating: a missing
    # in-progress label never overrides supplied unresolved active-attempt
    # evidence. The start transition additionally revalidates through the one
    # shared exact-issue admission boundary (issue #4178).
    attempt_context = _github_status_attempt_context(inputs, _context)
    admission_bundle = _github_admission_bundle(inputs, _context)
    own_attempt_id = _string(admission_bundle.get("own_attempt_id"))
    # Req 6 child handoff gate (issue #4178): internal remediation retries
    # and PR-review/merge children share the controlling issue attempt. A
    # legitimate review wait is not a disappeared owner. Existing-PR repair
    # requires an admitted route plus an exact PR target at this trusted
    # publication boundary, never fresh permission from a code-review label.
    child_gate = _github_child_attempt_gate(inputs, _context)
    if child_gate is not None and not bool(child_gate["decision"].get("allowed")):
        return ToolResult(
            status="FAILED",
            outputs={
                "issueRef": issue_ref,
                "decision": "blocked",
                "lifecycleSettled": interpretation.settled,
                "reasonCode": str(child_gate["decision"].get("reasonCode") or "child_handoff_denied"),
                "childKind": child_gate["childKind"],
                "summary": (
                    f"Skipped GitHub issue update for {issue_ref}: {child_gate['decision'].get('summary')}"
                ),
            },
        )
    if target == "to_in_progress" and (
        admission_bundle.get("released")
        or admission_bundle.get("superseded")
        or admission_bundle.get("known_successor_attempt_id")
        or admission_bundle.get("operator_hold")
    ):
        # Req 5 resume gate: a paused/reconnected attempt that observed a
        # release, a successor, or an operator hold performs no new shared
        # mutation. Only explicit resume signals trigger this gate; ordinary
        # starts pass through to the retained checks below.
        resume_gate = should_stop_on_resume(
            own_attempt_id=own_attempt_id,
            released=bool(admission_bundle.get("released")),
            superseded=bool(admission_bundle.get("superseded")),
            known_successor_attempt_id=_string(admission_bundle.get("known_successor_attempt_id")),
            operator_hold=bool(admission_bundle.get("operator_hold")),
        )
        if resume_gate["stop"]:
            return ToolResult(
                status="FAILED",
                outputs={
                    "issueRef": issue_ref,
                    "decision": "blocked",
                    "lifecycleSettled": interpretation.settled,
                    "reasonCode": resume_gate["reasonCode"],
                    "summary": (
                        f"Skipped GitHub issue update for {issue_ref}: {resume_gate['summary']}"
                    ),
                },
            )
    if target == "to_in_progress" and (
        admission_bundle.get("observed_contenders")
        or admission_bundle.get("contradictory_evidence")
    ):
        # Req 4 contender gate: an observed competing preparing/active
        # attempt or contradictory evidence stops shared publication through
        # this existing tool boundary. Output is preserved in the FAILED
        # result; no timestamp winner is selected and no other attempt's
        # in-progress status is cleared (this path only skips its own write).
        quiesce_gate = contender_quiesce_decision(
            own_attempt_id=own_attempt_id,
            observed_contenders=admission_bundle.get("observed_contenders"),
            operator_hold=bool(admission_bundle.get("operator_hold")),
            contradictory_evidence=bool(admission_bundle.get("contradictory_evidence")),
        )
        if quiesce_gate["quiesce"]:
            return ToolResult(
                status="FAILED",
                outputs={
                    "issueRef": issue_ref,
                    "decision": "blocked",
                    "lifecycleSettled": interpretation.settled,
                    "reasonCode": quiesce_gate["reasonCode"],
                    "summary": (
                        f"Skipped GitHub issue update for {issue_ref}: {quiesce_gate['summary']}"
                    ),
                },
            )
    if target == "to_in_progress" and attempt_evidence_blocks_admission(attempt_context):
        return ToolResult(
            status="FAILED",
            outputs={
                "issueRef": issue_ref,
                "decision": "blocked",
                "lifecycleSettled": interpretation.settled,
                "reasonCode": "active_attempt_conflict",
                "summary": (
                    f"Skipped GitHub issue update for {issue_ref}: supplied "
                    "unresolved active-attempt evidence blocks admission even "
                    "though no in-progress label is present."
                ),
            },
        )
    # Abandon obsolete updates on observed successor, hold, or conflict. The
    # comparison must use the caller's expected state: comparing the observed
    # state against itself can never detect a successor.
    caller_expected_settled = _string(
        inputs.get("expectedFromSettled") or inputs.get("expected_from_settled")
    )
    abandon, abandon_reason = should_abandon_retry(
        intended_from_settled=caller_expected_settled or interpretation.settled,
        observed=interpretation,
    )
    if abandon and caller_expected_settled:
        return ToolResult(
            status="FAILED",
            outputs={
                "issueRef": issue_ref,
                "decision": "abandoned",
                "lifecycleSettled": interpretation.settled,
                "summary": f"Abandoned obsolete GitHub issue update for {issue_ref}: {abandon_reason}.",
            },
        )
    if target == "to_in_progress":
        # Shared exact-issue admission with the full Req-1 evidence bundle.
        # Narrowed to denies with no retained downstream equivalent: the
        # caller's expected-state path above owns abandon/idempotent
        # already-applied outcomes, and mixed/unknown states stay with the
        # reconciliation handler below (reasonCode reconciliation_required).
        shared_admission = _github_shared_admission_decision(
            inputs=inputs,
            context=_context,
            repository=repository,
            issue_number=issue_number,
            issue={"state": issue.get("state", "open"), "labels": current_labels},
        )
        if not shared_admission.allowed and shared_admission.reason_code in {
            "active_attempt_conflict",
            "missing_label_with_active_attempt",
            "manual_in_progress_without_trusted_owner",
            "blocked_prerequisite",
            "ambiguous_pr_identity",
            "retry_exhausted",
            "operator_hold",
            "lineage_gap",
            "incompatible_policy_lineage",
            "missing_policy_lineage",
            "read_failure",
            "closed_terminal",
        }:
            if (
                shared_admission.reason_code == "manual_in_progress_without_trusted_owner"
                and interpretation.settled == "in_progress"
                and own_attempt_id
                and (_context or {}).get("verified_issue_claim") is True
            ):
                # The pre-assessment brief already applied in-progress for this
                # same workflow attempt; the redundant start transition is
                # idempotent rather than a manual claim by another owner.
                return ToolResult(
                    status="COMPLETED",
                    outputs={
                        "issueRef": issue_ref,
                        "decision": "already_applied",
                        "lifecycleSettled": interpretation.settled,
                        "reasonCode": "already_applied",
                        "mutationOutcome": "already_applied",
                        **({"childAttempt": child_gate["decision"], "childKind": child_gate["childKind"]} if child_gate else {}),
                        "attemptId": own_attempt_id,
                        "existingAttemptCommentId": inputs.get("existingAttemptCommentId"),
                        "summary": (
                            f"GitHub issue update for {issue_ref} already applied: "
                            "in-progress claim from this attempt is present."
                        ),
                    },
                )
            return ToolResult(
                status="FAILED",
                outputs={
                    "issueRef": issue_ref,
                    "decision": "blocked",
                    "lifecycleSettled": interpretation.settled,
                    "reasonCode": shared_admission.reason_code,
                    "summary": (
                        f"Skipped GitHub issue update for {issue_ref}: {shared_admission.summary}"
                    ),
                },
            )
    if interpretation.settled in {"blocked_mixed", "blocked_unknown", "blocked_open_done"}:
        claim = (_context or {}).get("issue_claim_receipt")
        finalization = (claim.finalization_json or {}) if isinstance(claim, ClaimReceipt) else {}
        publication = finalization.get("publication")
        if (
            was_finalize_after_pr and (_context or {}).get("verified_issue_claim")
            and publication and publication.get("prUrl") == pull_request_url
            and finalization.get("publication_gate") == publication
            and finalization.get("publication_label_intent") == publication
            and interpretation.canonical_present == {"status: code-review", "status: in-progress"}
            and not interpretation.unknown_status_labels and not interpretation.done_present
        ):
            # A retry of our own interrupted label transition belongs to the
            # precise publication recovery route, not the generic conflict
            # path that adds needs-attention and preserves mixed labels.
            return ToolResult(status="FAILED", outputs={
                "issueRef": issue_ref, "reasonCode": "publication_review_pending",
                "summary": "Exact accepted PR review handoff awaits reconciliation.",
            })
        if (
            was_finalize_after_pr
            and interpretation.settled in {"blocked_mixed", "blocked_unknown"}
            and pull_request_url
        ):
            return await _finalize_blocked_to_needs_attention(
                repository=repository,
                issue_number=issue_number,
                issue_ref=issue_ref,
                issue=issue,
                current_labels=current_labels,
                interpretation=interpretation,
                pull_request_url=pull_request_url,
                assessment_verdict=assessment_verdict,
                inputs=inputs,
                context=_context,
                service=service,
                headers=headers,
                github_service_factory=github_service_factory,
            )
        return ToolResult(
            status="FAILED",
            outputs={
                "issueRef": issue_ref,
                "decision": "blocked",
                "lifecycleSettled": interpretation.settled,
                "reasonCode": "reconciliation_required",
                "summary": (
                    f"Skipped GitHub issue update for {issue_ref}: {interpretation.blocked_reason}"
                ),
            },
        )
    if interpretation.settled == "closed" and target != "to_closed":
        return ToolResult(
            status="FAILED",
            outputs={
                "issueRef": issue_ref,
                "decision": "blocked",
                "lifecycleSettled": interpretation.settled,
                "reasonCode": "closed_terminal",
                "summary": f"Skipped GitHub issue update for {issue_ref}: issue is closed.",
            },
        )
    # Shared typed transition decision with explicit reason/evidence.
    # Verification details for code-review targets were already gated above;
    # surface the controlling verdicts as policy evidence here.
    verification_verdict = ""
    verification_available = False
    if target == "to_code_review" and pull_request_url:
        verification_verdict, verification_available = _github_status_verification_verdict(inputs, _context)
    evidence = _github_status_transition_evidence(
        mode=mode,
        inputs=inputs,
        pull_request_url=pull_request_url,
        verification_verdict=verification_verdict,
        verification_available=verification_available,
    )
    if completion_verified:
        evidence["completion_verified"] = True
    reason = _github_status_transition_reason(mode, inputs, issue_ref)
    decision = plan_transition(
        from_settled=interpretation.settled,
        to_target=target,
        evidence=evidence,
        reason=reason,
    )
    if not decision.allowed:
        return ToolResult(
            status="FAILED",
            outputs={
                "issueRef": issue_ref,
                "decision": "blocked",
                "lifecycleSettled": interpretation.settled,
                "transition": decision.to_dict(),
                "reasonCode": decision.reason_code,
                "summary": (
                    f"Skipped GitHub issue update for {issue_ref}: {decision.summary}"
                ),
            },
        )
    mutation_plan = plan_label_mutation(
        from_settled=interpretation.settled,
        to_target=target,
        current_labels=current_labels,
    )
    # Check required label existence and effective permissions before claiming.
    readiness = await service.check_issue_label_readiness(
        repo=repository,
        issue_number=issue_number,
        required_labels=[label for _op, label in mutation_plan.ordered_operations() if _op == "add"],
    )
    if not readiness.get("ready"):
        return ToolResult(
            status="FAILED",
            outputs={
                "issueRef": issue_ref,
                "decision": "blocked",
                "lifecycleSettled": interpretation.settled,
                "transition": decision.to_dict(),
                "readiness": readiness,
                "reasonCode": str(readiness.get("reasonCode") or "readiness_failed"),
                "summary": (
                    f"Skipped GitHub issue update for {issue_ref}: "
                    f"{readiness.get('summary')}"
                ),
            },
        )
    applied: list[str] = []
    warnings: list[str] = []
    comment_body = ""
    if (
        admission_bundle.get("released")
        or admission_bundle.get("superseded")
        or admission_bundle.get("known_successor_attempt_id")
    ):
        # Req 5 pre-mutation revalidation at the trusted publication
        # boundary: a known released or superseded attempt cannot replay
        # publication or stale cleanup, even for non-start targets that
        # passed the guards above. Only explicit resume signals trigger this
        # gate. GitHub label/comment operations offer no conditional
        # ownership acquisition, so the remaining check-to-write race stays
        # unfenced (see UNFENCED_CHECK_TO_WRITE_RACE_NOTE); revalidation
        # rejects observable stale work but never claims to fence a delayed
        # external request.
        mutation_gate = revalidate_for_mutation(
            own_attempt_id=own_attempt_id,
            observed={"settled": interpretation.settled},
            known_successor_attempt_id=_string(admission_bundle.get("known_successor_attempt_id")),
            released=bool(admission_bundle.get("released")),
            superseded=bool(admission_bundle.get("superseded")),
        )
        if not mutation_gate["allowed"]:
            return ToolResult(
                status="FAILED",
                outputs={
                    "issueRef": issue_ref,
                    "decision": "blocked",
                    "lifecycleSettled": interpretation.settled,
                    "reasonCode": mutation_gate["reasonCode"],
                    "summary": (
                        f"Skipped GitHub issue update for {issue_ref}: {mutation_gate['summary']}"
                    ),
                },
            )
    if target == "to_in_progress":
        if child_gate is not None and not isinstance((_context or {}).get("issue_claim_receipt"), ClaimReceipt):
            return ToolResult(status="FAILED", outputs={"reasonCode": "controlling_claim_unavailable",
                "summary": "Child work requires its controlling workflow's durable claim; an authored attempt ID is insufficient."})
        receipt = await _prepare_github_issue_claim(
            inputs=inputs, context=_context, repository=repository,
            issue_number=issue_number, service=service,
        )
        claim_result = await _execute_brief_admission_claim(
            repository=repository, issue_number=issue_number, settled=interpretation.settled,
            current_labels=current_labels, claim={"mutation": mutation_plan.to_dict()},
            inputs={**inputs, **receipt.handoff()},
            context={**dict(_context or {}), "issue_claim_receipt": receipt},
            github_service_factory=github_service_factory,
        )
        receipt = await IssueClaimStore().get(receipt.owner)
        blocked = bool(claim_result.get("blocked"))
        handoff = parse_attempt_comment(receipt.comment_body).handoff
        claim_outputs = {
            "issueRef": issue_ref, "decision": "blocked" if blocked else "applied",
            "transition": decision.to_dict(), "lifecycleSettled": claim_result.get("rereadSettled"),
            "appliedActions": (["comment"] if receipt.comment_id else []) + claim_result.get("appliedActions", []),
            "confirmedLabels": claim_result.get("rereadLabels"), "confirmedState": issue.get("state"),
            "issueUrl": issue.get("url"), "attemptCommentId": receipt.comment_id,
            "deploymentId": handoff.deployment_id if handoff else None,
            "attemptActivity": handoff.activity if handoff else None,
            "attemptHandoff": handoff.to_dict() if handoff else None,
            "mutationOutcome": (
                "denied" if claim_result.get("reasonCode") == "denied" else "outcome_unknown"
            ) if blocked else ("already_applied" if not mutation_plan.ordered_operations() else "applied"),
            "reasonCode": claim_result.get("reasonCode"),
            "summary": claim_result.get("summary"), **receipt.handoff(),
            "warnings": claim_result.get("warnings", []),
        }
        if child_gate is not None:
            claim_outputs.update(childAttempt=child_gate["decision"], childKind=child_gate["childKind"])
        if inputs.get("mutationIssuedBeforeCheck") is True or inputs.get("mutation_issued_before_check") is True:
            claim_outputs["mutationFenced"] = check_delayed_mutation_fenced(mutation_issued_before_check=True)
        return ToolResult(status="FAILED" if blocked else "COMPLETED", outputs=claim_outputs)
    # Targeted additions/removals only: never replace the complete label list.
    # The destination status is added before any old blocking status is
    # removed. This is eventual reconciliation, not an atomic compare-and-swap
    # and it does not fence delayed old requests.
    for operation, label in mutation_plan.ordered_operations():
        if operation == "add":
            if was_finalize_after_pr and target == "to_code_review" and label == "status: code-review":
                claim = (_context or {}).get("issue_claim_receipt")
                if isinstance(claim, ClaimReceipt) and (_context or {}).get("verified_issue_claim"):
                    publication = (claim.finalization_json or {}).get("publication")
                    gate = (claim.finalization_json or {}).get("publication_gate")
                    if publication and gate == publication and publication["prUrl"] == pull_request_url:
                        # A lost removal response can leave both statuses. Only
                        # this exact accepted candidate may later reconcile it.
                        await IssueClaimStore().record_finalization(
                            claim.owner, "publication_label_intent", publication
                        )
            add_result = await service.add_issue_labels(
                repo=repository,
                issue_number=issue_number,
                labels=[label],
            )
            if not add_result.get("ok"):
                if add_result.get("reasonCode") == "outcome_unknown":
                    # An ambiguous add must not flow into removals blindly:
                    # a lost response may still have applied on GitHub, and a
                    # failed add leaves no destination to reconcile against.
                    # One exact read-back decides whether the destination is
                    # present before any removal runs.
                    confirmed = await _github_issue_label_present(
                        repository=repository,
                        issue_number=issue_number,
                        label=label,
                        github_service_factory=github_service_factory,
                    )
                    if confirmed is True:
                        warnings.append(
                            f"Label add for {label} confirmed on read-back after "
                            f"ambiguous result: {add_result.get('summary')}"
                        )
                        applied.append(f"add_label:{label}")
                        continue
                    return ToolResult(
                        status="FAILED",
                        outputs={
                            "issueRef": issue_ref,
                            "decision": "blocked",
                            "lifecycleSettled": interpretation.settled,
                            "transition": decision.to_dict(),
                            "appliedActions": applied,
                            "mutationOutcome": "outcome_unknown",
                            "reasonCode": "mutation_unknown",
                            "summary": (
                                f"GitHub issue label add result unknown for {issue_ref}: "
                                f"{add_result.get('summary')} The destination status "
                                "was not observed on read-back, so the transition "
                                "stopped before any removal."
                            ),
                        },
                    )
                return ToolResult(
                    status="FAILED",
                    outputs={
                        "issueRef": issue_ref,
                        "decision": "blocked",
                        "lifecycleSettled": interpretation.settled,
                        "transition": decision.to_dict(),
                        "appliedActions": applied,
                        "mutationOutcome": "denied",
                        "summary": (
                            f"GitHub issue label update denied for {issue_ref}: "
                            f"{add_result.get('summary')}"
                        ),
                    },
                )
            applied.append(f"add_label:{label}")
        else:
            remove_result = await service.remove_issue_label(
                repo=repository,
                issue_number=issue_number,
                label=label,
            )
            if not remove_result.get("ok"):
                if remove_result.get("reasonCode") == "outcome_unknown":
                    # Same read-back rule as an ambiguous add: continue only
                    # when the removal is observably complete.
                    confirmed = await _github_issue_label_present(
                        repository=repository,
                        issue_number=issue_number,
                        label=label,
                        github_service_factory=github_service_factory,
                    )
                    if confirmed is False:
                        warnings.append(
                            f"Label remove for {label} confirmed on read-back after "
                            f"ambiguous result: {remove_result.get('summary')}"
                        )
                        applied.append(f"remove_label:{label}")
                        continue
                    return ToolResult(
                        status="FAILED",
                        outputs={
                            "issueRef": issue_ref,
                            "decision": "blocked",
                            "lifecycleSettled": interpretation.settled,
                            "transition": decision.to_dict(),
                            "appliedActions": applied,
                            "mutationOutcome": "outcome_unknown",
                            "reasonCode": "mutation_unknown",
                            "summary": (
                                f"GitHub issue label remove result unknown for {issue_ref}: "
                                f"{remove_result.get('summary')} The old status "
                                "was still observed on read-back, so the transition "
                                "stopped without claiming success."
                            ),
                        },
                    )
                return ToolResult(
                    status="FAILED",
                    outputs={
                        "issueRef": issue_ref,
                        "decision": "blocked",
                        "lifecycleSettled": interpretation.settled,
                        "transition": decision.to_dict(),
                        "appliedActions": applied,
                        "mutationOutcome": "denied",
                        "summary": (
                            f"GitHub issue label update denied for {issue_ref}: "
                            f"{remove_result.get('summary')}"
                        ),
                    },
                )
            applied.append(f"remove_label:{label}")
    issue_url = issue.get("url")
    updated_issue = dict(issue)
    # A retried finalizer has already read the remote issue. An accepted close
    # whose acknowledgement was lost must not be submitted again.
    if mutation_plan.close_issue and issue.get("state") != "closed":
        async with httpx.AsyncClient(
            timeout=_GITHUB_ISSUE_MUTATION_TIMEOUT_SECONDS
        ) as client:
            try:
                response = await client.patch(
                    f"https://api.github.com/repos/{repository}/issues/{issue_number}",
                    headers=headers,
                    json={"state": "closed"},
                )
                response.raise_for_status()
                updated = response.json()
                applied.append("close_issue")
                updated_issue = _github_issue_payload(updated, repository)
                issue_url = updated_issue.get("url") or issue.get("url")
            except httpx.HTTPStatusError as exc:
                summary = service._github_permission_summary(exc.response)
                return ToolResult(
                    status="FAILED",
                    outputs={
                        "issueRef": issue_ref,
                        "appliedActions": applied,
                        "mutationOutcome": "denied",
                        "summary": (
                            "GitHub issue close failed with HTTP "
                            f"{exc.response.status_code}. {summary}"
                        ).strip(),
                    },
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                return ToolResult(
                    status="FAILED",
                    outputs={
                        "issueRef": issue_ref,
                        "appliedActions": applied,
                        "mutationOutcome": "outcome_unknown",
                        "summary": (
                            f"GitHub issue close result unknown: {exc.__class__.__name__}"
                        ),
                    },
                )
    # Read back resulting GitHub state and classify the outcome.
    read_back_data, read_back_error = await _fetch_github_issue(
        repository=repository,
        issue_number=issue_number,
        github_service_factory=github_service_factory,
    )
    if read_back_data is None:
        outcome = classify_mutation_outcome(
            plan=mutation_plan,
            read_back=None,
            transport_error=read_back_error or "response loss",
        )
        updated_issue = dict(issue)
    else:
        updated_issue = _github_issue_payload(read_back_data, repository)
        issue_url = updated_issue.get("url") or issue.get("url")
        outcome = classify_mutation_outcome(plan=mutation_plan, read_back=updated_issue)
    if outcome.outcome not in ("applied", "already_applied"):
        # Unknown or incomplete read-back is not authoritative terminal
        # evidence: the step retains a retry/reconciliation owner instead of
        # completing, and no success comment is published for it.
        reason_code = (
            "mutation_unknown" if outcome.outcome == "outcome_unknown" else "mutation_incomplete"
        )
        return ToolResult(
            status="FAILED",
            outputs={
                "issueRef": issue_ref,
                "decision": "blocked",
                "issueUrl": issue_url,
                "appliedActions": applied,
                "confirmedState": updated_issue.get("state"),
                "confirmedLabels": updated_issue.get("labels"),
                "lifecycleSettled": (
                    interpret_issue(updated_issue).settled
                    if isinstance(updated_issue, Mapping)
                    else interpretation.settled
                ),
                "transition": decision.to_dict(),
                "mutationOutcome": outcome.outcome,
                "reasonCode": reason_code,
                "summary": (
                    f"GitHub issue transition for {issue_ref} has no authoritative "
                    f"terminal evidence ({outcome.outcome}: {outcome.detail}); "
                    "reconcile by exact read-back before retrying effects."
                ),
            },
        )
    if (
        outcome.outcome == "already_applied"
        and interpretation.settled == "code_review"
        and target == "to_code_review"
        and pull_request_url
    ):
        # Competing-PR contention: the code-review label was already set,
        # possibly by another contender's PR. This run does not choose a
        # canonical PR and does not change labels; it records its own verified
        # PR link below so the review journey sees both. The review/merge
        # owner decides which PR advances. Each contender mints its own
        # attempt (bound to its workflow/run when supplied); same-input
        # Temporal retries reuse the existing list-by-marker reconciliation
        # below rather than overwriting another attempt's comment.
        warnings.append(
            "Issue already in code-review; recorded additional PR "
            f"{pull_request_url} without changing labels. Multiple open PRs "
            "for one issue require a review-owner decision; this run does not "
            "select a canonical PR."
        )
    handoff = None
    comment_body = ""
    pr_url = pull_request_url
    if actions.get("commentPullRequestUrl") and pr_url:
        handoff = _github_attempt_handoff_for_transition(
            mode=mode,
            repository=repository,
            issue_number=issue_number,
            inputs=inputs,
            context=_context,
            pull_request_url=pr_url,
            assessment_verdict=assessment_verdict,
        )
        comment_body = render_attempt_comment(handoff)
    elif actions.get("comment"):
        handoff = _github_attempt_handoff_for_transition(
            mode=mode,
            repository=repository,
            issue_number=issue_number,
            inputs=inputs,
            context=_context,
            pull_request_url=pr_url,
            assessment_verdict=assessment_verdict,
        )
        comment_body = render_attempt_comment(handoff)
    attempt_comment_id: Any = None
    receipt = (_context or {}).get("issue_claim_receipt")
    if comment_body and isinstance(receipt, ClaimReceipt):
        attempt_comment_id = await publish_claim_comment(IssueClaimStore(), receipt, service, comment_body)
        applied.append("comment")
        comment_body = ""
    if comment_body:
        # Serialize writes to this attempt's own comment. When the adapter
        # supports listing, reconcile an uncertain creation by stable
        # attempt marker before retrying creation, so a lost response is
        # adopted rather than duplicated. Never overwrite another
        # attempt's comment to become the current owner.
        if handoff is not None and hasattr(service, "list_issue_comments"):
            try:
                listed = await service.list_issue_comments(repo=repository, issue_number=issue_number)
            except Exception:
                listed = {"ok": False, "comments": []}
            observed = listed.get("comments") if isinstance(listed, Mapping) else []
            if isinstance(observed, list):
                reconciliation = reconcile_uncertain_creation(observed, handoff.attempt_id)
                if reconciliation.outcome == "needs_attention":
                    warnings.append(reconciliation.summary)
                elif reconciliation.outcome == "already_created" and reconciliation.comment_id:
                    existing_id_raw = _string(inputs.get("existingAttemptCommentId") or inputs.get("existing_attempt_comment_id"))
                    # Adopt the observed comment; an explicit caller-owned
                    # update path refreshes it, otherwise record adoption
                    # without duplicating the marker.
                    if existing_id_raw and existing_id_raw == reconciliation.comment_id and hasattr(service, "update_issue_comment"):
                        try:
                            update_result = await service.update_issue_comment(
                                repo=repository,
                                comment_id=int(existing_id_raw),
                                body=comment_body,
                            )
                        except (TypeError, ValueError):
                            update_result = {"ok": False, "reasonCode": "invalid_comment_id"}
                        if update_result.get("ok"):
                            applied.append("comment")
                            attempt_comment_id = existing_id_raw
                            comment_body = ""
                        else:
                            reason = str(update_result.get("reasonCode") or "update_failed")
                            if reason == "outcome_unknown":
                                warnings.append(
                                    "GitHub attempt comment update result could not be confirmed; "
                                    "the comment was not retried to avoid a duplicate."
                                )
                                applied.append("comment")
                                attempt_comment_id = existing_id_raw
                                comment_body = ""
                    else:
                        warnings.append(reconciliation.summary)
                        applied.append("comment")
                        attempt_comment_id = reconciliation.comment_id
                        comment_body = ""
        if comment_body and hasattr(service, "create_issue_comment"):
            create_result = await service.create_issue_comment(
                repo=repository, issue_number=issue_number, body=comment_body
            )
            if create_result.get("ok"):
                applied.append("comment")
                attempt_comment_id = create_result.get("commentId")
                comment_body = ""
            elif str(create_result.get("reasonCode") or "") == "outcome_unknown":
                warnings.append(
                    "GitHub issue status was updated, but the automation comment "
                    "result could not be confirmed; reconcile by stable attempt "
                    "marker before retrying creation."
                )
                comment_body = ""
            else:
                from moonmind.workflows.temporal.github_issue_attempts import (
                    redacted_error_summary as _redacted_summary,
                )

                summary_text = _redacted_summary(str(create_result.get("summary") or "comment rejected"))
                return ToolResult(
                    status="FAILED",
                    outputs={
                        "issueRef": issue_ref,
                        "issueUrl": issue_url,
                        "appliedActions": applied,
                        "confirmedState": updated_issue.get("state"),
                        "confirmedLabels": updated_issue.get("labels"),
                        "commentStatus": "rejected",
                        "attemptId": handoff.attempt_id if handoff is not None else "",
                        "summary": (
                            "GitHub issue status was updated, but the automation "
                            f"comment failed. {summary_text}"
                        ).strip(),
                    },
                )
    async with httpx.AsyncClient(
        timeout=_GITHUB_ISSUE_MUTATION_TIMEOUT_SECONDS
    ) as client:
        if comment_body:
            try:
                comment_response = await client.post(
                    f"https://api.github.com/repos/{repository}/issues/{issue_number}/comments",
                    headers=headers,
                    json={"body": comment_body},
                )
                comment_response.raise_for_status()
                applied.append("comment")
            except httpx.HTTPStatusError as exc:
                summary = service._github_permission_summary(exc.response)
                return ToolResult(
                    status="FAILED",
                    outputs={
                        "issueRef": issue_ref,
                        "issueUrl": issue_url,
                        "appliedActions": applied,
                        "confirmedState": updated_issue.get("state"),
                        "confirmedLabels": updated_issue.get("labels"),
                        "commentStatus": "rejected",
                        "summary": (
                            "GitHub issue status was updated, but the automation "
                            f"comment failed with HTTP {exc.response.status_code}. "
                            f"{summary}"
                        ).strip(),
                    },
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                warnings.append(
                    "GitHub issue status was updated, but the automation comment "
                    f"result could not be confirmed after {exc.__class__.__name__}; "
                    "the comment was not retried to avoid a duplicate."
                )
    summary = f"Updated GitHub issue {issue_ref} with mode {mode}."
    outputs: dict[str, Any] = {
        "issueUrl": issue_url,
        "appliedActions": applied,
        "confirmedState": updated_issue.get("state"),
        "confirmedLabels": updated_issue.get("labels"),
        "lifecycleSettled": interpret_issue(updated_issue).settled if isinstance(updated_issue, Mapping) else interpretation.settled,
        "transition": decision.to_dict(),
        "mutationOutcome": outcome.outcome,
        "summary": summary,
        "attemptId": handoff.attempt_id if handoff is not None else "",
        "deploymentId": handoff.deployment_id if handoff is not None else "",
        "attemptActivity": handoff.activity if handoff is not None else "",
        "attemptCommentId": attempt_comment_id,
        "attemptHandoff": handoff.to_dict() if handoff is not None else None,
        "sideEffect": {
            "effectClass": "external_non_idempotent",
            "kind": "github",
            "operation": (
                "github.issue.close"
                if actions.get("closeIssue")
                else "github.issue.update"
            ),
            "target": issue_url,
            "summary": summary,
        },
    }
    if warnings:
        outputs["warnings"] = warnings
        outputs["commentStatus"] = "unconfirmed"
    if child_gate is not None:
        # Req 6 evidence: the controlling attempt stays pinned on child work.
        outputs["childAttempt"] = child_gate["decision"]
        outputs["childKind"] = child_gate["childKind"]
    if inputs.get("mutationIssuedBeforeCheck") is True or inputs.get("mutation_issued_before_check") is True:
        # Acceptance D honesty: an already-issued delayed mutation is never
        # falsely reported as fenced by this later check (unfenced race note).
        outputs["mutationFenced"] = check_delayed_mutation_fenced(mutation_issued_before_check=True)
    return ToolResult(
        status="COMPLETED",
        outputs=outputs,
    )


def _failed_attempt_evidence(inputs: Mapping[str, Any], *keys: str) -> dict[str, Any]:
    """Return the first mapping-valued finalizer evidence block in *inputs*."""
    for key in keys:
        value = inputs.get(key)
        if isinstance(value, Mapping):
            return dict(value)
    return {}


async def finalize_github_issue_failed_attempt(
    inputs: Mapping[str, Any],
    _context: Mapping[str, Any] | None = None,
    *,
    github_service_factory: Callable[[], GitHubService] = GitHubService,
) -> ToolResult:
    try:
        return await _finalize_github_issue_failed_attempt(inputs, _context, github_service_factory=github_service_factory)
    except ValueError as exc:
        return ToolResult(status="FAILED", outputs={
            "released": False, "workspaceRetained": True,
            "reasonCode": str(exc).split(":", 1)[0], "summary": str(exc),
        })


async def _finalize_github_issue_failed_attempt(
    inputs: Mapping[str, Any],
    _context: Mapping[str, Any] | None = None,
    *,
    github_service_factory: Callable[[], GitHubService] = GitHubService,
) -> ToolResult:
    """Finalize a failed/canceled controlling attempt with a safe release handoff.

    Durable failed-path counterpart to the success-path
    :func:`update_github_issue_status` ``finalize_after_pr_or_done`` mode
    (MoonLadderStudios/MoonMind#4179): the controlling workflow's terminal
    failure, exhausted-retries, blocked-outcome, and intentional-cancellation
    paths invoke this tool instead of stopping without changing GitHub. The
    outcome mapper keeps internal step failures, remediation iterations, and
    legitimate review waits non-releasing, so reaching this tool with one of
    those outcomes reports ``retained`` without GitHub effects. Abrupt
    termination, timeout, and disconnect outcomes stay potentially unfinalized
    with recoverable local pending synchronization, never automatic release.
    """
    from moonmind.workflows.temporal import github_issue_finalization as _finalization
    from moonmind.workflows.temporal.activities.github_issue_finalization_activities import (
        finalize_failed_attempt as _finalize_failed_attempt,
    )

    try:
        repository, issue_number = _github_issue_inputs(inputs)
    except ValueError as exc:
        return ToolResult(
            status="FAILED",
            outputs={"decision": "blocked", "summary": str(exc)},
        )
    issue_ref = f"{repository}#{issue_number}"
    raw_outcome = _first_string(
        inputs.get("executionEvent"),
        inputs.get("execution_event"),
        inputs.get("controllingOutcome"),
        inputs.get("controlling_outcome"),
        inputs.get("outcome"),
        inputs.get("status"),
    )
    mapped = _finalization.execution_event_for_controlling_outcome(raw_outcome)
    execution_event = mapped["event"]
    from_settled = (
        _first_string(inputs.get("fromSettled"), inputs.get("from_settled")) or "in_progress"
    )
    current_labels = _list(inputs.get("currentLabels", inputs.get("current_labels"))) or None
    from temporalio import activity
    store = IssueClaimStore()
    receipt = None
    if activity.in_activity() or (_context or {}).get("execution_owner"):
        receipt = await store.for_execution(claim_owner(_context))
        if receipt is None and await store.active_for_issue(repository, issue_number) is not None:
            raise ValueError("active_attempt_conflict: finalizer does not own this issue's durable claim")
    remaining_requirements = inputs.get("remainingRequirements")
    if remaining_requirements is None:
        remaining_requirements = inputs.get("remaining_requirements")
    retry_history = inputs.get("retryHistory")
    if retry_history is None:
        retry_history = inputs.get("retry_history", [])
    if _truthy(inputs.get("terminalIntent")):
        if receipt is None:
            raise ValueError("claim_missing: terminal intent requires its controlling claim")
        if (
            (receipt.repository, receipt.issue_number)
            != (repository.casefold(), issue_number)
            or _first_string(inputs.get("attemptId"), inputs.get("attempt_id"))
            != receipt.attempt_id
        ):
            raise ValueError("substitution_denied: terminal intent must match its claim")
        requirements = _list(remaining_requirements) if remaining_requirements is not None else None
        if requirements is not None and not all(
            isinstance(item, str) and item.strip() for item in requirements
        ):
            raise ValueError("invalid_terminal_intent: remaining requirements must be text")
        intent = {
            "executionEvent": execution_event,
            "assessmentArtifactRef": _first_string(
                inputs.get("assessmentArtifactRef"), inputs.get("assessment_artifact_ref")
            )[:400],
            "reason": redact_comment_body(_first_string(inputs.get("reason")))[:2000],
        }
        if requirements is not None:
            intent["remainingRequirements"] = requirements
        await store.record_finalization(receipt.owner, "intent", intent)
    result = await _finalize_failed_attempt(
        repository=repository,
        issue_number=issue_number,
        execution_event=execution_event,
        from_settled=from_settled,
        current_labels=current_labels,
        writer_evidence=_failed_attempt_evidence(inputs, "writerEvidence", "writer_evidence"),
        mutation_evidence=_failed_attempt_evidence(inputs, "mutationEvidence", "mutation_evidence"),
        preservation_evidence=_failed_attempt_evidence(inputs, "preservationEvidence", "preservation_evidence"),
        disposition_evidence=_failed_attempt_evidence(inputs, "dispositionEvidence", "disposition_evidence"),
        attempt_id=_first_string(inputs.get("attemptId"), inputs.get("attempt_id")),
        primary_outcome=_first_string(inputs.get("primaryOutcome"), inputs.get("primary_outcome")) or execution_event,
        met_requirements=_list(inputs.get("metRequirements", inputs.get("met_requirements"))),
        remaining_requirements=(
            _list(remaining_requirements)
            if remaining_requirements is not None
            else None
        ),
        retry_history=retry_history,
        next_action=_first_string(inputs.get("nextAction"), inputs.get("next_action")),
        reason=_first_string(inputs.get("reason")),
        completion_mode=_first_string(inputs.get("completionMode"), inputs.get("completion_mode")) or "pr_only_handoff",
        review_owner_ended=_truthy(inputs.get("reviewOwnerEnded", inputs.get("review_owner_ended"))),
        cancellation_hold=_truthy(inputs.get("cancellationHold", inputs.get("cancellation_hold"))),
        service=github_service_factory(),
        claim_store=store,
        claim_receipt=receipt,
    )
    outputs: dict[str, Any] = {
        "issueRef": issue_ref,
        "executionEvent": execution_event,
        "mappingAction": mapped["action"],
        "mappingSummary": mapped["summary"],
        "released": result["released"],
        "ownershipEnded": bool(result.get("ownershipEnded")),
        "reasonCode": result["reasonCode"],
        "disposition": result["disposition"],
        "summary": result["summary"],
        "transition": result["transition"],
        "mutation": result["mutation"],
        "mutationOutcome": result["mutationOutcome"],
        "completionRoute": result["completionRoute"],
        "mergeAuthorized": result["mergeAuthorized"],
        "workspaceRetained": result["workspaceRetained"],
        "pendingSync": result["pendingSync"],
        "commentId": result["commentId"],
    }
    return ToolResult(
        status="COMPLETED" if result["released"] else "FAILED",
        outputs=outputs,
    )


async def discover_documents(
    inputs: Mapping[str, Any],
    _context: Mapping[str, Any] | None = None,
) -> ToolResult:
    """Discover .md, .txt, and .tex files in a directory."""

    # Dependency references are resolved by the plan executor before dispatch.
    # Validate those values at this existing effect owner, without changing
    # enforcement for unrelated tools using retained registry snapshots.
    validate_json_value(
        value=inputs,
        schema=default_registry_tool_payload(name=DOCUMENT_DISCOVER_TOOL_NAME)[
            "inputs"
        ]["schema"],
        path=f"{DOCUMENT_DISCOVER_TOOL_NAME}.inputs",
    )
    directory = _string(inputs.get("directory") or inputs.get("path"))
    if not directory:
        return ToolResult(
            status="FAILED",
            outputs={
                "documentPaths": [],
                "error": "Missing required input: directory or path.",
            },
        )

    extensions = frozenset(
        _list(
            inputs.get("extensions")
            or [".md", ".txt", ".tex"]
        )
    )
    if not extensions:
        extensions = frozenset({".md", ".txt", ".tex"})

    normalized_directory = _normalize_document_directory(directory)
    local_root = _resolve_local_document_root(
        directory=normalized_directory,
        inputs=inputs,
        context=_context,
    )
    if local_root is None and not Path(normalized_directory).expanduser().is_absolute():
        repository = _repository_from_inputs_or_context(inputs, _context)
        if repository:
            try:
                document_paths, resolved_ref, truncated, found_directory = (
                    await _discover_github_document_paths(
                        repository=repository,
                        directory=normalized_directory,
                        extensions=extensions,
                        ref=_ref_from_inputs_or_context(inputs, _context),
                    )
                )
            except Exception as exc:
                return ToolResult(
                    status="FAILED",
                    outputs={
                        "documentPaths": [],
                        "error": (
                            "Directory does not exist in local repo roots and remote "
                            f"repository discovery failed for {directory}: {exc}"
                        ),
                    },
                )
            if not found_directory:
                return ToolResult(
                    status="FAILED",
                    outputs={
                        "documentPaths": [],
                        "error": (
                            "Directory does not exist or is not a directory in "
                            f"repository {repository}: {directory}"
                        ),
                    },
                )
            if truncated:
                return ToolResult(
                    status="FAILED",
                    outputs={
                        "documentPaths": [],
                        "error": (
                            "GitHub returned a truncated repository tree for "
                            f"{_github_repository_slug(repository) or repository}@"
                            f"{resolved_ref}; remote document discovery cannot "
                            "produce a complete listing for "
                            f"{normalized_directory or '<repo root>'}"
                        ),
                    },
                )
            return ToolResult(
                status="COMPLETED",
                outputs={
                    "directory": normalized_directory,
                    "repository": _github_repository_slug(repository) or repository,
                    "ref": resolved_ref,
                    "source": "github",
                    "extensions": sorted(extensions),
                    "documentCount": len(document_paths),
                    "documentPaths": document_paths,
                    "truncated": truncated,
                },
            )

    if local_root is None:
        return ToolResult(
            status="FAILED",
            outputs={
                "documentPaths": [],
                "error": f"Directory does not exist or is not a directory: {directory}",
            },
        )

    root, output_base = local_root
    document_paths: list[str] = []
    for ext in extensions:
        pattern = f"*{ext}"
        for path in root.rglob(pattern):
            if path.is_file():
                document_paths.append(path.relative_to(output_base).as_posix())

    document_paths = sorted(document_paths)

    return ToolResult(
        status="COMPLETED",
        outputs={
            "directory": str(root),
            "source": "filesystem",
            "extensions": sorted(extensions),
            "documentCount": len(document_paths),
            "documentPaths": document_paths,
        },
    )

def _document_update_task_payload(
    *,
    document_path: str,
    task_payload: Mapping[str, Any],
    traceability: Mapping[str, Any],
    depends_on: Sequence[str],
    source_directory: str,
) -> tuple[str, dict[str, Any]]:
    instructions = (
        f"Update the technical document at {document_path} to align with the current "
        "codebase implementation. Follow the document-update skill workflow."
    )
    runtime = _mapping(task_payload.get("runtime"))
    publish = _mapping(task_payload.get("publish"))
    repository = _string(task_payload.get("repository") or task_payload.get("repo"))
    task_inputs = {
        "document_path": document_path,
        "source_directory": source_directory,
    }
    task: dict[str, Any] = {
        "title": f"Document update: {Path(document_path).name}",
        "instructions": instructions,
        "inputs": dict(task_inputs),
        "skill": {
            "name": "document-update",
            "args": dict(task_inputs),
        },
    }
    if runtime:
        task["runtime"] = runtime
    if publish:
        task["publish"] = publish
    if repository:
        task["repository"] = repository
    if depends_on:
        task["dependsOn"] = list(depends_on)
    selected_skill = _string(traceability.get("selectedSkill") or traceability.get("selected_skill"))
    if selected_skill:
        metadata = task.setdefault("metadata", {})
        moonmind = metadata.setdefault("moonmind", {})
        moonmind["selectedSkill"] = selected_skill
        metadata["moonmind"] = moonmind
        task["metadata"] = metadata
    return task["title"], task

async def create_document_update_tasks_from_paths(
    inputs: Mapping[str, Any],
    _context: Mapping[str, Any] | None = None,
    *,
    execution_creator: ExecutionCreator | None = None,
) -> ToolResult:
    """Create document-update tasks from a list of document paths."""

    if execution_creator is None:
        raise ValueError("execution_creator is required for document update workflow creation.")

    context = _context or {}
    previous_outputs = _mapping(context.get("previousOutputs") or context.get("previous_outputs"))
    document_paths: list[str] = []
    raw_paths = inputs.get("documentPaths") or inputs.get("document_paths")
    if isinstance(raw_paths, Sequence) and not isinstance(raw_paths, (str, bytes, bytearray)):
        document_paths = [str(p) for p in raw_paths if _string(p)]
    if not document_paths and previous_outputs:
        raw_paths = previous_outputs.get("documentPaths") or previous_outputs.get("document_paths")
        if isinstance(raw_paths, Sequence) and not isinstance(raw_paths, (str, bytes, bytearray)):
            document_paths = [str(p) for p in raw_paths if _string(p)]

    orchestration_payload = _mapping(
        inputs.get("documentUpdateOrchestration")
        or inputs.get("document_update_orchestration")
    )
    task_payload = _mapping(
        orchestration_payload.get("task")
        or inputs.get("task")
    )
    traceability = _mapping(
        orchestration_payload.get("traceability")
        or inputs.get("traceability")
    )
    source_directory = _string(
        traceability.get("sourceDirectory")
        or traceability.get("source_directory")
        or inputs.get("sourceDirectory")
        or inputs.get("source_directory")
        or ""
    )
    repository = _string(task_payload.get("repository") or task_payload.get("repo"))
    owner_id = (
        _string(task_payload.get("ownerId") or task_payload.get("owner_id"))
        or _string(inputs.get("ownerId") or inputs.get("owner_id"))
        or _string(context.get("ownerId") or context.get("owner_id"))
        or None
    )
    owner_type = (
        _string(task_payload.get("ownerType") or task_payload.get("owner_type"))
        or _string(inputs.get("ownerType") or inputs.get("owner_type"))
        or _string(context.get("ownerType") or context.get("owner_type"))
        or None
    )

    tasks: list[dict[str, Any]] = []
    dependencies: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    previous_workflow_id = ""

    for index, document_path in enumerate(document_paths, start=1):
        base_result = {
            "documentIndex": index,
            "documentPath": document_path,
        }
        depends_on = [previous_workflow_id] if previous_workflow_id else []
        title, task = _document_update_task_payload(
            document_path=document_path,
            task_payload=task_payload,
            traceability=traceability,
            depends_on=depends_on,
            source_directory=source_directory,
        )
        idempotency_key = _stable_idempotency_key(
            source_issue_key=source_directory,
            story_id=f"doc-{index:03d}",
            issue_key=document_path,
        )
        try:
            created = execution_creator(
                workflow_type="MoonMind.UserWorkflow",
                owner_id=owner_id,
                owner_type=owner_type,
                title=title,
                input_artifact_ref=None,
                plan_artifact_ref=None,
                manifest_artifact_ref=None,
                failure_policy=None,
                initial_parameters={
                    "requestType": "workflow",
                    "repository": repository or None,
                    "targetRuntime": _string(_mapping(task.get("runtime")).get("mode")) or None,
                    "publishMode": _string(_mapping(task.get("publish")).get("mode")) or None,
                    "workflow": task,
                    "traceability": {
                        "sourceDirectory": source_directory,
                    },
                },
                idempotency_key=idempotency_key,
                repository=repository or None,
                integration="document_update",
                summary=f"Document update workflow for {document_path}.",
            )
            if inspect.isawaitable(created):
                created = await created  # type: ignore[assignment]
        except Exception as exc:
            failures.append(
                {
                    **base_result,
                    "errorCode": "task_creation_failed",
                    "message": str(exc) or "Downstream workflow creation failed.",
                    "dependsOn": depends_on,
                }
            )
            remaining = document_paths[index:]
            for skipped_path in remaining:
                failures.append(
                    {
                        "documentIndex": document_paths.index(skipped_path) + 1,
                        "documentPath": skipped_path,
                        "errorCode": "dependency_not_created",
                        "message": "Earlier downstream workflow creation failed.",
                    }
                )
            break

        created_mapping = dict(created)
        workflow_id = _string(
            created_mapping.get("workflowId") or created_mapping.get("workflow_id")
        )
        task_result = {
            **base_result,
            "workflowId": workflow_id,
            "runId": _string(created_mapping.get("runId") or created_mapping.get("run_id")),
            "title": _string(created_mapping.get("title")) or title,
            "created": not bool(created_mapping.get("existing")),
            "existing": bool(created_mapping.get("existing")),
            "dependsOn": depends_on,
            "idempotencyKey": idempotency_key,
        }
        tasks.append(task_result)
        if depends_on:
            dependencies.append(
                {
                    "fromWorkflowId": depends_on[0],
                    "toWorkflowId": workflow_id,
                    "fromDocumentPath": tasks[-2]["documentPath"] if len(tasks) > 1 else "",
                    "toDocumentPath": document_path,
                    "status": "created",
                }
            )
        previous_workflow_id = workflow_id

    if not document_paths:
        status = "no_downstream_tasks"
    elif failures:
        status = "partial" if tasks else "no_downstream_tasks"
    else:
        status = "completed"
    workflow_status = (
        "no_downstream_workflows" if status == "no_downstream_tasks" else status
    )

    return ToolResult(
        status="COMPLETED",
        outputs={
            "documentUpdateOrchestration": {
                "status": status,
                "workflowStatus": workflow_status,
                "documentCount": len(document_paths),
                "createdTaskCount": len(tasks),
                "createdWorkflowCount": len(tasks),
                "dependencyCount": len(dependencies),
                "tasks": tasks,
                "workflows": tasks,
                "workflowMappings": tasks,
                "dependencies": dependencies,
                "failures": failures,
                "traceability": {
                    "sourceDirectory": source_directory,
                },
            }
        },
    )

def register_story_output_tool_handlers(
    dispatcher: Any,
    *,
    execution_creator: ExecutionCreator | None = None,
    artifact_reader: ArtifactReader | None = None,
) -> None:
    async def _create_jira_issues(
        inputs: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        return await create_jira_issues_from_stories(
            inputs,
            context,
            artifact_reader=artifact_reader,
        )

    dispatcher.register_skill(
        skill_name=JIRA_CREATE_ISSUES_TOOL_NAME,
        handler=_create_jira_issues,
    )

    async def _create_jira_implement_tasks(
        inputs: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        return await create_jira_implement_tasks_from_issue_mappings(
            inputs,
            context,
            execution_creator=execution_creator,
        )

    dispatcher.register_skill(
        skill_name=JIRA_IMPLEMENT_TASKS_TOOL_NAME,
        handler=_create_jira_implement_tasks,
    )
    # Breakdown runs planned before the orchestrate presets were retired still
    # name the orchestrate child tool; they get the implement children that
    # replaced it. Keeping the original idempotency prefix lets a retry reuse
    # children it already created. tool_definitions owns when both retire.
    async def _create_retired_jira_orchestrate_tasks(
        inputs: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        return await _create_jira_downstream_tasks_from_issue_mappings(
            inputs,
            context,
            execution_creator=execution_creator,
            idempotency_prefix="jira-orchestrate",
        )

    dispatcher.register_skill(
        skill_name=RETIRED_JIRA_ORCHESTRATE_TASKS_TOOL_NAME,
        handler=_create_retired_jira_orchestrate_tasks,
    )

    async def _create_github_issues(
        inputs: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        return await create_github_issues_from_stories(
            inputs,
            context,
            artifact_reader=artifact_reader,
        )

    dispatcher.register_skill(
        skill_name=GITHUB_CREATE_ISSUES_TOOL_NAME,
        handler=_create_github_issues,
    )

    async def _create_github_issue_implement_workflows(
        inputs: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        return await create_github_issue_implement_workflows_from_issue_mappings(
            inputs,
            context,
            execution_creator=execution_creator,
        )

    dispatcher.register_skill(
        skill_name=GITHUB_IMPLEMENT_WORKFLOWS_TOOL_NAME,
        handler=_create_github_issue_implement_workflows,
    )
    async def _create_retired_github_issue_orchestrate_workflows(
        inputs: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        return await _create_github_downstream_workflows_from_issue_mappings(
            inputs,
            context,
            execution_creator=execution_creator,
            idempotency_prefix="github-issue-orchestrate",
        )

    dispatcher.register_skill(
        skill_name=RETIRED_GITHUB_ORCHESTRATE_WORKFLOWS_TOOL_NAME,
        handler=_create_retired_github_issue_orchestrate_workflows,
    )

    async def _check_jira_blockers(
        inputs: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        return await check_jira_blockers(inputs, context)

    dispatcher.register_skill(
        skill_name=JIRA_CHECK_BLOCKERS_TOOL_NAME,
        handler=_check_jira_blockers,
    )

    async def _load_jira_preset_brief(
        inputs: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        return await load_jira_preset_brief(inputs, context)

    dispatcher.register_skill(
        skill_name=JIRA_LOAD_PRESET_BRIEF_TOOL_NAME,
        handler=_load_jira_preset_brief,
    )

    async def _update_jira_issue_status(
        inputs: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        return await update_jira_issue_status(inputs, context)

    dispatcher.register_skill(
        skill_name=JIRA_UPDATE_ISSUE_STATUS_TOOL_NAME,
        handler=_update_jira_issue_status,
    )

    async def _load_github_issue_preset_brief(
        inputs: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        return await load_github_issue_preset_brief(inputs, context)

    dispatcher.register_skill(
        skill_name=GITHUB_LOAD_ISSUE_PRESET_BRIEF_TOOL_NAME,
        handler=_load_github_issue_preset_brief,
    )

    async def _check_github_issue_blockers(
        inputs: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        return await check_github_issue_blockers(inputs, context)

    dispatcher.register_skill(
        skill_name=GITHUB_CHECK_ISSUE_BLOCKERS_TOOL_NAME,
        handler=_check_github_issue_blockers,
    )

    async def _update_github_issue_status(
        inputs: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        return await update_github_issue_status(inputs, context)

    dispatcher.register_skill(
        skill_name=GITHUB_UPDATE_ISSUE_STATUS_TOOL_NAME,
        handler=_update_github_issue_status,
    )

    async def _finalize_github_issue_failed_attempt(
        inputs: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        return await finalize_github_issue_failed_attempt(inputs, context)

    dispatcher.register_skill(
        skill_name=GITHUB_FINALIZE_FAILED_ATTEMPT_TOOL_NAME,
        handler=_finalize_github_issue_failed_attempt,
    )

    async def _resolve_pull_request_target(
        inputs: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        return await resolve_pull_request_target(inputs, context)

    dispatcher.register_skill(
        skill_name=GITHUB_RESOLVE_PULL_REQUEST_TARGET_TOOL_NAME,
        handler=_resolve_pull_request_target,
    )

    async def _discover_documents(
        inputs: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        return await discover_documents(inputs, context)

    dispatcher.register_skill(
        skill_name=DOCUMENT_DISCOVER_TOOL_NAME,
        handler=_discover_documents,
    )

    async def _create_document_update_tasks(
        inputs: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        return await create_document_update_tasks_from_paths(
            inputs,
            context,
            execution_creator=execution_creator,
        )

    dispatcher.register_skill(
        skill_name=DOCUMENT_UPDATE_TASKS_TOOL_NAME,
        handler=_create_document_update_tasks,
    )

__all__ = [
    "GITHUB_CREATE_ISSUES_TOOL_NAME",
    "GITHUB_IMPLEMENT_WORKFLOWS_TOOL_NAME",
    "JIRA_CHECK_BLOCKERS_TOOL_NAME",
    "JIRA_CREATE_ISSUES_TOOL_NAME",
    "JIRA_IMPLEMENT_TASKS_TOOL_NAME",
    "JIRA_LOAD_PRESET_BRIEF_TOOL_NAME",
    "JIRA_UPDATE_ISSUE_STATUS_TOOL_NAME",
    "GITHUB_LOAD_ISSUE_PRESET_BRIEF_TOOL_NAME",
    "GITHUB_CHECK_ISSUE_BLOCKERS_TOOL_NAME",
    "GITHUB_UPDATE_ISSUE_STATUS_TOOL_NAME",
    "GITHUB_FINALIZE_FAILED_ATTEMPT_TOOL_NAME",
    "GITHUB_RESOLVE_PULL_REQUEST_TARGET_TOOL_NAME",
    "resolve_pull_request_target",
    "finalize_github_issue_failed_attempt",
    "GITHUB_STORY_TOOL_NAMES",
    "JIRA_STORY_TOOL_NAMES",
    "check_jira_blockers",
    "create_github_issue_implement_workflows_from_issue_mappings",
    "create_github_issues_from_stories",
    "create_jira_issues_from_stories",
    "create_jira_implement_tasks_from_issue_mappings",
    "discover_documents",
    "create_document_update_tasks_from_paths",
    "load_jira_preset_brief",
    "update_jira_issue_status",
    "DOCUMENT_DISCOVER_TOOL_NAME",
    "DOCUMENT_UPDATE_TASKS_TOOL_NAME",
    "register_story_output_tool_handlers",
]
