"""A resolver's terminal claim cannot replace remote merge evidence."""

from asyncio import CancelledError
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from moonmind.workflows.temporal.workflows import merge_automation as module
from tests.unit.workflows.temporal.workflows.test_merge_automation_temporal import (
    _payload_with_post_merge_github,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("disposition", ["merged", "already_merged"])
@pytest.mark.parametrize(
    "remote",
    ["merged", "open", "closed_unmerged", "transient", "unavailable", "denied",
     "canceled", "malformed"],
)
async def test_resolver_merge_refreshes_remote_head_before_finalization(
    monkeypatch, disposition, remote
):
    calls = []
    reads = 0
    sleep = AsyncMock()
    monkeypatch.setattr(module.workflow, "sleep", sleep)

    async def execute(activity, payload, **kwargs):
        nonlocal reads
        calls.append(activity)
        if activity == "merge_automation.evaluate_readiness":
            reads += 1
            if reads == 1:
                return {
                    "headSha": "abc123",
                    "ready": True,
                    "pullRequestOpen": True,
                    "policyAllowed": True,
                    "checksComplete": True,
                    "checksPassing": True,
                    "automatedReviewComplete": True,
                    "jiraStatusAllowed": True,
                }
            if remote == "malformed":
                return None
            if remote in {"unavailable", "denied", "canceled"} or (
                remote == "transient" and reads == 2
            ):
                return {
                    "headSha": "abc123",
                    "pullRequestMerged": None,
                    "pullRequestOpen": None,
                    "blockers": [{
                        "kind": "external_state_unavailable",
                        "source": "github",
                        "retryable": remote != "denied",
                        "summary": "Artifact authority unavailable",
                    }],
                }
            return {
                "headSha": "def456",
                "pullRequestMerged": remote in {"merged", "transient"},
                "pullRequestOpen": remote == "open",
            }
        if activity == "merge_automation.complete_post_merge_github":
            assert payload["pullRequest"]["headSha"] == "def456"
            assert payload["pullRequest"]["number"] == 350
            assert payload["pullRequest"]["repo"] == "MoonLadderStudios/MoonMind"
            return {"status": "succeeded", "required": True, "confirmedState": "closed"}
        raise AssertionError(activity)

    async def child(*args, **kwargs):
        calls.append("resolver")
        # The escaped resolver returned no head; the parent must read GitHub.
        return {
            "status": "success",
            "mergeAutomationDisposition": disposition,
            "headSha": None,
        }

    monkeypatch.setattr(module.workflow, "execute_activity", execute)
    monkeypatch.setattr(module.workflow, "execute_child_workflow", child)
    monkeypatch.setattr(module.workflow, "patched", lambda name: True)
    monkeypatch.setattr(module.workflow, "now", lambda: datetime.now(timezone.utc))
    monkeypatch.setattr(
        module.workflow, "info", lambda: SimpleNamespace(task_queue="mm.workflow.user.v2", workflow_id="merge-test")
    )
    monkeypatch.setattr(module.workflow, "upsert_memo", lambda value: None)
    monkeypatch.setattr(module.workflow, "upsert_search_attributes", lambda value: None)
    if remote == "canceled":
        sleep.side_effect = CancelledError
        with pytest.raises(CancelledError):
            await module.MoonMindMergeAutomationWorkflow().run(
                _payload_with_post_merge_github()
            )
        assert reads == 2 and calls.count("resolver") == 1
        assert "merge_automation.complete_post_merge_github" not in calls
        return
    result = await module.MoonMindMergeAutomationWorkflow().run(
        _payload_with_post_merge_github()
    )
    assert calls.count("resolver") == 1
    assert reads == {"transient": 3, "unavailable": 4}.get(remote, 2)
    assert sleep.await_count == reads - 2
    if remote in {"merged", "transient"}:
        assert result["status"] == disposition
        assert result["latestHeadSha"] == "def456"
        assert calls.count("merge_automation.complete_post_merge_github") == 1
    elif remote in {"unavailable", "denied"}:
        assert result["status"] == "failed"
        assert result["blockers"][0]["kind"] == "external_state_unavailable"
        assert "Artifact authority unavailable" in result["summary"]
        assert "merge_automation.complete_post_merge_github" not in calls
    else:
        assert result["status"] == "failed"
        assert result["blockers"][0]["kind"] == "resolver_disposition_invalid"
        assert "merge_automation.complete_post_merge_github" not in calls
