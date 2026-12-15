"""A run routes only among its owner's profiles, though one manager holds all."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from temporalio.exceptions import ApplicationError

from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from moonmind.workflows.temporal.workflows import agent_run as agent_run_module
from moonmind.workflows.temporal.workflows.agent_run import MoonMindAgentRun

ALICE = str(uuid4())
BOB = str(uuid4())
REQUEST = AgentExecutionRequest(
    agent_kind="managed",
    agent_id="claude_code",
    execution_profile_ref="auto",
    correlation_id="corr",
    idempotency_key="idem",
)


async def _request_slot(monkeypatch, listing: dict) -> tuple[MoonMindAgentRun, dict]:
    """Sync profiles, then ask for a slot, and return the signals by name."""

    signals: dict = {}

    async def signal(name, payload):
        signals[name] = payload

    async def list_profiles(name, _payload, **_):
        assert name == "provider_profile.list"
        return listing

    handle = SimpleNamespace(signal=signal)
    for name, value in (
        ("get_external_workflow_handle", lambda _: handle),
        ("info", lambda: SimpleNamespace(workflow_id="run", run_id="1", parent=None)),
        ("patched", lambda _: False),
    ):
        monkeypatch.setattr(agent_run_module.workflow, name, value)
    run = MoonMindAgentRun()
    monkeypatch.setattr(run, "_execute_routed_activity", list_profiles)
    count = await run._sync_manager_profiles(
        manager_id="manager", manager_handle=handle, runtime_id="claude_code"
    )
    run._validate_synced_profile_selection(
        profile_count=count, runtime_id="claude_code", request=REQUEST
    )
    await run._ensure_manager_and_signal("manager", "claude_code")
    return run, signals


def _profile(profile_id: str, **values) -> dict:
    return {"profile_id": profile_id, "runtime_id": "claude_code", **values}


@pytest.mark.asyncio
async def test_a_run_asks_for_a_slot_of_its_owners(monkeypatch):
    profiles = [
        _profile("alice-claude", owner_id=ALICE),
        _profile("bob-claude", owner_id=BOB),
    ]
    run, signals = await _request_slot(
        monkeypatch, {"profiles": profiles, "requester_owner_id": BOB}
    )
    assert list(run._profile_snapshots) == ["bob-claude"]
    assert signals["request_slot"]["profile_selector"] == {"ownerId": BOB}
    # The manager keeps every owner's capacity.
    assert signals["sync_profiles"] == {"profiles": profiles}


@pytest.mark.asyncio
async def test_a_run_with_no_profile_of_its_own_fails_clearly(monkeypatch):
    with pytest.raises(ApplicationError, match="No launch-ready provider profiles"):
        await _request_slot(
            monkeypatch,
            {
                "profiles": [_profile("alice-claude", owner_id=ALICE)],
                "requester_owner_id": BOB,
            },
        )


@pytest.mark.asyncio
async def test_a_listing_recorded_before_ownership_signals_as_it_did(monkeypatch):
    run, signals = await _request_slot(
        monkeypatch, {"profiles": [_profile("claude-main")]}
    )
    assert list(run._profile_snapshots) == ["claude-main"]
    assert "profile_selector" not in signals["request_slot"]
