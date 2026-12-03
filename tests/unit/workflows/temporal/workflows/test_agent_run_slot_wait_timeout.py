"""Tests for provider-profile slot waiting behavior in MoonMind.AgentRun.

The awaiting state (waiting for a provider-profile slot) must not consume the
execution timeout budget, and the slot wait recovers without terminating the
singleton manager. Those behaviours run in the time-skipping environment in
``tests/integration/services/temporal/workflows/test_agent_run.py``: the pause
gates, slot-wait timeout recovery per manager inspection, and edits racing a
slot grant.
"""

from moonmind.workflows.temporal.workflows.agent_run import (
    NON_DESTRUCTIVE_SLOT_WAIT_RECOVERY_PATCH_ID,
    MoonMindAgentRun,
    RunStatus,
    _SLOT_WAIT_TIMEOUT_SECONDS,
    _SLOT_WAIT_MAX_RECOVERY_ATTEMPTS,
)


class TestSlotWaitRetryBehavior:
    def test_pause_resume_update_toggles_agent_run_overlay(self):
        run = MoonMindAgentRun()
        run.run_status = RunStatus.awaiting_slot

        run.pause()
        assert run._paused is True

        run.resume()
        assert run._paused is False

    def test_slot_wait_constants_are_sane(self):
        """Verify the slot wait constants have reasonable values."""
        assert NON_DESTRUCTIVE_SLOT_WAIT_RECOVERY_PATCH_ID.endswith(
            "non-destructive-slot-wait-recovery-v1"
        )
        assert _SLOT_WAIT_TIMEOUT_SECONDS >= 60, (
            "Slot wait timeout should be at least 60 seconds to allow for "
            "normal manager processing delays"
        )
        assert _SLOT_WAIT_MAX_RECOVERY_ATTEMPTS >= 1, (
            "Must allow at least one manager recovery attempt"
        )
        assert _SLOT_WAIT_MAX_RECOVERY_ATTEMPTS <= 10, (
            "Too many recovery attempts would delay failure detection"
        )
