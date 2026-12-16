"""Explain bounded candidate exhaustion without weakening admission rules."""

# ruff: noqa: F811 -- imported pytest fixture

import json

import pytest

from moonmind.workflows.temporal.github_issue_search import (
    _record_rejection,
    resolve_issue,
)
from moonmind.workflows.temporal.github_issue_search_explanation import explain_search
from moonmind.workflows.temporal.issue_claim_store import ActiveIssueClaimConflict
from tests.unit.workflows.temporal.test_github_issue_search_author_scope_4257 import (  # noqa: F401
    http_plan,
)
from tests.unit.workflows.temporal.test_github_issue_search_author_scope_4257 import (
    REPOSITORY,
    SELF,
    _candidate,
    _Service,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "work"])
async def test_late_owner_conflicts_remain_visible_after_many_exclusions(
    http_plan, query
):
    candidates = [
        _candidate(n, SELF, labels=[{"name": "status: in-progress"}])
        for n in range(1, 41)
    ] + [_candidate(41, SELF), _candidate(42, SELF)]
    http_plan.plan = {
        "authenticated_user": {**SELF, "type": "User"},
        "list_payload": candidates,
        "search_payload": {"incomplete_results": False, "items": candidates},
    }

    async def blockers(issue):
        return (
            [
                {
                    "source": "prerequisite",
                    "repository": REPOSITORY,
                    "number": 99,
                    "statusKnown": True,
                    "done": False,
                }
            ]
            if issue["number"] == 41
            else []
        )

    async def reserve(number):
        assert number == 42
        raise ActiveIssueClaimConflict(
            "active_attempt_conflict: reserved",
            evidence={
                "source": "local_claim",
                "owner": "default/" + "owner" * 100,
            },
        )

    selected, result = await resolve_issue(
        repository=REPOSITORY,
        query=query,
        github_service=_Service(),
        blockers_from_issue=blockers,
        reserve_candidate=reserve,
    )
    assert selected is None
    assert result["reasonCode"] == "unresolved_issue_attempts"
    assert "#42" in result["summary"]
    evidence = result["searchEvidence"]
    # No reconciliation hook is supplied here, so the advisory labels report
    # exactly that rather than an ownership verdict they cannot support.
    assert evidence["rejectionCounts"] == {
        "stale_status_label_unreconciled": 40,
        "blocked_prerequisite": 1,
        "active_attempt_conflict": 1,
    }
    assert len(evidence["rejectedCandidates"]) == 20
    assert evidence["rejectedCandidatesTruncated"]
    assert (
        evidence["rejectedCandidates"][-1]["claimEvidence"]["owner"]
        == "default/" + "owner" * 100
    )
    assert "selectedIssueAuthor" not in evidence


@pytest.mark.asyncio
async def test_claim_read_failure_is_not_downgraded_to_idle(http_plan):
    http_plan.plan = {
        "authenticated_user": {**SELF, "type": "User"},
        "list_payload": [_candidate(1, SELF)],
    }

    async def blockers(issue):
        return []

    async def reserve(number):
        raise ValueError("read_failure: comments could not be read")

    with pytest.raises(ValueError, match="read_failure"):
        await resolve_issue(
            repository=REPOSITORY,
            query="",
            github_service=_Service(),
            blockers_from_issue=blockers,
            reserve_candidate=reserve,
        )


@pytest.mark.asyncio
async def test_idle_summary_names_the_operational_causes(http_plan):
    """The reported run: 65 budget, 7 lifecycle, 1 prerequisite, 1 cooldown.

    The summary leads with what happened and why, in plain words, instead of
    an undifferentiated reason-code list behind author-scope wording.
    """
    candidates = (
        [_candidate(n, SELF) for n in range(1, 66)]
        + [
            _candidate(n, SELF, labels=[{"name": "status: code-review"}])
            for n in range(66, 73)
        ]
        + [_candidate(73, SELF), _candidate(74, SELF)]
    )
    http_plan.plan = {
        "authenticated_user": {**SELF, "type": "User"},
        "list_payload": candidates,
    }

    async def blockers(issue):
        if issue["number"] != 73:
            return []
        return [
            {
                "source": "prerequisite",
                "repository": REPOSITORY,
                "number": 99,
                "statusKnown": True,
                "done": False,
            }
        ]

    async def reserve(number):
        if number == 74:
            raise ActiveIssueClaimConflict(
                "retry_lineage_blocks_admission",
                evidence={
                    "source": "github_comments",
                    "reasonCode": "cooling_down",
                    "retry": {"cooldownUntil": "2026-12-14T17:55:44+00:00"},
                },
            )
        raise ActiveIssueClaimConflict(
            "retry_lineage_blocks_admission",
            evidence={
                "source": "github_comments",
                "reasonCode": "budget_exhausted",
                "retry": {
                    "allowance": 3,
                    "unresolvedAttempts": 3,
                    "chargedAttempts": [
                        {
                            "attemptId": f"att-{number}-{index}",
                            "outcome": "in_progress",
                            "activity": "active",
                            "unresolved": True,
                        }
                        for index in range(3)
                    ],
                },
            },
        )

    selected, result = await resolve_issue(
        repository=REPOSITORY,
        query="",
        github_service=_Service(),
        blockers_from_issue=blockers,
        reserve_candidate=reserve,
    )

    assert selected is None
    assert result["disposition"] == "idle"
    # Every candidate passed author scope; retry history is the blocker.
    assert result["reasonCode"] == "retry_history_exclusions"
    evidence = result["searchEvidence"]
    assert evidence["rejectionCounts"] == {
        "budget_exhausted": 65,
        "lifecycle_ineligible": 7,
        "blocked_prerequisite": 1,
        "cooling_down": 1,
    }
    assert evidence["unfinishedAttemptAccounting"] == 65
    assert result["summary"].startswith(
        "Search completed without selecting an issue. 65 matching issues were "
        "blocked by historical attempt limits (65 with attempts that never "
        "recorded an outcome), 7 by lifecycle status, 1 by a prerequisite, and "
        "1 by cooldown."
    )
    assert "Next retry window: #74 at 2026-12-14 17:55:44 UTC." in result["summary"]
    # Budget samples carry the charged attempts, even behind label rejections.
    budget = [
        item
        for item in evidence["rejectedCandidates"]
        if item["reasonCode"] == "budget_exhausted"
    ]
    assert budget and budget[0]["claimEvidence"]["retry"]["allowance"] == 3


def _blocked_by(**blocker):
    return [{"statusKnown": True, "done": False, **blocker}]


def _open_prerequisite(number, repository=REPOSITORY):
    return _blocked_by(source="prerequisite", repository=repository, number=number)


async def _explained(http_plan, candidates, *, blockers=None, conflicts=None):
    """Search ``candidates`` and explain the result exactly as the tool does."""
    http_plan.plan = {
        "authenticated_user": {**SELF, "type": "User"},
        "list_payload": candidates,
    }

    async def blockers_from_issue(issue):
        return (blockers or {}).get(issue["number"], [])

    async def reserve(number):
        raise ActiveIssueClaimConflict(
            "retry_lineage_blocks_admission", evidence=conflicts[number]
        )

    selected, result = await resolve_issue(
        repository=REPOSITORY,
        query="",
        github_service=_Service(),
        blockers_from_issue=blockers_from_issue,
        reserve_candidate=reserve if conflicts else None,
    )
    assert selected is None
    return explain_search(result, REPOSITORY)


@pytest.mark.asyncio
async def test_explanation_tells_the_four_operator_categories_apart(http_plan):
    explanation = await _explained(
        http_plan,
        [
            _candidate(1, SELF, labels=[{"name": "status: done"}]),
            _candidate(2, SELF),
            _candidate(3, SELF),
            _candidate(4, SELF),
        ],
        blockers={
            2: _blocked_by(source="label", label="manual-only"),
            3: _open_prerequisite(99, "other/project"),
        },
        conflicts={
            4: {
                "reasonCode": "cooling_down",
                "retry": {"cooldownUntil": "2026-12-16T17:55:44+00:00"},
            }
        },
    )

    assert explanation["outcome"] == "waiting"
    tracker, hold, dependent, cooling = explanation["issues"]
    assert tracker["category"] == "labeled_done"
    assert "tracker" in tracker["detail"]
    assert hold["category"] == "manual_hold"
    assert dependent["category"] == "incomplete_prerequisite"
    assert dependent["prerequisite"] == "other/project#99"
    assert cooling["category"] == "retry_cooldown"
    assert cooling["retryAt"] == "2026-12-16T17:55:44+00:00"
    assert "2026-12-16 17:55:44 UTC" in cooling["detail"]
    assert len({item["detail"] for item in explanation["issues"]}) == 4


@pytest.mark.asyncio
async def test_explanation_is_bounded_and_copies_no_issue_or_owner_text(http_plan):
    """Samples stop at 20, yet one waiting issue past them still counts."""
    private = "private-customer-detail " * 40
    candidates = [_candidate(n, SELF, body=private) for n in range(1, 61)]
    explanation = await _explained(
        http_plan,
        candidates,
        blockers={
            **{n: _blocked_by(source="body", section=private) for n in range(1, 59)},
            59: _open_prerequisite(500),
        },
        conflicts={
            60: {
                "reasonCode": "budget_exhausted",
                "owner": "default/private-owner",
                "retry": {"chargedAttempts": [{"attemptId": "att-private"}]},
            }
        },
    )

    assert len(explanation["issues"]) == 20
    assert explanation["skippedCount"] == 60
    assert explanation["truncated"] is True
    # #59 is past the sample, but the queue is still waiting, not just excluded.
    assert explanation["outcome"] == "waiting"
    text = json.dumps(explanation)
    assert "private" not in text
    assert len(text) < 8000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prerequisites, outcome",
    [
        pytest.param({2: 1, 3: 2}, "excluded", id="ends-at-a-held-issue"),
        pytest.param({2: 1, 3: 99}, "waiting", id="one-waits-on-other-work"),
        pytest.param({2: 3, 3: 2}, "waiting", id="cycle-terminates"),
    ],
)
async def test_queue_waits_only_if_something_can_clear_without_a_person(
    http_plan, prerequisites, outcome
):
    explanation = await _explained(
        http_plan,
        [_candidate(n, SELF) for n in (1, 2, 3)],
        blockers={
            1: _blocked_by(source="label", label="manual-only"),
            **{n: _open_prerequisite(ref) for n, ref in prerequisites.items()},
        },
    )
    assert explanation["outcome"] == outcome


@pytest.mark.asyncio
@pytest.mark.parametrize("hold", [1, 60], ids=["hold-first", "hold-past-the-sample"])
@pytest.mark.parametrize("other_work, outcome", [(1, "excluded"), (99, "waiting")])
async def test_verdict_covers_prerequisites_past_the_listed_issues(
    http_plan, hold, other_work, outcome
):
    """Sixty issues behind one hold are stuck even though only 20 are listed."""
    dependents = [n for n in range(1, 61) if n != hold]
    blockers = {n: _open_prerequisite(hold) for n in dependents}
    blockers[hold] = _blocked_by(source="label", label="manual-only")
    if outcome == "waiting":
        blockers[dependents[-1]] = _open_prerequisite(other_work)
    explanation = await _explained(
        http_plan, [_candidate(n, SELF) for n in range(1, 61)], blockers=blockers
    )
    assert len(explanation["issues"]) == 20
    assert explanation["skippedCount"] == 60
    assert explanation["outcome"] == outcome


@pytest.mark.parametrize(
    "result, outcome",
    [
        ({"reasonCode": "provider_rate_limited", "error": "x"}, "lookup_unavailable"),
        ({"reasonCode": "conflicting_author_filter", "error": "x"}, "incomplete"),
        ({"error": "Repository scope is invalid."}, "incomplete"),
        ({"disposition": "idle"}, "no_matches"),
    ],
)
def test_outcome_without_any_recorded_skip(result, outcome):
    explanation = explain_search(result, REPOSITORY)
    assert explanation["outcome"] == outcome
    assert explanation["issues"] == []
    assert explanation["headline"]


def test_unrecognized_status_stays_visible_by_its_recorded_state():
    counts = {}
    _record_rejection(
        counts, 7, "lifecycle_ineligible", lifecycleState="blocked_unknown"
    )
    _record_rejection(counts, 8, "lineage_gap")
    explanation = explain_search(
        {"disposition": "idle", "searchEvidence": counts}, REPOSITORY
    )
    assert [item["category"] for item in explanation["issues"]] == [
        "needs_attention",
        "needs_attention",
    ]
    assert "blocked unknown" in explanation["issues"][0]["detail"]
    assert "lineage gap" in explanation["issues"][1]["detail"]
    assert explanation["outcome"] == "excluded"
