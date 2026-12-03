from __future__ import annotations

import hashlib
import inspect
from pathlib import Path

import pytest

from pr_resolver_core import (
    IMPLEMENTATION_CONTRACT,
    RESOLVER_CORE_DIGEST,
    CanonicalPullRequestSnapshot,
    ResolverAction,
    ResolverEvent,
    ResolverPolicy,
    ResolverState,
    classify_snapshot,
    normalize_portable_snapshot,
    normalize_temporal_snapshot,
    reduce_resolver_state,
)


@pytest.mark.parametrize("mergeable", [True, "MERGEABLE"])
def test_confirmed_mergeability_with_advisory_status_reaches_clean_gate(mergeable):
    snapshot = normalize_portable_snapshot(
        {
            "pr": {
                "state": "OPEN",
                "mergeable": mergeable,
                "mergeStateStatus": "UNSTABLE",
            },
            "ci": {"isRunning": False, "hasFailures": False, "signalQuality": "ok"},
            "commentsFetch": {"succeeded": True},
            "commentsSummary": {"includeBotReviewComments": True},
        }
    )
    decision = classify_snapshot(snapshot)
    assert decision.action == ResolverAction.ATTEMPT_MERGE


def test_unstable_state_without_confirmed_mergeability_still_waits():
    snapshot = normalize_portable_snapshot(
        {
            "pr": {"state": "OPEN", "mergeStateStatus": "UNSTABLE"},
            "ci": {"isRunning": False, "hasFailures": False, "signalQuality": "ok"},
            "commentsFetch": {"succeeded": True},
            "commentsSummary": {"includeBotReviewComments": True},
        }
    )
    assert classify_snapshot(snapshot).action == ResolverAction.WAIT


@pytest.mark.parametrize(
    ("temporal", "portable", "classification", "action"),
    [
        (
            {"pullRequestMerged": True},
            {"pr": {"state": "MERGED"}, "ci": {}, "commentsFetch": {}},
            "already_merged",
            ResolverAction.PUBLISH_TERMINAL,
        ),
        (
            {"pullRequestOpen": False},
            {"pr": {"state": "CLOSED"}, "ci": {}, "commentsFetch": {}},
            "manual_review",
            ResolverAction.STOP_MANUAL_REVIEW,
        ),
        (
            {"draft": True, "checksComplete": True, "checksPassing": True},
            {"pr": {"state": "OPEN", "isDraft": True}, "ci": {}, "commentsFetch": {}},
            "manual_review",
            ResolverAction.STOP_MANUAL_REVIEW,
        ),
        (
            {"ready": True, "blockers": []},
            {
                "pr": {"state": "OPEN", "mergeStateStatus": "CLEAN"},
                "ci": {"isRunning": False, "hasFailures": False, "signalQuality": "ok"},
                "commentsFetch": {"succeeded": True},
                "commentsSummary": {"includeBotReviewComments": True},
            },
            "ready_to_merge",
            ResolverAction.ATTEMPT_MERGE,
        ),
        (
            {"blockers": [{"kind": "merge_conflict"}]},
            {
                "pr": {"state": "OPEN", "mergeStateStatus": "DIRTY"},
                "ci": {},
                "commentsFetch": {},
            },
            "merge_conflicts",
            ResolverAction.RUN_REMEDIATION,
        ),
        (
            {"blockers": [{"kind": "merge_conflict"}]},
            {
                "pr": {
                    "state": "OPEN",
                    "mergeable": "MERGEABLE",
                    "mergeStateStatus": "BEHIND",
                },
                "ci": {"isRunning": False, "hasFailures": False},
                "commentsFetch": {"succeeded": True},
                "commentsSummary": {"includeBotReviewComments": True},
            },
            "merge_conflicts",
            ResolverAction.RUN_REMEDIATION,
        ),
        (
            {"checksComplete": False, "checksPassing": False},
            {
                "pr": {"state": "OPEN", "mergeStateStatus": "CLEAN"},
                "ci": {"isRunning": True, "hasFailures": False, "signalQuality": "ok"},
                "commentsFetch": {"succeeded": True},
                "commentsSummary": {"includeBotReviewComments": True},
            },
            "ci_running",
            ResolverAction.WAIT,
        ),
        (
            {"checksComplete": True, "checksPassing": False},
            {
                "pr": {"state": "OPEN", "mergeStateStatus": "CLEAN"},
                "ci": {"isRunning": False, "hasFailures": True, "signalQuality": "ok"},
                "commentsFetch": {"succeeded": True},
                "commentsSummary": {"includeBotReviewComments": True},
            },
            "ci_failures",
            ResolverAction.RUN_REMEDIATION,
        ),
        (
            {
                "blockers": [
                    {"kind": "checks_failed"},
                    {"kind": "checks_unavailable"},
                ],
                "checksComplete": False,
                "checksPassing": False,
            },
            {
                "pr": {"state": "OPEN", "mergeStateStatus": "UNSTABLE"},
                "ci": {
                    "isRunning": True,
                    "hasFailures": True,
                    "hasAuthoritativeFailures": True,
                    "signalQuality": "degraded",
                },
                "commentsFetch": {"succeeded": True},
                "commentsSummary": {"includeBotReviewComments": True},
            },
            "ci_failures",
            ResolverAction.RUN_REMEDIATION,
        ),
        (
            {"blockers": [{"kind": "checks_unavailable"}]},
            {
                "pr": {"state": "OPEN"},
                "ci": {"signalQuality": "degraded"},
                "commentsFetch": {"succeeded": True},
                "commentsSummary": {"includeBotReviewComments": True},
            },
            "manual_review",
            ResolverAction.STOP_MANUAL_REVIEW,
        ),
        (
            {"blockers": [{"kind": "comments_unavailable"}]},
            {
                "pr": {"state": "OPEN"},
                "ci": {"signalQuality": "ok"},
                "commentsFetch": {"succeeded": False},
            },
            "manual_review",
            ResolverAction.STOP_MANUAL_REVIEW,
        ),
        (
            {
                "blockers": [{"kind": "actionable_comments"}],
                "checksComplete": True,
                "checksPassing": True,
            },
            {
                "pr": {"state": "OPEN"},
                "ci": {"isRunning": False, "hasFailures": False, "signalQuality": "ok"},
                "commentsFetch": {"succeeded": True},
                "commentsSummary": {
                    "includeBotReviewComments": True,
                    "hasActionableComments": True,
                },
            },
            "actionable_comments",
            ResolverAction.RUN_REMEDIATION,
        ),
        (
            {
                "blockers": [{"kind": "automated_review_pending"}],
                "checksComplete": True,
                "checksPassing": True,
            },
            {
                "pr": {"state": "OPEN"},
                "ci": {"isRunning": False, "hasFailures": False, "signalQuality": "ok"},
                "commentsFetch": {"succeeded": True},
                "commentsSummary": {
                    "includeBotReviewComments": True,
                    "codexReviewGrace": {"active": True},
                },
            },
            "review_grace",
            ResolverAction.WAIT,
        ),
        (
            {"blockers": [{"kind": "external_state_unavailable"}]},
            {
                "pr": {"state": "OPEN", "mergeStateStatus": "UNKNOWN"},
                "ci": {"signalQuality": "ok"},
                "commentsFetch": {"succeeded": True},
                "commentsSummary": {"includeBotReviewComments": True},
            },
            "mergeability_transient",
            ResolverAction.WAIT,
        ),
    ],
)
def test_temporal_and_portable_hosts_share_classification(
    temporal, portable, classification, action
) -> None:
    temporal_decision = classify_snapshot(normalize_temporal_snapshot(temporal))
    portable_decision = classify_snapshot(normalize_portable_snapshot(portable))
    assert temporal_decision.classification == classification
    assert portable_decision.classification == classification
    assert temporal_decision.action is action
    assert portable_decision.action is action


def test_unknown_or_degraded_state_never_attempts_merge() -> None:
    for snapshot in (
        CanonicalPullRequestSnapshot(malformed=True),
        CanonicalPullRequestSnapshot(checks_degraded=True),
        CanonicalPullRequestSnapshot(comments_available=False),
        CanonicalPullRequestSnapshot(mergeability_unknown=True),
        CanonicalPullRequestSnapshot(publish_available=False),
    ):
        assert classify_snapshot(snapshot).action is not ResolverAction.ATTEMPT_MERGE


def test_actionable_comments_keep_priority_over_known_ci_failures() -> None:
    decision = classify_snapshot(
        CanonicalPullRequestSnapshot(
            actionable_comments=True,
            checks_failed=True,
            checks_degraded=True,
        )
    )

    assert decision.classification == "actionable_comments"
    assert decision.action is ResolverAction.RUN_REMEDIATION


def test_legacy_ci_precedence_keeps_degraded_failure_in_manual_review() -> None:
    snapshot = CanonicalPullRequestSnapshot(
        checks_failed=True,
        checks_degraded=True,
    )

    decision = classify_snapshot(
        snapshot,
        known_ci_failures_precede_degraded=False,
    )

    assert decision.reason_code == "ci_signal_degraded"
    assert decision.action is ResolverAction.STOP_MANUAL_REVIEW


def test_state_reducer_enforces_no_progress_and_finalize_budgets() -> None:
    conflict = CanonicalPullRequestSnapshot(merge_conflict=True)
    first = reduce_resolver_state(
        previous_state=ResolverState(),
        snapshot=conflict,
        policy=ResolverPolicy(max_identical_blockers_without_progress=1),
        event=ResolverEvent(kind="snapshot", progress_signature="same"),
    )
    second = reduce_resolver_state(
        previous_state=first.state,
        snapshot=conflict,
        policy=ResolverPolicy(max_identical_blockers_without_progress=1),
        event=ResolverEvent(kind="snapshot", progress_signature="same"),
    )
    assert first.action is ResolverAction.RUN_REMEDIATION
    assert second.action is ResolverAction.STOP_MANUAL_REVIEW

    ready = CanonicalPullRequestSnapshot(checks_complete=True, checks_passing=True)
    exhausted = reduce_resolver_state(
        previous_state=ResolverState(finalize_attempts=1),
        snapshot=ready,
        policy=ResolverPolicy(max_finalize_attempts=1),
        event=ResolverEvent(kind="snapshot"),
    )
    assert exhausted.decision.reason_code == "finalize_budget_exhausted"


_ISOLATED_CORE_PROBE = r"""
import sys

repo_root = sys.argv[1]
sys.path.insert(0, repo_root)
REFUSED = {"temporalio", "moonmind", "subprocess", "pathlib", "random", "requests", "httpx"}
FORBIDDEN_ORIGINS = REFUSED | {"os", "posix", "posixpath", "time"}


class RefuseHostImports:  # a duck-typed finder: importlib.abc preloads pathlib
    def find_spec(self, name, path=None, target=None):
        if name.split(".", 1)[0] in REFUSED:
            raise ImportError(f"pr_resolver_core reached {name}")
        return None


sys.meta_path.insert(0, RefuseHostImports())

from pr_resolver_core import (
    CanonicalPullRequestSnapshot,
    ResolverEvent,
    ResolverPolicy,
    ResolverState,
    classify_snapshot,
    normalize_portable_snapshot,
    reduce_resolver_state,
)
from pr_resolver_core import classify, models, normalize, review_providers, transition

classify_snapshot(
    normalize_portable_snapshot(
        {
            "pr": {"state": "OPEN", "mergeable": True, "mergeStateStatus": "CLEAN"},
            "ci": {"isRunning": False, "hasFailures": False, "signalQuality": "ok"},
            "commentsFetch": {"succeeded": True},
            "commentsSummary": {"includeBotReviewComments": True},
        }
    )
)
reduce_resolver_state(
    previous_state=ResolverState(),
    snapshot=CanonicalPullRequestSnapshot(checks_complete=True, checks_passing=True),
    policy=ResolverPolicy(),
    event=ResolverEvent(kind="snapshot"),
)

# os and time are loaded by the interpreter itself, so importing them cannot be
# refused; instead no core module may hold anything that came from them.
for module in (models, normalize, classify, transition, review_providers):
    for name, value in vars(module).items():
        origin = getattr(value, "__name__", "") if type(value) is type(sys) else (
            getattr(value, "__module__", None) or type(value).__module__
        )
        if str(origin or "").split(".", 1)[0] in FORBIDDEN_ORIGINS:
            raise SystemExit(f"{module.__name__}.{name} comes from {origin}")
"""


def test_core_runs_without_host_or_side_effect_modules(tmp_path) -> None:
    """The portable core decides from data alone, in workflows and scripts."""

    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[2]
    probe = subprocess.run(
        [sys.executable, "-I", "-c", _ISOLATED_CORE_PROBE, str(repo_root)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert probe.returncode == 0, probe.stderr or probe.stdout


def test_core_exports_immutable_identity() -> None:
    assert IMPLEMENTATION_CONTRACT == "pr-resolver-core/v1"
    core_root = Path(inspect.getfile(classify_snapshot)).parent
    semantic_bytes = b"".join(
        (core_root / name).read_bytes()
        for name in (
            "models.py",
            "normalize.py",
            "classify.py",
            "transition.py",
            "review_providers.py",
            "github_checks.py",
        )
    )
    assert RESOLVER_CORE_DIGEST == (
        "sha256:" + hashlib.sha256(semantic_bytes).hexdigest()
    )


def test_temporal_snapshot_handles_null_blockers() -> None:
    snapshot = normalize_temporal_snapshot(
        {"blockers": None, "checksComplete": False, "checksPassing": False}
    )

    assert snapshot.merge_conflict is False
    assert snapshot.actionable_comments is False


def test_temporal_completed_snapshot_normalizes_missing_passing_as_failure() -> None:
    snapshot = normalize_temporal_snapshot(
        {"checksComplete": True, "checksPassing": None}
    )

    assert snapshot.checks_failed is True


def test_malformed_snapshot_stops_instead_of_waiting_for_ci() -> None:
    decision = classify_snapshot(normalize_temporal_snapshot({}))

    assert decision.classification == "manual_review"
    assert decision.reason_code == "snapshot_malformed"
    assert decision.action is ResolverAction.STOP_MANUAL_REVIEW


@pytest.mark.parametrize("retryable", [False, None])
def test_external_state_unavailable_honors_retryability(retryable) -> None:
    blocker = {"kind": "external_state_unavailable"}
    if retryable is not None:
        blocker["retryable"] = retryable

    decision = classify_snapshot(
        normalize_temporal_snapshot({"blockers": [blocker]})
    )

    if retryable is False:
        assert decision.classification == "manual_review"
        assert decision.action is ResolverAction.STOP_MANUAL_REVIEW
    else:
        assert decision.classification == "mergeability_transient"
        assert decision.action is ResolverAction.WAIT


def test_missing_approving_review_is_durable_not_transient() -> None:
    """A gate held only by a missing approving review will never self-resolve.

    PR 831 sat in ``external_state_transient`` for 48 minutes because
    ``mergeStateStatus=BLOCKED`` was folded into ``mergeability_unknown``. No
    retry can produce a human approval, so it must classify as its own durable
    state instead of a wait.
    """

    snapshot = normalize_portable_snapshot(
        {
            "repository": "g3-qrtr/crash_server_main",
            "pr": {
                "number": 831,
                "state": "OPEN",
                "headRefOid": "b" * 40,
                "mergeStateStatus": "BLOCKED",
                "mergeable": "MERGEABLE",
                "reviewDecision": "REVIEW_REQUIRED",
            },
            "ci": {"isRunning": False, "hasFailures": False, "signalQuality": "ok"},
            "commentsFetch": {"succeeded": True},
            "commentsSummary": {
                "includeBotReviewComments": True,
                "hasActionableComments": False,
            },
            "automatedReview": {
                "enabled": True,
                "provider": "codex",
                "freshReviewForHead": True,
                "requestPending": False,
            },
        }
    )

    assert snapshot.approving_review_required is True

    decision = classify_snapshot(snapshot)

    assert decision.classification == "approving_review_required"
    assert decision.reason_code == "merge_gate_requires_human_approval"
    assert decision.action is not ResolverAction.WAIT


def test_approving_review_requirement_never_masks_resolver_owned_work() -> None:
    """Remediation still wins: the approval gate is only the last word."""

    base = {
        "repository": "g3-qrtr/crash_server_main",
        "pr": {
            "number": 831,
            "state": "OPEN",
            "headRefOid": "b" * 40,
            "mergeStateStatus": "BLOCKED",
            "mergeable": "MERGEABLE",
            "reviewDecision": "REVIEW_REQUIRED",
        },
        "ci": {"isRunning": False, "hasFailures": False, "signalQuality": "ok"},
        "commentsFetch": {"succeeded": True},
        "commentsSummary": {
            "includeBotReviewComments": True,
            "hasActionableComments": True,
        },
        "automatedReview": {
            "enabled": True,
            "provider": "codex",
            "freshReviewForHead": True,
            "requestPending": False,
        },
    }

    decision = classify_snapshot(normalize_portable_snapshot(base))

    assert decision.classification == "actionable_comments"
    assert decision.action is ResolverAction.RUN_REMEDIATION


def test_approved_pull_request_still_reaches_the_merge_gate() -> None:
    """An approved PR keeps its existing ready_to_merge path."""

    decision = classify_snapshot(
        normalize_portable_snapshot(
            {
                "repository": "g3-qrtr/crash_server_main",
                "pr": {
                    "number": 831,
                    "state": "OPEN",
                    "headRefOid": "b" * 40,
                    "mergeStateStatus": "CLEAN",
                    "mergeable": "MERGEABLE",
                    "reviewDecision": "APPROVED",
                },
                "ci": {"isRunning": False, "hasFailures": False, "signalQuality": "ok"},
                "commentsFetch": {"succeeded": True},
                "commentsSummary": {
                    "includeBotReviewComments": True,
                    "hasActionableComments": False,
                },
                "automatedReview": {
                    "enabled": True,
                    "provider": "codex",
                    "freshReviewForHead": True,
                    "requestPending": False,
                },
            }
        )
    )

    assert decision.classification == "ready_to_merge"
    assert decision.action is ResolverAction.ATTEMPT_MERGE


def test_approval_gate_waits_while_mergeability_is_still_unknown() -> None:
    """Positive mergeability evidence is required before declaring clean.

    `reviewDecision=REVIEW_REQUIRED` can be reported while GitHub is still
    computing mergeability. Declaring the head clean then would skip the
    conflict check the resolver owns.
    """

    decision = classify_snapshot(
        normalize_portable_snapshot(
            {
                "repository": "g3-qrtr/crash_server_main",
                "pr": {
                    "number": 831,
                    "state": "OPEN",
                    "headRefOid": "b" * 40,
                    "mergeStateStatus": "UNKNOWN",
                    "mergeable": "UNKNOWN",
                    "reviewDecision": "REVIEW_REQUIRED",
                },
                "ci": {"isRunning": False, "hasFailures": False, "signalQuality": "ok"},
                "commentsFetch": {"succeeded": True},
                "commentsSummary": {
                    "includeBotReviewComments": True,
                    "hasActionableComments": False,
                },
                "automatedReview": {
                    "enabled": True,
                    "provider": "codex",
                    "freshReviewForHead": True,
                    "requestPending": False,
                },
            }
        )
    )

    assert decision.classification == "mergeability_transient"
    assert decision.action is ResolverAction.WAIT
