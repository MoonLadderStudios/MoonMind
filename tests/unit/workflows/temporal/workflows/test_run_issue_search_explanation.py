"""A search that selects nothing saves which issues it skipped and why (#5725).

The production search tool, plan loop and run-summary writer run together; only
GitHub's HTTP boundary and Temporal's activity dispatch are replaced.
"""

import json
from datetime import UTC, datetime

import pytest

from moonmind.workflows.temporal.workflows import run as run_module
from tests.unit.workflows.temporal import test_github_issue_search_capacity_gate as gate
from tests.unit.workflows.temporal.workflows import (
    test_run_issue_search_capacity_retry as search_stage,
)

journey = gate.journey
manager = gate.manager
mock_run_workflow = search_stage.mock_run_workflow

REPOSITORY = "example/repo"
PRIVATE_TEXT = "private-customer-detail"


def _issue(number, *, body="Acceptance: fixture passes.", labels=()):
    return {
        "number": number,
        "title": f"Title {PRIVATE_TEXT}",
        "user": {"id": 123, "login": "fixture-owner"},
        "body": f"{PRIVATE_TEXT}\n\n{body}",
        "html_url": f"https://github.com/{REPOSITORY}/issues/{number}",
        "state": "open",
        "labels": [{"name": label} for label in labels],
    }


def _held_queue():
    """One held issue, two downstream dependents, and a done-labeled tracker."""
    return [
        _issue(9, labels=["status: done", "epic"]),
        _issue(10, labels=["manual-only"]),
        _issue(11, body="Depends on #10."),
        _issue(12, body="Depends on #11."),
    ]


@pytest.fixture
def search(journey, manager, mock_run_workflow, monkeypatch):
    github, service, _sessions = journey
    manager["state"] = gate._manager_state(gate._profile())
    workflow = mock_run_workflow

    async def unexpected_wait(*_args, **_kwargs):
        pytest.fail("A finished lookup must not wait for capacity")

    async def run():
        """Return the tool calls, any step failure, and the saved run summary."""
        failure = None
        calls = []
        try:
            calls = await search_stage._run_native_search_stage(
                monkeypatch, workflow, service, wait=unexpected_wait
            )
        except ValueError as exc:
            failure = exc
        saved = {}

        async def write(activity_type, payload, **_kwargs):
            if activity_type == "artifact.write_complete":
                saved.update(json.loads(payload.payload))

        async def create(*_args, **_kwargs):
            return {"artifact_id": "art-run-summary"}, None

        monkeypatch.setattr(
            run_module.workflow.info,
            "start_time",
            datetime(2026, 12, 16, tzinfo=UTC),
            raising=False,
        )
        monkeypatch.setattr(run_module, "execute_typed_activity", write)
        monkeypatch.setattr(run_module.workflow, "execute_activity", create)
        await workflow._run_finalizing_stage(
            parameters={"publishMode": "none"},
            status="failed" if failure else "success",
            error=str(failure) if failure else None,
        )
        return calls, failure, saved

    return github, workflow, run


def _unchanged(github):
    return (
        not github["posts"]
        and not github.get("patches")
        and not github["comments"]
        and not github["labels"]
    )


@pytest.mark.asyncio
async def test_held_queue_is_saved_with_every_exclusion_and_no_side_effects(search):
    github, workflow, run = search
    github["scan_entries"] = _held_queue()

    calls, failure, saved = await run()

    assert failure is None
    assert len(calls) == 1, "Nothing after the search may start"
    assert [row["status"] for row in workflow._step_ledger_rows] == [
        "completed",
        "skipped",
    ]
    assert _unchanged(github)
    assert saved["publishContext"]["objectiveOutcome"] == "idle"
    explanation = saved["publishContext"]["issueSearch"]
    # The dependents wait on a held issue, so another run alone changes nothing.
    assert explanation["outcome"] == "excluded"
    assert explanation["skippedCount"] == 4
    assert explanation["truncated"] is False
    assert [
        (item["issue"], item["category"], item.get("prerequisite"))
        for item in explanation["issues"]
    ] == [
        (f"{REPOSITORY}#9", "labeled_done", None),
        (f"{REPOSITORY}#10", "manual_hold", None),
        (f"{REPOSITORY}#11", "incomplete_prerequisite", f"{REPOSITORY}#10"),
        (f"{REPOSITORY}#12", "incomplete_prerequisite", f"{REPOSITORY}#11"),
    ]
    assert f"{REPOSITORY}#10" in explanation["issues"][2]["detail"]
    text = json.dumps(explanation)
    assert PRIVATE_TEXT not in text
    assert "fixture-only" not in text
    # The plain-language summary names the hold too, not a fifth prerequisite.
    assert "2 matching issues were blocked by prerequisites" in workflow._summary
    assert "1 by a manual hold" in workflow._summary


@pytest.mark.asyncio
async def test_first_ready_issue_behind_blocked_entries_is_still_selected(search):
    github, workflow, run = search
    github["scan_entries"] = [*_held_queue(), _issue(3970), _issue(4000)]

    calls, failure, saved = await run()

    assert failure is None
    assert len(calls) == 2
    assert calls[1]["invocation_payload"]["tool"]["name"] == "repo.noop"
    assert github["posts"] == 1
    receipt = await search_stage.tools.IssueClaimStore().get(search_stage.OWNER)
    assert receipt.issue_number == 3970
    # A run that found work is explained by that work, not by its skipped queue.
    assert "issueSearch" not in (saved.get("publishContext") or {})


@pytest.mark.asyncio
async def test_empty_queue_is_not_reported_as_blocked(search):
    github, _workflow, run = search
    github["state"] = "closed"

    _calls, failure, saved = await run()

    assert failure is None
    assert saved["publishContext"]["objectiveOutcome"] == "idle"
    explanation = saved["publishContext"]["issueSearch"]
    assert explanation["outcome"] == "no_matches"
    assert explanation["skippedCount"] == 0
    assert explanation["issues"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failed_path, reason, explained",
    [
        pytest.param("/issues", "provider_unavailable", [], id="issue-list"),
        pytest.param(
            "/issues/99",
            "prerequisite_unavailable",
            ["labeled_done", "manual_hold"],
            id="prerequisite",
        ),
        pytest.param(
            "/issues/3970/comments",
            "github_evidence_unavailable",
            ["labeled_done", "manual_hold", "evidence_unavailable"],
            id="claim-comments",
        ),
    ],
)
async def test_unavailable_lookup_is_never_an_idle_or_blocked_queue(
    search, failed_path, reason, explained
):
    github, workflow, run = search
    queue = _held_queue()[:2]
    if reason == "prerequisite_unavailable":
        queue.append(_issue(11, body="Depends on #99."))
    if reason == "github_evidence_unavailable":
        github["labels"] = ["status: in-progress"]
        queue.append(_issue(3970))
    github["scan_entries"] = queue
    github["failed_read_path"] = f"/repos/{REPOSITORY}{failed_path}"

    _calls, failure, saved = await run()

    assert failure is not None, "An unreadable queue is not a completed search"
    assert workflow._publish_context.get("objectiveOutcome") != "idle"
    assert not github["posts"]
    explanation = saved["publishContext"]["issueSearch"]
    assert explanation["outcome"] == "lookup_unavailable"
    assert explanation["reasonCode"] == reason
    assert [item["category"] for item in explanation["issues"]] == explained
    assert PRIVATE_TEXT not in json.dumps(explanation)


@pytest.mark.asyncio
async def test_unreadable_issue_does_not_stop_a_later_ready_issue(search):
    github, workflow, run = search
    github["extra_state"] = {"labels": ["status: in-progress"], "comments": []}
    github["scan_entries"] = [
        _issue(3971, labels=["status: in-progress"]),
        _issue(3970),
    ]
    github["failed_read_path"] = f"/repos/{REPOSITORY}/issues/3971/comments"

    _calls, failure, saved = await run()

    assert failure is None
    receipt = await search_stage.tools.IssueClaimStore().get(search_stage.OWNER)
    assert receipt.issue_number == 3970
    assert "issueSearch" not in (saved.get("publishContext") or {})


@pytest.mark.parametrize(
    "tool_name, outputs",
    [
        # Results recorded before this change carry no explanation, so replaying
        # their histories saves exactly what it saved before.
        ("github.load_issue_preset_brief", {"summary": "No eligible work"}),
        ("repo.noop", {"issueSearchExplanation": {"outcome": "no_matches"}}),
    ],
)
def test_only_a_search_result_with_an_explanation_is_recorded(
    mock_run_workflow, tool_name, outputs
):
    mock_run_workflow._publish_context.clear()
    mock_run_workflow._record_issue_search_explanation(
        tool_name=tool_name,
        execution_result={"status": "COMPLETED", "outputs": outputs},
    )
    assert mock_run_workflow._publish_context == {}


def test_a_later_selection_replaces_an_earlier_failed_lookup(mock_run_workflow):
    for outputs in (
        {"issueSearchExplanation": {"outcome": "lookup_unavailable"}},
        {"issue": {"number": 3970}},
    ):
        mock_run_workflow._record_issue_search_explanation(
            tool_name="github.load_issue_preset_brief",
            execution_result={"status": "COMPLETED", "outputs": outputs},
        )
    assert "issueSearch" not in mock_run_workflow._publish_context
