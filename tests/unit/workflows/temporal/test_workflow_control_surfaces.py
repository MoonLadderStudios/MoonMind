"""Workflow control surfaces carry only messages a caller sends.

A registered signal, update or query is public API: it widens what a caller
can do to a running workflow and must keep replaying forever. Handlers that
nothing in the repository sends are removed; a handler kept only because a
retained history records it stays registered and says so next to it.
"""

from __future__ import annotations

import pytest
from temporalio import workflow

from moonmind.workflows.temporal.workflows.agent_session import (
    MoonMindAgentSessionWorkflow,
)
from moonmind.workflows.temporal.workflows.checkpoint_branch_turn import (
    MoonMindCheckpointBranchTurnWorkflow,
)
from moonmind.workflows.temporal.workflows.omnigent_session import (
    MoonMindOmnigentSessionWorkflow,
)
from moonmind.workflows.temporal.workflows.provider_profile_manager import (
    MoonMindProviderProfileManagerWorkflow,
)
from moonmind.workflows.temporal.workflows.run import MoonMindUserWorkflow


def _surface(cls: type) -> dict[str, set[str]]:
    definition = workflow._Definition.must_from_class(cls)
    return {
        "signals": {name for name in definition.signals if name is not None},
        "updates": {name for name in definition.updates if name is not None},
        "queries": {name for name in definition.queries if name is not None},
    }


@pytest.mark.parametrize(
    ("workflow_class", "kind", "name"),
    [
        (MoonMindUserWorkflow, "updates", "update_title"),
        (MoonMindUserWorkflow, "updates", "update_parameters"),
        (MoonMindUserWorkflow, "updates", "Cancel"),
        (MoonMindUserWorkflow, "signals", "ExternalEvent"),
        (MoonMindProviderProfileManagerWorkflow, "updates", "AcquireSlot"),
        (MoonMindAgentSessionWorkflow, "updates", "SteerTurn"),
        (MoonMindOmnigentSessionWorkflow, "signals", "provider_observation_available"),
        (MoonMindOmnigentSessionWorkflow, "signals", "submit_authorized_continuation"),
        (
            MoonMindOmnigentSessionWorkflow,
            "signals",
            "approval_or_intervention_changed",
        ),
        (MoonMindOmnigentSessionWorkflow, "signals", "cleanup_requested"),
        (
            MoonMindOmnigentSessionWorkflow,
            "signals",
            "provider_callback_or_host_exit_recorded",
        ),
        (MoonMindOmnigentSessionWorkflow, "queries", "omnigent_session.state"),
        (
            MoonMindCheckpointBranchTurnWorkflow,
            "queries",
            "checkpoint_branch.turn.state",
        ),
    ],
)
def test_handler_without_a_sender_is_not_registered(
    workflow_class: type, kind: str, name: str
) -> None:
    assert name not in _surface(workflow_class)[kind]


def test_user_workflow_keeps_the_controls_the_api_sends() -> None:
    surface = _surface(MoonMindUserWorkflow)

    assert {"SetTitle", "Pause", "Resume", "SkipDependencyWait"} <= surface["updates"]
    # The API refuses these; retained histories that accepted them still
    # replay, so their handlers stay registered behind rejecting validators.
    assert {"Approve", "SendMessage", "UpdateInputs"} <= surface["updates"]


def test_provider_profile_manager_keeps_lease_v2_and_recorded_shutdown() -> None:
    surface = _surface(MoonMindProviderProfileManagerWorkflow)

    assert "AcquireSlotV2" in surface["updates"]
    # No production code sends ``shutdown``; a retained manager history
    # records it, so removing the handler would break that replay.
    assert "shutdown" in surface["signals"]


def test_omnigent_session_registers_only_the_signals_callers_send() -> None:
    assert _surface(MoonMindOmnigentSessionWorkflow) == {
        "signals": {"cancel_or_interrupt_requested", "operator_reconcile_requested"},
        "updates": set(),
        "queries": set(),
    }


def test_checkpoint_branch_turn_has_no_message_handlers() -> None:
    assert _surface(MoonMindCheckpointBranchTurnWorkflow) == {
        "signals": set(),
        "updates": set(),
        "queries": set(),
    }
