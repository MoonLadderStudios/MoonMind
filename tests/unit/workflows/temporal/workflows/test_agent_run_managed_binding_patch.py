"""Replay-safety checks for MoonMind.AgentRun's child workflow task queue.

The managed launch binding, the launch's profile-tier policy version and the
``auto`` sentinel refusal run against a real workflow in
``tests/integration/services/temporal/workflows/test_agent_run.py``.
"""

from types import SimpleNamespace

import pytest

from moonmind.workflows.temporal.workflows import agent_run as agent_run_module
from moonmind.workflows.temporal.workflows.agent_run import (
    AGENT_RUN_WORKFLOW_CHILD_TASK_QUEUE_V2_PATCH,
    MoonMindAgentRun,
)


def test_agent_run_workflow_child_task_queue_is_replay_patched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    temporal_settings = agent_run_module.settings.temporal.model_copy(
        update={"user_workflow_v2_task_queue": "mm.workflow.custom.v2"}
    )
    monkeypatch.setattr(agent_run_module.settings, "temporal", temporal_settings)

    monkeypatch.setattr(
        agent_run_module.workflow,
        "patched",
        lambda patch_id: patch_id == AGENT_RUN_WORKFLOW_CHILD_TASK_QUEUE_V2_PATCH,
    )
    monkeypatch.setattr(
        agent_run_module.workflow,
        "info",
        lambda: SimpleNamespace(task_queue="mm.workflow.user.v2"),
    )
    assert MoonMindAgentRun._workflow_child_task_queue() == "mm.workflow.custom.v2"
    # MoonMind#3937: merge-lane descendants stay on the merge lane now that
    # the lane shares the workflow process instead of overriding settings.
    monkeypatch.setattr(
        agent_run_module.workflow,
        "info",
        lambda: SimpleNamespace(task_queue="mm.workflow.merge_automation"),
    )
    assert (
        MoonMindAgentRun._workflow_child_task_queue()
        == "mm.workflow.merge_automation"
    )

    monkeypatch.setattr(agent_run_module.workflow, "patched", lambda _patch_id: False)
    assert MoonMindAgentRun._workflow_child_task_queue() == "mm.workflow"
