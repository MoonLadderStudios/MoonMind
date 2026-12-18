"""OpenCode workflow steps follow Omnigent policy and never wait for a person.

OpenCode has no launch permission mode to pin. The pinned Omnigent harness asks
OpenCode to raise ``permission.asked`` for every tool call and answers it from
the session's Omnigent policy verdict: allow runs the call, deny rejects it,
and ask parks a card that only a person can answer
(MoonLadderStudios/MoonMind#5750). MoonMind ships no OpenCode policy, so tools
run. A step never answers a card itself: an ask still waiting at the end of the
stall window fails the step and names the policy to change.
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from moonmind.omnigent import execute
from tests.unit.omnigent.test_codex_terminal_completion import (
    MARKER,
    _edge,
    _message,
    _run_step,
    _terminal,
    _tool,
)

_PINNED = Path(__file__).resolve().parents[3] / "omnigent"
_RUNNER = _PINNED / "omnigent/runner/native/orchestration.py"


def _pinned_server_verdicts() -> dict[str, str]:
    """Read how the pinned runner turns a policy response into a decision.

    The runner module needs packages the test image does not install, so its
    table is read from the pinned source rather than imported.
    """

    for node in ast.parse(_RUNNER.read_text()).body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and getattr(node.targets[0], "id", None)
            == "_OPENCODE_POLICY_ACTION_TO_DECISION"
        ):
            return ast.literal_eval(node.value)
    raise AssertionError("the pinned runner no longer maps OpenCode policy verdicts")


@pytest.fixture
def pinned(monkeypatch):
    """Import the pinned OpenCode harness without leaking it to other tests."""

    assert _RUNNER.is_file(), "initialize the pinned Omnigent submodule"

    def loaded() -> dict:
        return {
            name: module
            for name, module in sys.modules.items()
            if name.partition(".")[0] == "omnigent"
        }

    before = loaded()
    for name in before:
        del sys.modules[name]
    monkeypatch.syspath_prepend(str(_PINNED))
    try:
        importlib.import_module("filelock")
    except ModuleNotFoundError:
        # Only native bridge file writes take this lock; the forwarder here
        # writes none, so the test image need not install the package.
        stand_in = types.ModuleType("filelock")
        stand_in.FileLock = object
        stand_in.Timeout = TimeoutError
        monkeypatch.setitem(sys.modules, "filelock", stand_in)
    try:
        yield SimpleNamespace(
            forwarder=importlib.import_module(
                "omnigent.harnesses.opencode_native.forwarder"
            ),
            client=importlib.import_module("omnigent.harnesses.opencode_native.client"),
            verdicts=_pinned_server_verdicts(),
        )
    finally:
        for name in loaded():
            del sys.modules[name]
        sys.modules.update(before)


class _OpenCode:
    """Record the answers OpenCode receives for its permission requests."""

    def __init__(self) -> None:
        self.replies: list[str] = []
        self.replied = asyncio.Event()

    async def reply_permission(self, session_id, request_id, decision, message=None):
        self.replies.append(decision)
        self.replied.set()
        return True


class _PolicyServer:
    """Answer each evaluation with a policy response, or park it like an ask."""

    def __init__(self, verdicts, response):
        self.verdicts = verdicts
        self.response = response
        self.evaluated: list[dict] = []
        self.parked = asyncio.Event()
        self.settled = asyncio.Event()

    async def evaluate(self, normalized):
        self.evaluated.append(dict(normalized))
        if self.response is None:
            # The card waits for a person; the server answers only when one
            # does, or when the policy's ask timeout fails it closed.
            self.parked.set()
            await self.settled.wait()
        return {"decision": self.verdicts.get(str(self.response), "ask")}


async def _ask_for_tool(pinned, server):
    opencode = _OpenCode()
    forwarder = pinned.forwarder.OpenCodeNativeForwarder(
        session_id="conv-1",
        opencode_session_id="ses-1",
        opencode_client=opencode,
        server_client=SimpleNamespace(),
        workspace="/workspaces/run",
        policy_evaluator=server.evaluate,
    )
    await forwarder.handle_event(
        pinned.client.OpenCodeEvent(
            id="evt-1",
            type="permission.asked",
            data={
                "id": "per-1",
                "sessionID": "ses-1",
                "action": "shell",
                "resources": ["git push origin main"],
                "source": {"type": "tool", "messageID": "msg-1", "id": "call-1"},
            },
            location=None,
        )
    )
    return opencode


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "reply"),
    [
        ("POLICY_ACTION_ALLOW", "once"),
        ("POLICY_ACTION_DENY", "reject"),
        # An ask the server could not hold for a person, or a response nobody
        # recognises, is refused rather than approved.
        ("POLICY_ACTION_ASK", "reject"),
        ("POLICY_ACTION_UNSPECIFIED", "reject"),
    ],
)
async def test_opencode_tool_call_follows_the_policy_response(pinned, response, reply):
    server = _PolicyServer(pinned.verdicts, response)

    opencode = await _ask_for_tool(pinned, server)
    await asyncio.wait_for(opencode.replied.wait(), timeout=5)

    assert opencode.replies == [reply]
    [evaluated] = server.evaluated
    assert evaluated["harness"] == "opencode-native"
    assert evaluated["action"] == "shell"
    assert evaluated["command"] == "git push origin main"


@pytest.mark.asyncio
async def test_policy_ask_is_never_answered_without_a_person(pinned):
    server = _PolicyServer(pinned.verdicts, None)

    opencode = await _ask_for_tool(pinned, server)
    await asyncio.wait_for(server.parked.wait(), timeout=5)
    await asyncio.sleep(0.05)
    assert opencode.replies == []

    # The policy's ask timeout ends the wait as a denial, never an approval.
    server.response = "POLICY_ACTION_DENY"
    server.settled.set()
    await asyncio.wait_for(opencode.replied.wait(), timeout=5)
    assert opencode.replies == ["reject"]


_PUSH = _tool("shell", "push")
_PUSH_REJECTED = {
    **_tool("shell", "push", output=True),
    "data": {
        "name": "shell",
        "call_id": "push",
        "output": "The user rejected permission to use this specific tool call.",
    },
}
_POLICY_ASK = {
    "type": "response.elicitation_request",
    "elicitation_id": "elicit_evaluate_" + "0" * 32,
    "method": "elicitation/create",
    "params": {
        "mode": "form",
        "message": "Pushing needs a reviewer",
        "requestedSchema": {},
        "phase": "tool_call",
        "policy_name": "require-push-review",
        "content_preview": json.dumps(
            {"name": "shell", "arguments": {"command": "git push origin main"}}
        ),
    },
}


def _opencode(*work, **fields):
    return {
        **_terminal(),
        "harness": "opencode-native",
        "status": "running",
        "items": [
            _message("user", MARKER),
            _message("assistant", "I will push the branch"),
            *work,
        ],
        **fields,
    }


def _opencode_step(monkeypatch, tmp_path, *, snapshots, frames, reattached=None):
    return _run_step(
        monkeypatch,
        tmp_path,
        reattached=reattached,
        snapshots=snapshots,
        frames=frames,
        parameters={
            "omnigent": {
                "agent": {"agentId": "agent-1", "harnessOverride": "opencode-native"},
                "session": {"allowEmptyWorkspace": True},
                "prompt": {"text": "Push the branch"},
            }
        },
    )


@pytest.mark.parametrize(
    ("outcome", "answer"),
    [
        ("allow", _tool("shell", "push", output=True)),
        # A denial reaches the agent as a rejected call; the turn goes on.
        ("deny", _PUSH_REJECTED),
    ],
)
def test_opencode_step_finishes_after_an_allowed_or_denied_call(
    monkeypatch, tmp_path, outcome, answer
):
    finished = _opencode(
        _PUSH, answer, _message("assistant", f"Push {outcome}ed"), status="idle"
    )
    result, effects = _opencode_step(
        monkeypatch,
        tmp_path,
        snapshots={0: _opencode(_PUSH), 100: finished},
        frames={0.5: _edge("running"), 100: _edge("idle")},
    )

    assert result.metadata["normalizedStatus"] == "completed"
    assert result.provider_error_code is None
    assert [name for name, _ in effects] == ["capture"]


@pytest.mark.parametrize(
    "reattached", [None, {"eventsCaptured": 2}], ids=["live", "reattached"]
)
def test_opencode_policy_ask_ends_the_step_at_its_window(
    monkeypatch, tmp_path, reattached
):
    waiting = _opencode(_PUSH, pending_elicitations=[_POLICY_ASK])
    result, effects = _opencode_step(
        monkeypatch,
        tmp_path,
        reattached=reattached,
        snapshots={0: waiting},
        frames={} if reattached else {0.5: _edge("running")},
    )

    assert result.provider_error_code == "OMNIGENT_APPROVAL_UNANSWERED"
    assert result.retry_recommendation == "do_not_retry"
    summary = result.summary
    assert "Pushing needs a reviewer" in summary
    assert "require-push-review" in summary
    assert "shell" in summary
    assert "change Omnigent policy require-push-review" in summary
    # A permission mode cannot change a policy's ask.
    assert "no-prompt permission mode" not in summary
    # Arguments the policy saw stay out of the failure.
    assert "git push" not in summary
    # The 300-second window, plus at most one 30-second observation interval.
    assert 300 <= effects[0][1] <= 335


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "advice"),
    [
        (_POLICY_ASK["params"], "change Omnigent policy require-push-review"),
        ({"message": "Codex wants to run **make**"}, "no-prompt permission mode"),
    ],
    ids=["policy", "harness"],
)
async def test_unanswered_prompt_advice_matches_who_asked(params, advice):
    loop = asyncio.get_running_loop()
    watchdog = execute._MarkedTurnStartWatchdog(
        loop=loop, timeout_seconds=300, approval_wait_timeout_seconds=900
    )
    snapshot = {
        "status": "running",
        "active_response_id": "resp-1",
        "pending_elicitations": [{"elicitation_id": "elicit-1", "params": params}],
    }
    state = {"boundarySource": "marker", "progress": True, "signature": ["work"]}
    start = loop.time()
    watchdog.observe(snapshot, state, observation_started_at=start)

    with pytest.raises(execute.OmnigentApprovalUnansweredError) as failure:
        watchdog.observe(snapshot, state, observation_started_at=start + 901)

    assert advice in str(failure.value)
