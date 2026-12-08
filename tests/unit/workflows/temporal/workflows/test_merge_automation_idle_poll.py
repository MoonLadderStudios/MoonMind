"""A merge gate waiting on unchanged GitHub state backs its poll off (MoonLadderStudios/MoonMind#5487).

No sender exists for a wake-up signal, so the bounded poll is the gate's only
wake-up. While the head and blockers stay the same the interval doubles from
``fallbackPollSeconds`` up to a cap; any change resets it.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from moonmind.workflows.temporal import activity_runtime
from moonmind.workflows.temporal.activity_runtime import TemporalIntegrationActivities
from moonmind.workflows.temporal.workflows import merge_automation as module
from moonmind.workflows.temporal.workflows.merge_automation import (
    MERGE_AUTOMATION_IDLE_POLL_BACKOFF_PATCH,
    MoonMindMergeAutomationWorkflow,
)
from tests.unit.workflows.adapters.test_github_readiness_request_budget import (
    HEAD,
    PR,
    REPO,
    CountingGitHub,
)

START = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)
RUNNING = {
    "kind": "checks_running",
    "summary": "Required checks are still running.",
    "retryable": True,
    "source": "github",
}


def _payload(*, fallback: int = 120, expire_after: int | None = None) -> dict[str, Any]:
    timeouts: dict[str, Any] = {"fallbackPollSeconds": fallback}
    if expire_after is not None:
        timeouts["expireAfterSeconds"] = expire_after
    return {
        "workflowType": "MoonMind.MergeAutomation",
        "parentWorkflowId": "wf-parent",
        "parentRunId": "run-parent",
        "publishContextRef": "artifact://publish-context",
        "pullRequest": {
            "repo": REPO,
            "number": PR,
            "url": f"https://github.com/{REPO}/pull/{PR}",
            "headSha": HEAD,
            "headBranch": "feature",
            "baseBranch": "main",
        },
        "mergeAutomationConfig": {
            "gate": {
                "github": {"checks": "required", "automatedReview": "disabled"},
                "jira": {"status": "optional"},
            },
            "resolver": {"mergeMethod": "squash"},
            "timeouts": timeouts,
        },
        "idempotencyKey": f"merge-automation:wf-parent:{REPO}:{PR}:{HEAD}",
    }


def _waiting(blocker: dict[str, Any] = RUNNING, *, head: str = HEAD) -> dict[str, Any]:
    return {
        "headSha": head,
        "ready": False,
        "pullRequestOpen": True,
        "policyAllowed": True,
        "checksReported": True,
        "checksComplete": False,
        "checksPassing": False,
        "automatedReviewComplete": True,
        "jiraStatusAllowed": True,
        "blockers": [blocker],
    }


CLOSED = {
    "headSha": HEAD,
    "ready": False,
    "pullRequestOpen": False,
    "pullRequestMerged": False,
    "policyAllowed": True,
    "blockers": [
        {
            "kind": "pull_request_closed",
            "summary": "Pull request is closed.",
            "retryable": False,
            "source": "github",
        }
    ],
}


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch):
    """Run the gate on a simulated clock; each wait advances it by its timeout."""

    state: dict[str, Any] = {
        "now": START,
        "waits": [],
        "backoff": True,
        "readiness": None,
    }

    def patched(patch_id: str) -> bool:
        if patch_id == MERGE_AUTOMATION_IDLE_POLL_BACKOFF_PATCH:
            return state["backoff"]
        return patch_id != module.MERGE_AUTOMATION_RESOLVER_MERGE_CONFIRMATION_PATCH

    async def wait_condition(condition, *, timeout):
        assert condition() is False
        state["waits"].append(int(timeout.total_seconds()))
        state["now"] += timeout
        raise TimeoutError

    async def execute_activity(activity_type: str, payload: dict[str, Any], **_kwargs):
        if activity_type == "merge_automation.evaluate_readiness":
            return await state["readiness"](payload)
        raise RuntimeError(f"{activity_type} is not part of this journey")

    monkeypatch.setattr(module.workflow, "patched", patched)
    monkeypatch.setattr(
        module.workflow,
        "info",
        lambda: SimpleNamespace(
            workflow_id="merge-automation:wf-parent", task_queue="mm.workflow.user.v2"
        ),
    )
    monkeypatch.setattr(module.workflow, "now", lambda: state["now"])
    monkeypatch.setattr(module.workflow, "wait_condition", wait_condition)
    monkeypatch.setattr(module.workflow, "execute_activity", execute_activity)
    monkeypatch.setattr(module.workflow, "upsert_memo", lambda _memo: None)
    monkeypatch.setattr(
        module.workflow, "upsert_search_attributes", lambda _attrs: None
    )
    return state


def _sequence(*observations: dict[str, Any]):
    remaining = list(observations)

    async def readiness(_payload: dict[str, Any]) -> dict[str, Any]:
        return remaining.pop(0)

    return readiness


def test_the_gate_has_no_unsent_wake_up_signal() -> None:
    definition = getattr(
        MoonMindMergeAutomationWorkflow, "__temporal_workflow_definition"
    )

    assert "merge_automation.external_event" not in definition.signals
    assert not hasattr(MoonMindMergeAutomationWorkflow, "external_event")


@pytest.mark.asyncio
async def test_unchanged_gate_backs_off_and_any_change_resets(gate) -> None:
    changed = {**RUNNING, "summary": "No checks have reported for this head yet."}
    gate["readiness"] = _sequence(
        *[_waiting()] * 5,
        _waiting(changed),
        _waiting(changed),
        _waiting(changed, head="b" * 40),
        CLOSED,
    )

    result = await MoonMindMergeAutomationWorkflow().run(_payload())

    assert result["status"] == "blocked"
    # Doubling stops at 8 x fallbackPollSeconds; a new blocker or head resets it.
    assert gate["waits"] == [120, 240, 480, 960, 960, 120, 240, 120]


@pytest.mark.asyncio
async def test_preset_interval_scales_the_cap(gate) -> None:
    gate["readiness"] = _sequence(*[_waiting()] * 6, CLOSED)

    await MoonMindMergeAutomationWorkflow().run(_payload(fallback=60))

    assert gate["waits"] == [60, 120, 240, 480, 480, 480]


@pytest.mark.asyncio
async def test_unpatched_history_keeps_the_fixed_poll(gate) -> None:
    gate["backoff"] = False
    gate["readiness"] = _sequence(*[_waiting()] * 4, CLOSED)

    await MoonMindMergeAutomationWorkflow().run(_payload())

    assert gate["waits"] == [120, 120, 120, 120]


@pytest.mark.asyncio
async def test_a_backed_off_wait_never_passes_the_expiry(gate) -> None:
    gate["readiness"] = _sequence(*[_waiting()] * 10)

    result = await MoonMindMergeAutomationWorkflow().run(_payload(expire_after=1000))

    assert result["status"] == "expired"
    assert gate["waits"] == [120, 240, 480, 160]
    assert gate["now"] == START + timedelta(seconds=1000)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fallback,budget",
    [
        # Six polls in the first hour: one protection read, then PR, status
        # and check runs per poll. The fixed 120 s poll cost 30 x 6 = 180.
        (120, 21),
        # The pr-review-resolve preset: ten polls. The fixed 60 s poll cost 360.
        (60, 33),
    ],
)
async def test_one_unchanged_waiting_pr_costs_a_stated_hourly_budget(
    gate, monkeypatch, fallback, budget
) -> None:
    github = CountingGitHub()
    hour_end = START + timedelta(hours=1)
    requests_in_hour: list[str] = []
    respond = github.respond

    def counting(request: httpx.Request) -> httpx.Response:
        if gate["now"] < hour_end:
            requests_in_hour.append(request.url.path)
        return respond(request)

    github.respond = counting
    github.routes[f"pulls/{PR}"] = lambda _request: (
        {
            "state": "open",
            "merged": False,
            "mergeable_state": "blocked",
            "head": {"sha": HEAD},
            "base": {"ref": "main", "sha": "c" * 40},
        }
        if gate["now"] < hour_end
        else {"state": "closed", "merged": False, "head": {"sha": HEAD}}
    )

    @contextlib.asynccontextmanager
    async def access(_payload, *, repository, operation):
        assert (repository, operation) == (REPO, "read")
        yield {"github_token": "synthetic-token"}

    monkeypatch.setattr(activity_runtime, "_merge_automation_github_access", access)
    monkeypatch.setattr(
        activity_runtime.temporal_activity,
        "info",
        lambda: SimpleNamespace(activity_id="readiness"),
    )

    async def readiness(payload: dict[str, Any]) -> dict[str, Any]:
        with github.client():
            return (
                await TemporalIntegrationActivities.merge_automation_evaluate_readiness(
                    SimpleNamespace(), payload
                )
            )

    gate["readiness"] = readiness

    result = await MoonMindMergeAutomationWorkflow().run(_payload(fallback=fallback))

    assert result["status"] == "blocked"
    assert len(requests_in_hour) == budget
    protection_reads = [path for path in requests_in_hour if "protection" in path]
    assert len(protection_reads) == 1
