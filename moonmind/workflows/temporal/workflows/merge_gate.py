"""Temporal workflow boundary for post-publish merge automation gates."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from moonmind.schemas.temporal_models import (
        MergeAutomationConfigModel,
        MergeAutomationGateStateModel,
        MergeAutomationReviewLoopModel,
        MergeAutomationStartInput,
        PullRequestRefModel,
        ReadinessBlockerModel,
        ReadinessEvidenceModel,
        ResolverRunRefModel,
    )
    from moonmind.utils.logging import scrub_github_tokens

TERMINAL_BLOCKER_KINDS = {
    "automated_review_request_failed",
    "pull_request_closed",
    "stale_revision",
    "policy_denied",
}
BASE_KNOWN_BLOCKER_KINDS = {
    "checks_running",
    "checks_failed",
    "automated_review_pending",
    "automated_review_request_failed",
    "jira_status_pending",
    "pull_request_closed",
    "stale_revision",
    "policy_denied",
    "external_state_unavailable",
}
ACTIONABLE_MERGE_CONFLICT_BLOCKER_KINDS = {"merge_conflict"}
NON_BLOCKING_BLOCKER_KINDS = {
    "checks_failed",
    *ACTIONABLE_MERGE_CONFLICT_BLOCKER_KINDS,
}
BLOCKER_KIND_ALIASES = {
    "merge_conflicts": "merge_conflict",
}
DEFAULT_ACTIVITY_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=5,
)
FINISH_MODE_MERGE = "merge"
FINISH_MODE_FIX_ONLY = "fix_only"
FINISH_MODE_REVIEW_ONLY = "review_only"
MERGE_AUTOMATION_RESOLVER_PRIORITY = 10
DEFAULT_RESOLVER_TIMEOUT_SECONDS = 12600
_TOKEN_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)(token|password|authorization|cookie)=\S+"
)

def _compact_text(value: object) -> str | None:
    candidate = str(value or "").strip()
    return candidate or None

def sanitize_blocker_summary(value: str | None) -> str:
    """Return a compact blocker summary safe for workflow state and UI."""

    text = scrub_github_tokens(str(value or "")).strip()
    text = re.sub(r"(?i)\btoken=\[REDACTED\]", "token:<redacted>", text)
    text = _TOKEN_ASSIGNMENT_PATTERN.sub(r"\1:<redacted>", text)
    return (text or "External readiness is blocked.")[:500]

def _normalize_blocker_kind(
    value: object,
    *,
    actionable_merge_conflicts: bool,
) -> str:
    kind = str(value or "external_state_unavailable").strip()
    if actionable_merge_conflicts:
        return BLOCKER_KIND_ALIASES.get(kind, kind)
    return kind

def _blocker_from_mapping(
    payload: Mapping[str, Any],
    kind: str,
    *,
    actionable_merge_conflicts: bool,
) -> ReadinessBlockerModel:
    known_kinds = set(BASE_KNOWN_BLOCKER_KINDS)
    if actionable_merge_conflicts:
        known_kinds.update(ACTIONABLE_MERGE_CONFLICT_BLOCKER_KINDS)
    if kind not in known_kinds:
        kind = "external_state_unavailable"
    return ReadinessBlockerModel.model_validate(
        {
            "kind": kind,
            "summary": sanitize_blocker_summary(payload.get("summary")),
            "retryable": bool(payload.get("retryable", True)),
            "source": payload.get("source"),
            "providerFailure": payload.get("providerFailure"),
        }
    )

def _is_non_blocking_blocker(
    kind: str,
    *,
    actionable_merge_conflicts: bool,
) -> bool:
    if kind in ACTIONABLE_MERGE_CONFLICT_BLOCKER_KINDS and not actionable_merge_conflicts:
        return False
    return kind in NON_BLOCKING_BLOCKER_KINDS

def _default_blocker(kind: str, summary: str, *, retryable: bool, source: str) -> dict[str, Any]:
    return {
        "kind": kind,
        "summary": summary,
        "retryable": retryable,
        "source": source,
    }


def classify_readiness(
    payload: Mapping[str, Any],
    *,
    tracked_head_sha: str,
    actionable_merge_conflicts: bool = True,
    actionable_ci_failures: bool = True,
    allow_conflict_repair_without_ci: bool = True,
    allow_review_during_ci: bool = False,
) -> ReadinessEvidenceModel:
    """Normalize provider readiness evidence into bounded merge-gate evidence."""

    head_sha = str(payload.get("headSha") or payload.get("head_sha") or "").strip()
    pull_request_merged = (
        payload.get("pullRequestMerged") is True
        or payload.get("pull_request_merged") is True
    )
    known_ci_failure = actionable_ci_failures and not pull_request_merged and any(
        isinstance(raw, Mapping) and raw.get("kind") == "checks_failed"
        for raw in payload.get("blockers") or []
    )
    conflict_without_ci = (
        allow_conflict_repair_without_ci
        and actionable_merge_conflicts
        and not pull_request_merged
        and payload.get("checksReported", payload.get("checks_reported")) is False
        and any(
            isinstance(raw, Mapping)
            and _normalize_blocker_kind(
                raw.get("kind"), actionable_merge_conflicts=True
            )
            in ACTIONABLE_MERGE_CONFLICT_BLOCKER_KINDS
            for raw in payload.get("blockers") or []
        )
    )
    review_during_ci = (
        allow_review_during_ci
        and not pull_request_merged
        and payload.get("pullRequestOpen") is True
        and payload.get("checksActiveForReview") is True
        and payload.get("checksComplete") is False
        and all(
            isinstance(raw, Mapping) and raw.get("kind") == "checks_running"
            for raw in payload.get("blockers") or []
        )
    )
    blockers: list[ReadinessBlockerModel] = []
    actionable_merge_conflict_seen = False
    if not pull_request_merged and head_sha != str(tracked_head_sha).strip():
        blockers.append(
            ReadinessBlockerModel(
                kind="stale_revision",
                summary="Pull request revision changed before the gate opened.",
                retryable=False,
                source="github",
            )
        )

    for raw in payload.get("blockers") or []:
        if isinstance(raw, Mapping):
            kind = _normalize_blocker_kind(
                raw.get("kind"),
                actionable_merge_conflicts=actionable_merge_conflicts,
            )
            if kind == "checks_running" and (
                known_ci_failure or conflict_without_ci or review_during_ci
            ):
                # Admit the existing resolver to repair a completed failure;
                # missing CI also cannot start on a conflicted pull request.
                continue
            if _is_non_blocking_blocker(
                kind,
                actionable_merge_conflicts=actionable_merge_conflicts,
            ):
                if kind in ACTIONABLE_MERGE_CONFLICT_BLOCKER_KINDS:
                    actionable_merge_conflict_seen = True
                continue
            blockers.append(
                _blocker_from_mapping(
                    raw,
                    kind,
                    actionable_merge_conflicts=actionable_merge_conflicts,
                )
            )

    if not pull_request_merged and (
        payload.get("pullRequestOpen") is False
        or payload.get("pull_request_open") is False
    ):
        blockers.append(
            ReadinessBlockerModel.model_validate(
                _default_blocker(
                    "pull_request_closed",
                    "Pull request is closed.",
                    retryable=False,
                    source="github",
                )
            )
        )
    if payload.get("policyAllowed") is False or payload.get("policy_allowed") is False:
        blockers.append(
            ReadinessBlockerModel.model_validate(
                _default_blocker(
                    "policy_denied",
                    "Merge automation policy denied resolver launch.",
                    retryable=False,
                    source="policy",
                )
            )
        )
    if not (known_ci_failure or conflict_without_ci or review_during_ci) and (
        payload.get("checksComplete") is False
        or payload.get("checks_complete") is False
    ):
        blockers.append(
            ReadinessBlockerModel.model_validate(
                _default_blocker(
                    "checks_running",
                    "Required checks are still running.",
                    retryable=True,
                    source="github",
                )
            )
        )
    if (
        payload.get("automatedReviewComplete") is False
        or payload.get("automated_review_complete") is False
    ):
        blockers.append(
            ReadinessBlockerModel.model_validate(
                _default_blocker(
                    "automated_review_pending",
                    "Automated review has not completed.",
                    retryable=True,
                    source="github",
                )
            )
        )
    if payload.get("jiraStatusAllowed") is False or payload.get("jira_status_allowed") is False:
        blockers.append(
            ReadinessBlockerModel.model_validate(
                _default_blocker(
                    "jira_status_pending",
                    "Jira status is not yet allowed for merge automation.",
                    retryable=True,
                    source="jira",
                )
            )
        )

    deduped: list[ReadinessBlockerModel] = []
    seen: set[tuple[str, str]] = set()
    for blocker in blockers:
        key = (blocker.kind, blocker.summary)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(blocker)

    explicit_ready = bool(payload.get("ready", False)) and not pull_request_merged
    checks_are_failing = (
        payload.get("checksPassing") is False
        or payload.get("checks_passing") is False
    )
    checks_are_complete = not (
        payload.get("checksComplete") is False
        or payload.get("checks_complete") is False
    )
    checks_failed_but_actionable = (
        not pull_request_merged
        and (known_ci_failure or (checks_are_failing and checks_are_complete))
    )
    ready = (
        explicit_ready
        or checks_failed_but_actionable
        or actionable_merge_conflict_seen
        or review_during_ci
    ) and not deduped
    return ReadinessEvidenceModel.model_validate(
        {
            **dict(payload),
            "headSha": head_sha,
            "ready": ready,
            "pullRequestMerged": pull_request_merged,
            "blockers": [b.model_dump(by_alias=True) for b in deduped],
        }
    )


def deterministic_resolver_idempotency_key(
    *,
    parent_workflow_id: str,
    repo: str,
    pr_number: int,
    head_sha: str,
) -> str:
    # Keep full parent/repo/SHA identity in payload/search attributes and use a
    # bounded digest in the workflow id to avoid projection and UI path limits.
    identity = "\x1f".join(
        [
            str(parent_workflow_id).strip(),
            str(repo).strip(),
            str(pr_number).strip(),
            str(head_sha).strip(),
        ]
    )
    digest = sha256(identity.encode("utf-8")).hexdigest()[:16]
    pr_prefix = re.sub(r"[^a-zA-Z0-9_.-]", "-", str(pr_number).strip())[:12] or "pr"
    head_prefix = (
        re.sub(r"[^a-zA-Z0-9_.-]", "-", str(head_sha).strip())[:12] or "head"
    )
    return f"resolver:pr:{pr_prefix}:head:{head_prefix}:h:{digest}"

def legacy_resolver_idempotency_key(
    *,
    parent_workflow_id: str,
    repo: str,
    pr_number: int,
    head_sha: str,
) -> str:
    # Preserve the exact pre-hash child workflow id for workflow replay.
    return f"resolver:{parent_workflow_id}:pr:{pr_number}:head:{head_sha}"

def _parsed_review_loop(
    review_loop: Mapping[str, Any] | MergeAutomationReviewLoopModel | None,
) -> MergeAutomationReviewLoopModel | None:
    if review_loop is None:
        return None
    if isinstance(review_loop, MergeAutomationReviewLoopModel):
        return review_loop
    if isinstance(review_loop, Mapping):
        return MergeAutomationReviewLoopModel.model_validate(dict(review_loop))
    return None


def build_resolver_run_request(
    *,
    parent_workflow_id: str,
    pull_request: Mapping[str, Any] | PullRequestRefModel,
    jira_issue_key: str | None,
    merge_method: str,
    resolver_template: Mapping[str, Any] | None = None,
    review_loop: Mapping[str, Any] | MergeAutomationReviewLoopModel | None = None,
    finish_mode: str = FINISH_MODE_MERGE,
    legacy_capabilities: bool = False,
) -> dict[str, Any]:
    if str(finish_mode or "").strip() == FINISH_MODE_REVIEW_ONLY:
        raise ValueError("review_only cannot launch a publishing resolver")
    pr = (
        pull_request
        if isinstance(pull_request, PullRequestRefModel)
        else PullRequestRefModel.model_validate(pull_request)
    )
    template = resolver_template if isinstance(resolver_template, Mapping) else {}
    target_runtime = _compact_text(template.get("targetRuntime")) or "codex"
    provider_profile = _compact_text(template.get("executionProfileRef"))
    runtime_model = _compact_text(template.get("model"))
    runtime_effort = _compact_text(template.get("effort"))
    resolver_instructions = str(template.get("instructions") or "").strip()
    required_capabilities = [
        str(item).strip()
        for item in (template.get("requiredCapabilities") or [])
        if str(item).strip()
    ]
    if not legacy_capabilities:
        # A managed resolver can edit repository code and must be able to
        # verify those edits. The Docker Backend owns test execution; declaring
        # the requirement lets ordinary admission authorize its scoped token.
        # The legacy branch exists only to replay previously recorded children.
        required_capabilities = list(
            dict.fromkeys(
                [
                    *(value.lower() for value in required_capabilities),
                    "git",
                    "gh",
                    "docker",
                ]
            )
        )
    # The workflow caller reads config.finish_mode from its validated
    # MergeAutomationStartInput, so valid retained history keeps the exact
    # merge/fix_only payload. Do not turn a malformed direct caller's value into
    # merge authority before the runtime action check can inspect it.
    normalized_finish = finish_mode
    if normalized_finish is None:
        normalized_finish = FINISH_MODE_MERGE
    elif isinstance(normalized_finish, str):
        normalized_finish = normalized_finish.strip() or FINISH_MODE_MERGE
    normalized_finish_mode = MergeAutomationConfigModel.model_validate(
        {"finishMode": normalized_finish}
    ).finish_mode
    # Automation may also support native-only modes. The portable pr-resolver
    # Skill still has its own merge/fix_only contract; never expand that child
    # just because the parent configuration accepts another finish mode.
    if normalized_finish_mode not in {FINISH_MODE_MERGE, FINISH_MODE_FIX_ONLY}:
        raise ValueError("portable resolver finishMode must be merge or fix_only")
    args = {
        "repo": pr.repo,
        "pr": str(pr.number),
        "mergeMethod": merge_method,
        "finishMode": normalized_finish_mode,
    }
    template_inputs = template.get("inputs")
    return_to_gate = (
        isinstance(template_inputs, Mapping)
        and template_inputs.get("returnToGate") is True
    )
    if return_to_gate:
        args["returnToGate"] = True
    if (
        isinstance(template_inputs, Mapping)
        and template_inputs.get("maxIterations") is not None
    ):
        iterations = template_inputs["maxIterations"]
        if (
            isinstance(iterations, bool)
            or not str(iterations).isdigit()
            or not 1 <= int(iterations) <= 50
        ):
            raise ValueError(
                "resolver maxIterations must be an integer between 1 and 50"
            )
        args["maxIterations"] = int(iterations)
    if pr.head_branch:
        args["branch"] = pr.head_branch
    if jira_issue_key:
        args["jiraIssueKey"] = jira_issue_key
    parsed_review_loop = _parsed_review_loop(review_loop)
    review_loop_enabled = bool(
        parsed_review_loop is not None
        and parsed_review_loop.enabled
        and parsed_review_loop.require_fresh_review_for_every_head
    )
    if review_loop_enabled:
        args["reviewProvider"] = parsed_review_loop.provider
        args["requireFreshReview"] = True
    else:
        # The gate owns review effects and rejects a child's review request
        # when it runs no loop. Say so explicitly: without these inputs the
        # child infers a review requirement from repository or task prose and
        # waits on every pass for a review nobody will request.
        args["reviewProvider"] = "none"
        args["requireFreshReview"] = False
    title = f"Resolve PR #{pr.number}"
    runtime_payload: dict[str, Any] = {"mode": target_runtime}
    if provider_profile:
        runtime_payload["executionProfileRef"] = provider_profile
    if runtime_model:
        runtime_payload["model"] = runtime_model
    if runtime_effort:
        runtime_payload["effort"] = runtime_effort
    timeout_policy = (
        dict(template["timeoutPolicy"])
        if isinstance(template.get("timeoutPolicy"), Mapping)
        else {}
    )
    if timeout_policy.get("timeout_seconds") is None:
        timeout_policy["timeout_seconds"] = DEFAULT_RESOLVER_TIMEOUT_SECONDS
    initial_parameters: dict[str, Any] = {
        "repo": pr.repo,
        "repository": pr.repo,
        "priority": MERGE_AUTOMATION_RESOLVER_PRIORITY,
        "publishMode": "auto",
        "targetRuntime": target_runtime,
        "task": {
            "instructions": (
                (
                    f"Resolve and merge pull request {pr.url}. "
                    if normalized_finish_mode == FINISH_MODE_MERGE
                    else (
                        f"Resolve every actionable item on pull request {pr.url} "
                        "and stop without merging it: this run has no merge "
                        "authority, so report review_clean once there is "
                        "nothing left to address. Merge authorization is not "
                        "this run's blocker, so do not wait for the merge gate "
                        "to open. "
                    )
                )
                + "Use pr-resolver and do not create another pull request."
                + (
                    " This run is owned by a merge-automation review loop: pass "
                    f"--review-provider {parsed_review_loop.provider} and "
                    "--require-fresh-review to every pr_resolve_finalize.py "
                    "invocation, and never post the review request yourself."
                    if review_loop_enabled
                    else " This merge automation runs no automated review loop, "
                    "and its gate owns review requirements: pass --review-provider "
                    "none and --no-require-fresh-review to every "
                    "pr_resolve_finalize.py and pr_resolve_orchestrate.py "
                    "invocation, and do not request or wait for an automated "
                    "review. Repository or task guidance about an owning review "
                    "refers to this gate's policy."
                )
                + (
                    " Return external CI/provider waits to this durable parent: "
                    "pass --return-to-gate to pr_resolve_orchestrate.py, retain "
                    "its gatedContinuation, and stop the agent turn on reenter_gate."
                    if return_to_gate
                    else ""
                )
                + (
                    " Pass --finish-mode fix_only to every pr_resolve_finalize.py "
                    "and pr_resolve_orchestrate.py invocation."
                    if normalized_finish_mode == FINISH_MODE_FIX_ONLY
                    else ""
                )
                + ("\n\n" + resolver_instructions if resolver_instructions else "")
            ),
            "tool": {"type": "skill", "name": "pr-resolver"},
            "skill": {"id": "pr-resolver", "args": args},
            "runtime": runtime_payload,
            "publish": {"mode": "auto"},
            "timeoutPolicy": dict(timeout_policy),
        },
        "timeoutPolicy": dict(timeout_policy),
        "workspaceSpec": {
            "repository": pr.repo,
            "branch": pr.head_branch,
            "startingBranch": pr.base_branch,
            "targetBranch": pr.head_branch,
        },
        "mergeGate": {
            "parentWorkflowId": parent_workflow_id,
            "pullRequestUrl": pr.url,
            "headSha": pr.head_sha,
        },
    }
    if required_capabilities:
        initial_parameters["requiredCapabilities"] = required_capabilities
    return {
        "workflow_type": "MoonMind.UserWorkflow",
        "title": title,
        "initial_parameters": initial_parameters,
    }

def build_continue_as_new_input(
    *,
    start_input: Mapping[str, Any] | MergeAutomationStartInput,
    blockers: list[Mapping[str, Any]] | list[ReadinessBlockerModel],
    cycle_count: int,
    resolver_history: list[Mapping[str, Any]] | list[ResolverRunRefModel],
    latest_head_sha: str,
    expire_at: str | None,
    review_cycles: list[Mapping[str, Any]] | None = None,
    active_review_request: Mapping[str, Any] | None = None,
    gate_state: Mapping[str, Any] | MergeAutomationGateStateModel | None = None,
) -> dict[str, Any]:
    """Build the input an idle gate continues as new with.

    Identity, policy and the admitted configuration come from the start input
    unchanged, so a rollover never refreshes defaults or widens authority. The
    wait state replaces the start input's copy: a request settled during this
    run must not come back as active.
    """

    parsed = (
        start_input
        if isinstance(start_input, MergeAutomationStartInput)
        else MergeAutomationStartInput.model_validate(start_input)
    )
    payload = parsed.model_dump(by_alias=True, mode="json")
    payload["pullRequest"]["headSha"] = str(latest_head_sha or parsed.pull_request.head_sha)
    payload["blockers"] = [
        blocker.model_dump(by_alias=True, mode="json")
        if isinstance(blocker, ReadinessBlockerModel)
        else ReadinessBlockerModel.model_validate(blocker).model_dump(
            by_alias=True,
            mode="json",
        )
        for blocker in blockers
    ]
    payload["cycleCount"] = max(0, int(cycle_count))
    payload["resolverHistory"] = [
        ref.model_dump(by_alias=True, mode="json")
        if isinstance(ref, ResolverRunRefModel)
        else ResolverRunRefModel.model_validate(ref).model_dump(
            by_alias=True,
            mode="json",
        )
        for ref in resolver_history
    ]
    payload["reviewCycles"] = [dict(cycle) for cycle in review_cycles or []]
    payload["activeReviewRequest"] = (
        dict(active_review_request) if active_review_request else None
    )
    payload["expireAt"] = expire_at
    payload.pop("gateState", None)
    if gate_state is not None:
        payload["gateState"] = (
            gate_state
            if isinstance(gate_state, MergeAutomationGateStateModel)
            else MergeAutomationGateStateModel.model_validate(gate_state)
        ).model_dump(by_alias=True, mode="json")
    return payload

def _parse_expire_at(value: str | None) -> datetime | None:
    if not value:
        return None
    candidate = str(value).strip()
    if not candidate:
        return None
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed

def _effective_expire_at(
    start_input: MergeAutomationStartInput,
    *,
    started_at: datetime,
) -> datetime | None:
    explicit_expire_at = _parse_expire_at(start_input.expire_at)
    if explicit_expire_at is not None:
        return explicit_expire_at
    expire_after_seconds = start_input.config.timeouts.expire_after_seconds
    if expire_after_seconds is None:
        return None
    return started_at + timedelta(seconds=expire_after_seconds)
