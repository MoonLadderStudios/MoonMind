"""Reader for retained-format GitHub issue attempt comments.

MoonMind no longer writes this format: current handoffs are owned by
``github_issue_attempts`` and published through ``issue_claim_store``. Open
issues may still carry comments marked ``<!-- moonmind-github-attempt:``, so
reconciliation, admission, finalization and legacy cutover keep this parser,
its provenance/schema validator and the portable retry-history reader.

Removal condition: delete this module and its readers once no open issue still
carries the singular ``<!-- moonmind-github-attempt:`` marker.

Account names and copied markers do not establish ownership: readers validate
the trusted poster and referenced history before admitting work.
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence

#: Single supported metadata schema. Unknown versions fail closed.
ATTEMPT_COMMENT_FORMAT_VERSION = "moonmind.github_issue_attempt.v1"

#: Stable per-comment machine marker.
ATTEMPT_MARKER_PREFIX = "<!-- moonmind-github-attempt:"

#: Attempt activity vocabulary (design section 4.1). No equivalent label
#: families are introduced: these values live only inside attempt comments.
ACTIVITY_PREPARING = "preparing"
ACTIVITY_ACTIVE = "active"
ACTIVITY_AWAITING_REVIEW = "awaiting-review"
ACTIVITY_RELEASING = "releasing"
ACTIVITY_RELEASED = "released"
ACTIVITY_ATTENTION = "attention"

ACTIVITIES = frozenset(
    {
        ACTIVITY_PREPARING,
        ACTIVITY_ACTIVE,
        ACTIVITY_AWAITING_REVIEW,
        ACTIVITY_RELEASING,
        ACTIVITY_RELEASED,
        ACTIVITY_ATTENTION,
    }
)

#: Bounded next-action vocabulary for the portable handoff.
NEXT_ACTIONS = frozenset(
    {
        "fresh-retry",
        "continue-implementation",
        "verify",
        "continue-review",
        "finalize-status",
        "obtain-operator-attention",
    }
)

#: Bounded terminal outcome vocabulary. Intermediate (non-terminal) handoffs
#: use ``"pending"``.
OUTCOMES = frozenset(
    {
        "pending",
        "completed",
        "failed",
        "cancelled",
        "blocked",
        "no-work",
    }
)

#: Exact machine-block sentinel the retained writer emitted.
#: Extraction anchors to this sentinel so untrusted report/verification prose
#: cannot inject a competing JSON fence earlier in the comment body.
_METADATA_SENTINEL = f"<!-- {ATTEMPT_COMMENT_FORMAT_VERSION} metadata"

_ATTEMPT_ID_RE = re.compile(r"^att_[0-9a-f]{24}$")
_INSTALLATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_PR_URL_RE = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([1-9]\d*)$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9_./-]{1,200}$")


def _string(value: Any) -> str:
    return str(value or "").strip() if not isinstance(value, bool) else ""


# ---------------------------------------------------------------------------
# Provenance + schema + lineage validation
# ---------------------------------------------------------------------------


def extract_attempt_metadata(body: Any) -> tuple[dict[str, Any] | None, str]:
    """Extract the versioned metadata block from one comment body.

    Returns ``(metadata, error)``. A comment without the machine marker yields
    ``(None, "")``: it is ordinary discussion, not a parse failure. Marker
    present but metadata missing/unparseable yields an explicit error.
    """
    text = str(body or "")
    if ATTEMPT_MARKER_PREFIX not in text:
        return None, ""
    marker_match = re.search(
        r"<!--\s*moonmind-github-attempt:\s*(att_[0-9a-f]{24})\s+v1\s*-->",
        text,
    )
    if not marker_match:
        return None, "unsupported_format: attempt marker is present but malformed"
    # Anchor to the dedicated machine-block sentinel: free-text fields such as
    # lastReport or verificationSummary are untrusted and may themselves
    # contain JSON fences. Only the fence following the exact sentinel is the
    # authoritative metadata block.
    sentinel_idx = text.find(_METADATA_SENTINEL)
    if sentinel_idx == -1:
        return None, "unsupported_format: attempt marker without the versioned metadata block"
    match = re.search(r"```json\s*(\{.*?\})\s*```", text[sentinel_idx:], re.DOTALL)
    if not match:
        return None, "unsupported_format: attempt marker without a machine-readable JSON block"
    try:
        metadata = json.loads(match.group(1))
    except (json.JSONDecodeError, ValueError):
        return None, "unsupported_format: attempt metadata JSON is malformed"
    if not isinstance(metadata, Mapping):
        return None, "unsupported_format: attempt metadata is not an object"
    metadata = dict(metadata)
    # The marker binds the comment to one attempt ID; a mismatched embedded
    # ID is conflicting-copy evidence, surfaced to the caller.
    if metadata.get("attemptId") and metadata["attemptId"] != marker_match.group(1):
        return None, f"conflicting_marker: marker {marker_match.group(1)} disagrees with embedded {metadata.get('attemptId')!r}"
    metadata.setdefault("attemptId", marker_match.group(1))
    return metadata, ""


def validate_attempt_handoff(
    metadata: Mapping[str, Any],
    *,
    repository: str,
    issue_number: int,
    trusted_posters: Sequence[str],
    author_login: str,
) -> dict[str, Any]:
    """Validate one extracted handoff against provenance, schema, and lineage.

    A copied machine marker is not authentication: the comment author's login
    must exactly match the caller-supplied trusted-poster set. Issue prose is
    never consulted; only this metadata block is validated.
    """

    def _deny(code: str, summary: str) -> dict[str, Any]:
        return {"allowed": False, "reasonCode": code, "summary": summary, "metadata": dict(metadata)}

    trusted = {str(login).strip().lower() for login in trusted_posters if str(login).strip()}
    author = str(author_login or "").strip().lower()
    # Shared GitHub usernames do not separate mutually adversarial devices:
    # trust requires an explicit per-deployment poster allow-list match, never
    # the mere presence of a machine marker.
    if not author or author not in trusted:
        return _deny(
            "untrusted_poster",
            "Comment poster is not in the trusted poster set; a copied machine marker is not authentication.",
        )
    version = _string(metadata.get("formatVersion"))
    if version != ATTEMPT_COMMENT_FORMAT_VERSION:
        return _deny(
            "unsupported_version",
            f"Unsupported attempt format {version!r}; expected {ATTEMPT_COMMENT_FORMAT_VERSION}.",
        )
    if _string(metadata.get("repository")).lower() != _string(repository).lower() or metadata.get("issueNumber") != issue_number:
        return _deny(
            "issue_identity_mismatch",
            f"Attempt targets {metadata.get('repository')}#{metadata.get('issueNumber')}, not {repository}#{issue_number}.",
        )
    if not _ATTEMPT_ID_RE.fullmatch(_string(metadata.get("attemptId"))):
        return _deny("unsupported_format", "Attempt metadata lacks a valid attemptId.")
    if not _INSTALLATION_ID_RE.fullmatch(_string(metadata.get("deploymentId"))):
        return _deny("unsupported_format", "Attempt metadata lacks a valid deploymentId.")
    activity = _string(metadata.get("activity"))
    if activity not in ACTIVITIES:
        return _deny(
            "unsupported_format",
            f"Unsupported activity {activity!r}; use one of {sorted(ACTIVITIES)} without label-family aliases.",
        )
    if _string(metadata.get("outcome")) not in OUTCOMES:
        return _deny("unsupported_format", "Attempt metadata carries an unsupported outcome.")
    if _string(metadata.get("nextAction")) not in NEXT_ACTIONS:
        return _deny("unsupported_format", "Attempt metadata carries an unsupported next action.")
    # Authority-sensitive fields must carry their declared JSON types.
    # Coercion after validation (bool("false") is True) would let a
    # provenance-valid malformed comment flip stop/sequence semantics, so
    # mistyped fields fail closed here instead of being coerced later.
    if "writersStopped" in metadata and not isinstance(metadata.get("writersStopped"), bool):
        return _deny("unsupported_format", "Attempt metadata writersStopped must be a boolean.")
    if "updateSeq" in metadata and (
        not isinstance(metadata.get("updateSeq"), int) or isinstance(metadata.get("updateSeq"), bool)
    ):
        return _deny("unsupported_format", "Attempt metadata updateSeq must be an integer.")
    for _collection_key in ("metRequirements", "remainingRequirements"):
        _collection = metadata.get(_collection_key)
        if _collection is not None and (
            not isinstance(_collection, list) or not all(isinstance(item, str) for item in _collection)
        ):
            return _deny("unsupported_format", f"Attempt metadata {_collection_key} must be a list of strings.")
    _retry_shape = metadata.get("retryHistory")
    if isinstance(_retry_shape, Mapping) and "operatorHold" in _retry_shape and not isinstance(
        _retry_shape.get("operatorHold"), bool
    ):
        return _deny("unsupported_format", "Attempt metadata retryHistory.operatorHold must be a boolean.")
    predecessor = _string(metadata.get("predecessorAttemptId"))
    if predecessor and not _ATTEMPT_ID_RE.fullmatch(predecessor):
        return _deny("invalid_predecessor", f"Predecessor attempt ID {predecessor!r} is malformed.")
    preserved = metadata.get("preservedWork")
    if preserved is not None:
        if not isinstance(preserved, Mapping):
            return _deny("invalid_reference", "preservedWork must be an object when present.")
        pr_url = _string(preserved.get("prUrl"))
        if pr_url:
            pr_match = _PR_URL_RE.fullmatch(pr_url)
            if not pr_match:
                return _deny("invalid_reference", f"Preserved PR URL {pr_url!r} is not a valid GitHub PR URL.")
            if pr_match.group(1).lower() != repository.split("/")[0].lower() or pr_match.group(2).lower() != repository.split("/")[-1].lower():
                return _deny("invalid_reference", f"Preserved PR {pr_url!r} belongs to a different repository than {repository}.")
        for sha_value, label in ((preserved.get("prHeadSha"), "PR head"), (preserved.get("savedSha"), "saved commit")):
            if _string(sha_value) and not _SHA_RE.fullmatch(_string(sha_value).lower()):
                return _deny("invalid_reference", f"{label} SHA {_string(sha_value)!r} is not a 40-character hex commit SHA.")
        if _string(preserved.get("savedBranch")) and not _BRANCH_RE.fullmatch(_string(preserved.get("savedBranch"))):
            return _deny("invalid_reference", "Saved branch name is malformed.")
    retry = metadata.get("retryHistory")
    if retry is not None and not isinstance(retry, Mapping):
        return _deny("unsupported_format", "retryHistory must be an object when present.")
    return {
        "allowed": True,
        "reasonCode": "allowed",
        "summary": f"Validated attempt {metadata.get('attemptId')} ({activity}) for {repository}#{issue_number}.",
        "metadata": dict(metadata),
    }


# ---------------------------------------------------------------------------
# Portable retry history
# ---------------------------------------------------------------------------


def _referenced_attempt_ids(entry: Mapping[str, Any], *keys: str) -> set[str]:
    """Collect well-formed attempt IDs retained inside one chain entry.

    Retained handoffs carry accumulated ``retryHistory.failedAttempts`` and
    ``retryHistory.noProgressAttempts`` (including in redaction tombstones),
    so the references an entry carries are part of the portable retry budget,
    not free text.
    """
    refs: set[str] = set()
    candidates: list[Any] = []
    for key in keys:
        candidates.append(entry.get(key))
    retry_history = entry.get("retryHistory")
    if isinstance(retry_history, Mapping):
        for key in keys:
            candidates.append(retry_history.get(key))
    for candidate in candidates:
        if isinstance(candidate, (list, tuple)):
            for item in candidate:
                if isinstance(item, str) and _ATTEMPT_ID_RE.fullmatch(item.strip()):
                    refs.add(item.strip())
    return refs


def _count_retry_evidence(entries: Sequence[Mapping[str, Any]]) -> tuple[int, int]:
    """Count failures and no-progress signals as a union of direct and retained evidence.

    Direct per-entry outcomes and retained ``failedAttempts`` /
    ``noProgressAttempts`` references are unioned by attempt ID so a current
    handoff carrying retained history cannot silently reset the budget, while
    visible chain entries are never double-counted.
    """
    from moonmind.workflows.temporal.github_issue_attempts import (
        OUTCOME_RUNTIME_UNAVAILABLE,
    )

    failed_ids: set[str] = set()
    no_progress_ids: set[str] = set()
    for index, entry in enumerate(entries):
        attempt_id = _string(entry.get("attemptId")) or f"__entry_{index}"
        outcome = _string(entry.get("outcome"))
        if outcome == OUTCOME_RUNTIME_UNAVAILABLE:
            # The deployment never started a runtime, so this attempt is
            # evidence about the deployment, not about the issue. It stays
            # visible in the chain but is not charged to the allowance.
            continue
        if outcome in {"failed", "blocked"} or bool(entry.get("failed")):
            failed_ids.add(attempt_id)
        if bool(entry.get("noProgress")):
            no_progress_ids.add(attempt_id)
        failed_ids |= _referenced_attempt_ids(entry, "failedAttempts", "failed_attempt_refs", "failedAttemptRefs")
        no_progress_ids |= _referenced_attempt_ids(
            entry, "noProgressAttempts", "no_progress_attempt_refs", "noProgressAttemptRefs"
        )
    # References that resolve to a visible chain entry already counted above
    # add no extra allowance either way; the union keeps them counted once.
    return len(failed_ids), len(no_progress_ids)


def derive_retry_state(
    linked_attempts: Sequence[Mapping[str, Any]],
    *,
    policy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Derive effective retry allowance, cooldown, and hold from GitHub evidence.

    Only the predecessor-linked chain counts: new workflow IDs, device
    (deployment) changes, and label clearing never reset history. Internal
    retries (``internalRetries`` inside one attempt) never create new issue
    attempts. Missing or incompatible policy lineage blocks automatic recovery.
    Simultaneous races (duplicate/conflicting copies or forked successors of
    one predecessor) make the exact global count unknowable: the result is
    then explicitly approximate with no claimed remaining allowance.
    """

    policy = dict(policy or {})
    max_attempts = policy.get("maxAttempts", 3)
    try:
        max_attempts = int(max_attempts)
    except (TypeError, ValueError):
        return _retry_blocked("invalid_policy", "Retry policy maxAttempts is not an integer.")
    expected_lineage = _string(policy.get("lineageRef") or policy.get("lineage_ref"))
    chain: list[Mapping[str, Any]] = [entry for entry in linked_attempts if isinstance(entry, Mapping)]
    # A lineage gap (successor referencing a missing predecessor) is unknown
    # prior work, never a clean slate: block automatic recovery explicitly.
    if any(
        bool(entry.get("lineageGap")) or _string(entry.get("missingPredecessor"))
        for entry in chain
    ):
        return _retry_blocked(
            "lineage_gap",
            "Linked history contains a lineage gap; unknown prior work blocks automatic recovery.",
        )
    failures, no_progress = _count_retry_evidence(chain)
    operator_hold = False
    hold_reason = ""
    cooldown_until = ""
    reset_index = -1
    for index, entry in enumerate(chain):
        retry_history = entry.get("retryHistory") if isinstance(entry.get("retryHistory"), Mapping) else {}
        lineage = _string(entry.get("policyLineage")) or _string(retry_history.get("policyLineage"))
        if expected_lineage and lineage and lineage != expected_lineage:
            return _retry_blocked(
                "incompatible_policy_lineage",
                f"Attempt {entry.get('attemptId')} carries incompatible policy lineage {lineage!r}; automatic recovery is blocked.",
            )
        if not _string(lineage) and chain and expected_lineage:
            return _retry_blocked(
                "missing_policy_lineage",
                "Linked history is missing policy lineage; automatic recovery is blocked rather than assumed fresh.",
            )
        if bool(entry.get("operatorHold")) or bool(retry_history.get("operatorHold")):
            operator_hold = True
            hold_reason = _string(retry_history.get("operatorHoldReason")) or _string(entry.get("operatorHoldReason")) or "operator hold recorded in portable handoff"
        candidate_cooldown = _string(retry_history.get("cooldownUntil")) or _string(entry.get("cooldownUntil"))
        if candidate_cooldown > cooldown_until:
            cooldown_until = candidate_cooldown
        reset = retry_history.get("authorizedReset") or entry.get("authorizedReset")
        if isinstance(reset, Mapping) and _string(reset.get("resetBy")) and _string(reset.get("resetReason")) and _string(reset.get("resetAt")):
            reset_index = index
    if reset_index >= 0:
        failures, no_progress = _count_retry_evidence(chain[reset_index + 1 :])
        if not any(
            bool(entry.get("operatorHold"))
            or bool(((entry.get("retryHistory") or {}) if isinstance(entry.get("retryHistory"), Mapping) else {}).get("operatorHold"))
            for entry in chain[reset_index + 1 :]
        ):
            operator_hold = False
            hold_reason = ""
    # Forked successors of one predecessor (or duplicate/conflicting markers
    # reported by the caller) mean the exact global count cannot be claimed.
    successor_counts: dict[str, int] = {}
    for entry in chain:
        predecessor = _string(entry.get("predecessorAttemptId"))
        if predecessor:
            successor_counts[predecessor] = successor_counts.get(predecessor, 0) + 1
    raced = any(count > 1 for count in successor_counts.values()) or bool(policy.get("raceObserved"))
    attempts_observed = len(chain)
    if raced:
        return {
            "blocked": True,
            "reasonCode": "race_approximate",
            "summary": "Simultaneous duplicate starts observed; no exact global retry count is claimed.",
            "attemptsObserved": attempts_observed,
            "failuresRetained": failures,
            "noProgressRetained": no_progress,
            "remainingAllowance": None,
            "cooldownUntil": cooldown_until,
            "operatorHold": operator_hold,
            "operatorHoldReason": hold_reason,
            "approximate": True,
        }
    remaining: int | None = max(0, max_attempts - failures)
    if operator_hold:
        return {
            "blocked": True,
            "reasonCode": "operator_hold",
            "summary": f"Operator hold active: {hold_reason or 'manual intervention required'}. No automatic replacement is scheduled.",
            "attemptsObserved": attempts_observed,
            "failuresRetained": failures,
            "noProgressRetained": no_progress,
            "remainingAllowance": remaining,
            "cooldownUntil": cooldown_until,
            "operatorHold": True,
            "operatorHoldReason": hold_reason,
            "approximate": False,
        }
    if remaining is not None and remaining <= 0:
        return {
            "blocked": True,
            "reasonCode": "retry_budget_exhausted",
            "summary": f"Retry budget exhausted ({failures} linked failures against allowance {max_attempts}); attention required.",
            "attemptsObserved": attempts_observed,
            "failuresRetained": failures,
            "noProgressRetained": no_progress,
            "remainingAllowance": 0,
            "cooldownUntil": cooldown_until,
            "operatorHold": False,
            "operatorHoldReason": "",
            "approximate": False,
        }
    return {
        "blocked": False,
        "reasonCode": "retry_allowed",
        "summary": f"{remaining} of {max_attempts} automatic attempts remain from portable GitHub history.",
        "attemptsObserved": attempts_observed,
        "failuresRetained": failures,
        "noProgressRetained": no_progress,
        "remainingAllowance": remaining,
        "cooldownUntil": cooldown_until,
        "operatorHold": False,
        "operatorHoldReason": "",
        "approximate": False,
    }


def _retry_blocked(code: str, summary: str) -> dict[str, Any]:
    return {
        "blocked": True,
        "reasonCode": code,
        "summary": summary,
        "attemptsObserved": 0,
        "failuresRetained": 0,
        "noProgressRetained": 0,
        "remainingAllowance": None,
        "cooldownUntil": "",
        "operatorHold": False,
        "operatorHoldReason": "",
        "approximate": False,
    }


__all__ = [
    "ATTEMPT_COMMENT_FORMAT_VERSION",
    "ATTEMPT_MARKER_PREFIX",
    "derive_retry_state",
    "extract_attempt_metadata",
    "validate_attempt_handoff",
]
