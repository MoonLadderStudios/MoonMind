"""Explain a GitHub issue search that selected nothing, from its own decisions.

The selector already records why it skipped each candidate. This turns those
records into one bounded, saved explanation: no further GitHub reads, and only
issue references, codes and retry times are copied, never issue text or another
attempt's identity.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import Any

from moonmind.workflows.temporal.github_issue_claim_lease import parse_time
from moonmind.workflows.temporal.github_issue_lifecycle import (
    SETTLED_BLOCKED_OPEN_DONE,
    SETTLED_CODE_REVIEW,
    SETTLED_IN_PROGRESS,
)

#: Candidates that can become ready without a person changing the issue.
_WAITING_CATEGORIES = frozenset(
    {"incomplete_prerequisite", "retry_cooldown", "reserved"}
)

_CATEGORY_BY_LIFECYCLE_STATE = {
    SETTLED_BLOCKED_OPEN_DONE: "labeled_done",
    SETTLED_CODE_REVIEW: "in_review",
    SETTLED_IN_PROGRESS: "reserved",
}

#: Codes missing here need a person to look, so they are reported by name as
#: ``needs_attention`` instead of being guessed into another category.
_CATEGORY_BY_REASON = {
    "manual_hold": "manual_hold",
    "operator_hold": "manual_hold",
    "declared_blocker": "declared_blocker",
    "blocked_prerequisite": "incomplete_prerequisite",
    "cooling_down": "retry_cooldown",
    "budget_exhausted": "attempt_limit",
    "retry_exhausted": "attempt_limit",
    "active_attempt_conflict": "reserved",
    "claim_evidence_incomplete": "reserved",
    "live_or_legacy_reservation": "reserved",
    "live_reservation": "reserved",
    "missing_label_with_active_attempt": "reserved",
    "reservation_changed": "reserved",
    "reservation_rejected": "reserved",
    "stale_status_label_unreconciled": "reserved",
    "unleased_reservation": "reserved",
    "author_mismatch": "outside_scope",
    "project_column_changed": "outside_scope",
    "project_view_filter": "outside_scope",
    "github_evidence_unavailable": "evidence_unavailable",
    "candidate_closed": "closed",
}

_DETAILS = {
    "manual_hold": "On a manual hold until a person releases it.",
    "declared_blocker": "Marked as blocked in its labels or description.",
    "labeled_done": "Labeled done but still open, for example a tracker, so it is excluded.",
    "in_review": "Already in code review.",
    "attempt_limit": "Reached its limit of automatic attempts.",
    "reserved": "Reserved by another attempt.",
    "outside_scope": "Outside this search's author or project settings.",
    "evidence_unavailable": "Its attempt history could not be read from GitHub.",
    "closed": "Closed while the search was running.",
}

#: Failures that mean GitHub could not be read, rather than a search whose
#: settings or scan limit stopped it.
_LOOKUP_FAILURES = frozenset(
    {
        "claim_actor_unavailable",
        "claim_rate_limited",
        "github_evidence_unavailable",
        "identity_unavailable",
        "incomplete_evidence",
        "prerequisite_unavailable",
        "project_outcome_unknown",
        "project_provider_unavailable",
        "project_read_incomplete",
        "provider_rate_limited",
        "provider_unavailable",
        "read_failure",
        "search_credential_unavailable",
    }
)

_HEADLINES = {
    "no_matches": "No open issue matched this search.",
    "waiting": (
        "Matching issues are waiting. A later run can select one once the work "
        "or retry time it waits for has passed."
    ),
    "excluded": (
        "Every matching issue is excluded, or waits for one that is. Running the "
        "search again does not change that until someone updates a hold, label, "
        "limit, or search setting."
    ),
    "lookup_unavailable": (
        "GitHub could not be read completely, so this search cannot tell whether "
        "an issue was ready. Do not read this as an empty or blocked queue."
    ),
    "incomplete": "The search stopped before it checked every matching issue.",
}


def skip_category(reason: str, lifecycle_state: str | None = None) -> str:
    """Operator-facing category for one recorded rejection."""
    if reason == "lifecycle_ineligible":
        return _CATEGORY_BY_LIFECYCLE_STATE.get(
            lifecycle_state or "", "needs_attention"
        )
    return _CATEGORY_BY_REASON.get(reason, "needs_attention")


def _explained_issue(sample: Mapping[str, Any], repository: str) -> dict[str, Any]:
    reason = str(sample["reasonCode"])
    state = sample.get("lifecycleState")
    category = skip_category(reason, state)
    item: dict[str, Any] = {
        "issue": f"{repository}#{sample['issueNumber']}",
        "category": category,
        "reasonCode": reason,
    }
    detail = _DETAILS.get(category)
    if category == "incomplete_prerequisite":
        prerequisite = sample.get("prerequisite")
        if prerequisite:
            item["prerequisite"] = prerequisite
        detail = (
            f"Waiting for {prerequisite or 'a prerequisite'}, which is not complete."
        )
    elif category == "evidence_unavailable" and sample.get("prerequisite"):
        item["prerequisite"] = sample["prerequisite"]
        detail = f"Could not authorize a GitHub read for {item['prerequisite']}."
    elif category == "retry_cooldown":
        claim = sample.get("claimEvidence") or {}
        retry = claim.get("retry") or {}
        retry_at = parse_time(retry.get("cooldownUntil") or claim.get("cooldownUntil"))
        detail = "Cooling down after an earlier attempt."
        if retry_at is not None:
            item["retryAt"] = retry_at.isoformat()
            detail += f" It can be retried after {retry_at:%Y-%m-%d %H:%M:%S} UTC."
    elif category == "needs_attention":
        detail = f"Needs attention: {str(state or reason).replace('_', ' ')}."
    item["detail"] = detail
    return item


def _can_clear(issue: str, skipped: Mapping[str, tuple[str, str | None]]) -> bool:
    """Whether a waiting issue can become ready without a person stepping in.

    A prerequisite chain that ends at an issue this same search found excluded
    cannot: that is the queue where retrying never helps.
    """
    seen = set()
    while issue in skipped and issue not in seen:
        seen.add(issue)
        category, prerequisite = skipped[issue]
        if category != "incomplete_prerequisite":
            return category in {*_WAITING_CATEGORIES, "closed"}
        issue = str(prerequisite).casefold()
    return True


def explain_search(result: Mapping[str, Any], repository: str) -> dict[str, Any]:
    """One bounded explanation of a search result that selected no issue."""
    evidence = result.get("searchEvidence") or {}
    issues = [
        _explained_issue(sample, repository)
        for sample in evidence.get("rejectedCandidates") or []
    ]
    # The whole scan, because an issue past the samples can decide the verdict.
    skipped = {
        f"{repository}#{number}".casefold(): skip
        for number, skip in (evidence.get("skippedIssues") or {}).items()
    }
    counts = Counter(category for category, _prerequisite in skipped.values())
    reason = result.get("reasonCode")
    if reason in _LOOKUP_FAILURES or counts["evidence_unavailable"]:
        outcome = "lookup_unavailable"
    elif result.get("disposition") != "idle":
        outcome = "incomplete"
    elif any(
        category in _WAITING_CATEGORIES and _can_clear(issue, skipped)
        for issue, (category, _prerequisite) in skipped.items()
    ):
        outcome = "waiting"
    elif counts.total() > counts["closed"]:
        outcome = "excluded"
    else:
        outcome = "no_matches"
    explanation: dict[str, Any] = {
        "outcome": outcome,
        "headline": _HEADLINES[outcome],
        "skippedCount": counts.total(),
        "issues": issues,
        "truncated": counts.total() > len(issues),
    }
    if reason:
        explanation["reasonCode"] = reason
    return explanation
