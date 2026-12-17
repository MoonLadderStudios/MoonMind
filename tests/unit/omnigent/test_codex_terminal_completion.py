"""Correlated native completion avoids a heuristic wait without weakening it."""

from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from moonmind.omnigent import execute
from moonmind.omnigent.bridge_artifacts import LocalOmnigentArtifactGateway
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from tests.helpers.omnigent_informational_frames import (
    PRIVATE_TEXT,
    informational_frames,
    side_chat_frame,
)
from tests.helpers.omnigent_session_reads import USAGE, read_session

MARKER = "MoonMind-Omnigent-Run: current-turn"
RESPONSE_ID = "codex_turn_current"


def _message(role, text, *, phase=None):
    data = {"role": role, "content": [{"type": "output_text", "text": text}]}
    if phase is not None:
        data["phase"] = phase
    return {
        "id": f"{role}-{text}",
        "type": "message",
        "status": "completed",
        "response_id": RESPONSE_ID,
        "data": data,
    }


def _terminal():
    return {
        "id": "session-1",
        "harness": "codex-native",
        "status": "idle",
        "active_response_id": None,
        "pending_inputs": [],
        "pending_elicitations": [],
        "terminal_pending": False,
        "items": [
            _message("user", MARKER),
            _message("assistant", "Done", phase="final_answer"),
        ],
    }


async def _poll(monkeypatch, snapshots, *, read_latencies=(), **kwargs):
    """Run the actual polling decision with deterministic elapsed time."""
    clock = SimpleNamespace(now=0.0, time=lambda: clock.now)
    calls = []
    heartbeats = []

    class Client:
        async def list_session_child_sessions(self, session_id):
            return {"data": [], "has_more": False}

        async def get_session(self, session_id, **options):
            assert session_id == "session-1"
            snapshot = snapshots[min(len(calls), len(snapshots) - 1)]
            if len(calls) < len(read_latencies):
                clock.now += read_latencies[len(calls)]
            calls.append(snapshot)
            return read_session(copy.deepcopy(snapshot), options)

    async def sleep(seconds):
        clock.now += seconds

    async def wait_for(awaitable, **kwargs):
        return await awaitable

    with monkeypatch.context() as scoped:
        scoped.setattr(execute.asyncio, "get_running_loop", lambda: clock)
        scoped.setattr(execute.asyncio, "sleep", sleep)
        scoped.setattr(execute.asyncio, "wait_for", wait_for)
        scoped.setattr(execute, "_safe_heartbeat", heartbeats.append)
        result = await execute._await_marked_turn_terminal(
            client=Client(),
            session_id="session-1",
            marker=MARKER,
            event_count=3,
            terminal_status=kwargs.pop("terminal_status", "completed"),
            **kwargs,
        )
    return result, clock.now, calls, heartbeats


@pytest.mark.asyncio
async def test_correlated_native_final_answer_skips_sixty_second_wait(monkeypatch):
    result, elapsed, calls, _ = await _poll(
        monkeypatch, [_terminal()], native_terminal_response_id=RESPONSE_ID
    )
    assert result[0] == "completed"
    assert elapsed == 0
    assert len(calls) == 2


def _tool(name="shell", call_id="tool-1", *, output=False):
    return {
        "id": f"{call_id}-{'output' if output else 'call'}",
        "type": "function_call_output" if output else "function_call",
        "status": "completed",
        "response_id": RESPONSE_ID,
        "data": {"name": name, "call_id": call_id},
    }


@pytest.mark.parametrize(
    "scenario",
    [
        "missing-phase",
        "commentary",
        "partial-answer",
        "empty-answer",
        "streaming-answer",
        "interrupted-answer",
        "child-return",
        "unknown-harness",
        "claude",
        "wrong-session",
        "running",
        "waiting",
        "active-response",
        "missing-response-field",
        "pending-input",
        "pending-elicitation",
        "missing-pending-inputs",
        "terminal-pending",
        "background-count",
        "background-task",
        "provider-error",
        "plan-mode",
        "newer-user",
        "prior-final",
        "marker-evicted",
        "wrong-response",
        "marker-wrong-response",
        "unmatched-before-final",
        "unmatched-after-final",
        "matched-tool-after-final",
        "unfinished-diff",
        "streaming-diff",
        "anonymous-call",
        "foreign-turn-item",
        "unknown-item",
        "nonmapping-item",
    ],
)
def test_fast_path_rejects_ambiguous_or_unfinished_snapshots(scenario):
    snapshot = _terminal()
    answer = snapshot["items"][-1]
    if scenario == "missing-phase":
        answer["data"].pop("phase")
    elif scenario in {"commentary", "partial-answer"}:
        answer["data"]["phase"] = scenario.replace("-", "_")
    elif scenario == "empty-answer":
        answer["data"]["content"] = []
    elif scenario == "streaming-answer":
        answer["status"] = "in_progress"
    elif scenario == "interrupted-answer":
        answer["data"]["interrupted"] = True
    elif scenario == "child-return":
        answer["data"]["subagent_return_id"] = "child-1"
    elif scenario in {"unknown-harness", "claude"}:
        snapshot["harness"] = "claude-native" if scenario == "claude" else None
    elif scenario == "wrong-session":
        snapshot["id"] = "another-session"
    elif scenario in {"running", "waiting"}:
        snapshot["status"] = scenario
    elif scenario == "active-response":
        snapshot["active_response_id"] = RESPONSE_ID
    elif scenario == "missing-response-field":
        snapshot.pop("active_response_id")
    elif scenario == "pending-input":
        snapshot["pending_inputs"] = [{"content": "new work"}]
    elif scenario == "pending-elicitation":
        snapshot["pending_elicitations"] = [{"id": "approval-1"}]
    elif scenario == "missing-pending-inputs":
        snapshot.pop("pending_inputs")
    elif scenario == "terminal-pending":
        snapshot["terminal_pending"] = True
    elif scenario == "background-count":
        snapshot["background_task_count"] = 1
    elif scenario == "background-task":
        snapshot["background_tasks"] = [{"id": "task-1"}]
    elif scenario == "provider-error":
        snapshot["last_task_error"] = {"message": "failed"}
    elif scenario == "plan-mode":
        snapshot["labels"] = {"omnigent.codex_native.collaboration_mode": "plan"}
    elif scenario == "newer-user":
        snapshot["items"].append(_message("user", "Continue"))
    elif scenario == "prior-final":
        snapshot["items"].reverse()
    elif scenario == "marker-evicted":
        snapshot["items"].pop(0)
    elif scenario == "wrong-response":
        answer["response_id"] = "codex_turn_prior"
    elif scenario == "marker-wrong-response":
        snapshot["items"][0]["response_id"] = "injection-response"
    elif scenario == "unmatched-before-final":
        snapshot["items"].insert(1, _tool())
    elif scenario == "unmatched-after-final":
        snapshot["items"].append(_tool())
    elif scenario == "matched-tool-after-final":
        snapshot["items"].extend([_tool(), _tool(output=True)])
    elif scenario == "unfinished-diff":
        snapshot["items"].append(_tool("turn_diff"))
    elif scenario == "streaming-diff":
        snapshot["items"].extend([_tool("turn_diff"), _tool(output=True)])
        snapshot["items"][-1]["status"] = "in_progress"
    elif scenario == "anonymous-call":
        snapshot["items"].insert(1, _tool(call_id=None))
    elif scenario == "foreign-turn-item":
        snapshot["items"].insert(1, _tool())
        snapshot["items"][1]["response_id"] = "codex_turn_other"
    elif scenario == "unknown-item":
        snapshot["items"].append({"type": "unknown", "status": "completed"})
    elif scenario == "nonmapping-item":
        snapshot["items"].append(None)
    else:
        raise AssertionError(scenario)
    state = execute._marked_turn_item_state(
        snapshot, marker=MARKER, baseline_item_ids=frozenset({"old-item"})
    )
    assert not execute._snapshot_confirms_native_final_answer(
        snapshot, session_id="session-1", response_id=RESPONSE_ID, turn_state=state
    )


@pytest.mark.asyncio
async def test_matched_work_and_paired_turn_diff_preserve_fast_path(monkeypatch):
    snapshot = _terminal()
    snapshot["items"][1:1] = [_tool(), _tool(output=True)]
    snapshot["items"].extend(
        [_tool("turn_diff", "diff-1"), _tool(call_id="diff-1", output=True)]
    )
    result, elapsed, _, heartbeats = await _poll(
        monkeypatch, [snapshot], native_terminal_response_id=RESPONSE_ID
    )
    assert result[0] == "completed"
    assert elapsed == 0
    assert heartbeats[-1]["markedTurnTerminalEvidence"] == "codex_native_final_answer"


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["phase", "correlated-event"])
async def test_legacy_projection_keeps_sixty_second_fallback(monkeypatch, missing):
    snapshot = _terminal()
    if missing == "phase":
        snapshot["items"][-1]["data"].pop("phase")
    result, elapsed, calls, _ = await _poll(
        monkeypatch,
        [snapshot],
        native_terminal_response_id=RESPONSE_ID if missing == "phase" else None,
    )
    assert result[0] == "completed"
    assert elapsed == 60
    assert len(calls) == 31


@pytest.mark.asyncio
async def test_tool_only_projection_keeps_three_hundred_second_fallback(monkeypatch):
    snapshot = _terminal()
    snapshot["items"][1:] = [_tool(), _tool(output=True)]
    result, elapsed, _, _ = await _poll(
        monkeypatch, [snapshot], native_terminal_response_id=RESPONSE_ID
    )
    assert result[0] == "completed"
    assert elapsed == 300


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "canceled", "timed_out"])
async def test_final_answer_never_overrides_nonsuccess_terminal(monkeypatch, status):
    result, elapsed, _, _ = await _poll(
        monkeypatch,
        [_terminal()],
        native_terminal_response_id=RESPONSE_ID,
        terminal_status=status,
    )
    assert result[0] == status
    assert elapsed == 60


@pytest.mark.asyncio
async def test_native_finalization_must_settle_before_fast_path(monkeypatch):
    active = _terminal()
    active["status"] = "running"
    active["active_response_id"] = RESPONSE_ID
    incomplete = _terminal()
    incomplete["items"].append(_tool("turn_diff", "diff-1"))
    completed = copy.deepcopy(incomplete)
    completed["items"].append(_tool(call_id="diff-1", output=True))
    result, elapsed, calls, _ = await _poll(
        monkeypatch,
        [active, incomplete, completed],
        native_terminal_response_id=RESPONSE_ID,
    )
    assert result[0] == "completed"
    assert elapsed == 4
    assert len(calls) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario,expected_status,fast",
    [
        ("correlated", "completed", True),
        ("no-running", "completed", False),
        ("pre-dispatch-running", "completed", False),
        ("wrong-running-response", "completed", False),
        ("wrong-idle-response", "completed", False),
        ("child-running", "completed", False),
        ("child-idle", "completed", False),
        ("injection-completed", "completed", False),
        ("interrupted-then-idle", "canceled", False),
        ("repaint-then-correlated", "completed", True),
        ("repaint-then-interrupted", "canceled", False),
        ("stream-closed", "ambiguous", False),
        ("active-child", "completed", False),
        ("interrupted-child", "completed", False),
        ("completed-child", "completed", False),
        ("child-lookup-failed", "completed", False),
        ("child-lookup-timeout", "completed", False),
        ("malformed-children", "completed", False),
        ("observation-gap-during-child-read", "completed", False),
        ("new-input-during-child-read", "completed", False),
        ("failure-during-child-read", "failed", False),
        ("archived-child", "completed", False),
        ("pre-dispatch-child", "completed", False),
        ("child-update", "completed", False),
        ("resume-gap", "completed", False),
        ("historical-items", "completed", False),
        ("attached-session", "completed", False),
        ("stream-read-failed", "completed", False),
    ],
)
async def test_execution_requires_live_same_turn_lifecycle_edges(
    monkeypatch, tmp_path, scenario, expected_status, fast
):
    import httpx

    from moonmind.workflows.adapters.omnigent_client import OmnigentClientError

    terminal = _terminal()
    heartbeats = []
    awaited = []
    diagnostics = []

    def edge(status, *, response_id=RESPONSE_ID, conversation_id="session-1"):
        return {
            "type": "session.status",
            "status": status,
            "response_id": response_id,
            "conversation_id": conversation_id,
        }

    class Client:
        def __init__(self, **kwargs):
            self.posted = asyncio.Event()

        async def list_agents(self):
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload):
            return {"id": "session-1"}

        async def post_event(self, session_id, payload):
            terminal["items"][0] = _message(
                "user", execute._first_message_text(payload)
            )
            self.posted.set()
            return {}

        async def list_session_child_sessions(self, session_id):
            if scenario == "child-lookup-failed":
                raise OmnigentClientError("child list unavailable")
            if scenario == "child-lookup-timeout":
                raise TimeoutError()
            if scenario == "malformed-children":
                return {"data": []}
            if scenario == "observation-gap-during-child-read":
                diagnostics.append({"code": "omnigent_stream_read_interrupted"})
            if scenario == "new-input-during-child-read":
                terminal["pending_inputs"] = [{"content": "new work"}]
                self.reads_until_consumed = 3
            if scenario == "failure-during-child-read":
                terminal["status"] = "failed"
            if scenario in {"active-child", "interrupted-child", "completed-child"}:
                return {
                    "data": [{"id": "child-1", "status": scenario}],
                    "has_more": False,
                }
            return {"data": [], "has_more": False}

        async def get_session(self, session_id, **_options):
            if terminal["pending_inputs"]:
                self.reads_until_consumed -= 1
                if not self.reads_until_consumed:
                    terminal["pending_inputs"] = []
            return (
                copy.deepcopy(terminal)
                if self.posted.is_set()
                else {
                    "id": "session-1",
                    "items": (
                        [_message("assistant", "Earlier work")]
                        if scenario == "historical-items"
                        else []
                    ),
                }
            )

        async def stream_events(self, session_id):
            child_event = {
                "type": "session.created",
                "conversation_id": "session-1",
                "parent_session_id": "session-1",
                "child_session_id": "child-1",
            }
            if scenario == "pre-dispatch-child":
                yield child_event
            if scenario == "pre-dispatch-running":
                yield edge("running")
            await self.posted.wait()
            if scenario not in {"no-running", "pre-dispatch-running"}:
                yield edge(
                    "running",
                    response_id=(
                        "codex_turn_other"
                        if scenario == "wrong-running-response"
                        else RESPONSE_ID
                    ),
                    conversation_id=(
                        "child-1" if scenario == "child-running" else "session-1"
                    ),
                )
            if scenario == "archived-child":
                # Archiving empties the child catalog but not this evidence.
                yield child_event
            if scenario == "child-update":
                yield {**child_event, "type": "session.child_session.updated"}
            if scenario == "resume-gap":
                yield {"type": "stream.resume_gap", "conversation_id": "session-1"}
            if scenario == "stream-closed":
                return
            if scenario == "stream-read-failed":
                raise OmnigentClientError("stream interrupted") from httpx.ReadError(
                    "closed"
                )
            if scenario.startswith("repaint-then-"):
                # A TUI repaint can sit ahead of queued lifecycle edges; its
                # budget observation must not consume or pre-empt them.
                yield {"type": "session.terminal.activity", "session_id": "session-1"}
            if scenario in {"interrupted-then-idle", "repaint-then-interrupted"}:
                yield {
                    "type": "session.interrupted",
                    "conversation_id": "session-1",
                    "response_id": RESPONSE_ID,
                }
            if scenario == "injection-completed":
                yield {
                    "type": "response.completed",
                    "response_id": "injection-response",
                }
            else:
                yield edge(
                    "idle",
                    response_id=(
                        "codex_turn_other"
                        if scenario == "wrong-idle-response"
                        else RESPONSE_ID
                    ),
                    conversation_id=(
                        "child-1" if scenario == "child-idle" else "session-1"
                    ),
                )

    real_wait = execute._await_marked_turn_terminal

    async def bounded_wait(**kwargs):
        awaited.append(kwargs.get("native_terminal_response_id"))
        if scenario == "observation-gap-during-child-read":
            kwargs["observation_diagnostics"] = diagnostics
        kwargs.update(
            quiet_period_seconds=0,
            tool_only_quiet_period_seconds=0,
            interval_seconds=0.1,
        )
        return await real_wait(**kwargs)

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(execute, "OmnigentHttpClient", Client)
    monkeypatch.setattr(execute, "_await_marked_turn_terminal", bounded_wait)
    monkeypatch.setattr(execute, "_safe_heartbeat", heartbeats.append)
    monkeypatch.setattr(execute, "_TERMINAL_RECONCILIATION_INTERVAL_SECONDS", 0.01)
    execution = execute.run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-native-final",
            idempotencyKey="idem-native-final",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "Do the task"},
                }
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
        resume_session_id="session-1" if scenario == "attached-session" else None,
    )
    if expected_status == "ambiguous":
        with pytest.raises(execute.OmnigentSessionStillRunningError):
            await execution
        assert not awaited
        return
    result = await execution
    assert result.metadata["normalizedStatus"] == expected_status
    assert (
        any(
            h.get("markedTurnTerminalEvidence") == "codex_native_final_answer"
            for h in heartbeats
        )
        is fast
    )
    if fast:
        assert RESPONSE_ID in awaited


@pytest.mark.asyncio
async def test_slow_snapshot_requires_another_fresh_observation(monkeypatch):
    result, elapsed, calls, _ = await _poll(
        monkeypatch,
        [_terminal()],
        read_latencies=[9, 0],
        native_terminal_response_id=RESPONSE_ID,
    )
    assert result[0] == "completed"
    assert elapsed == 11
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_child_catalog_read_uses_encoded_session_and_one_row_limit():
    import httpx

    from moonmind.workflows.adapters.omnigent_client import OmnigentHttpClient

    async def handler(request):
        assert request.method == "GET"
        assert (
            request.url.raw_path == b"/v1/sessions/session%2F1/child_sessions?limit=1"
        )
        return httpx.Response(200, json={"data": [], "has_more": False})

    client = OmnigentHttpClient(
        base_url="https://omnigent.test", transport=httpx.MockTransport(handler)
    )
    assert await client.list_session_child_sessions("session/1") == {
        "data": [],
        "has_more": False,
    }


def _stale_idle(evidence=None):
    """Project ``idle`` after a preamble, with the named live evidence beside it."""

    snapshot = _terminal()
    snapshot["items"][-1] = _message("assistant", "I will inspect the repository")
    if evidence in {"active-response", "ended-response"}:
        snapshot["active_response_id"] = RESPONSE_ID
    elif evidence == "pending-approval":
        snapshot["pending_elicitations"] = [
            {"elicitation_id": "approval-1", "params": {"message": "Run the build?"}}
        ]
    elif evidence == "queued-input":
        snapshot["pending_inputs"] = [
            {"pending_id": "pending-2", "content": [{"text": "Also run the tests"}]}
        ]
    else:
        assert evidence is None
    return snapshot


def _watchdog(*, terminal_response_ids=(), **kwargs):
    watchdog = execute._MarkedTurnStartWatchdog(
        loop=SimpleNamespace(time=lambda: 0.0), timeout_seconds=300, **kwargs
    )
    watchdog.restore_terminal_response_ids(list(terminal_response_ids))
    return watchdog


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evidence,reported",
    [
        ("active-response", "active_response"),
        ("pending-approval", "pending_elicitation"),
        ("queued-input", "pending_input"),
    ],
)
async def test_quiet_period_starts_only_after_live_evidence_clears(
    monkeypatch, evidence, reported
):
    held = _stale_idle(evidence)
    # 150 seconds of an unchanged transcript, well past the 60-second window.
    result, elapsed, _, heartbeats = await _poll(
        monkeypatch, [held] * 75 + [_stale_idle()]
    )
    assert result[0] == "completed"
    assert elapsed == 150 + 60
    assert heartbeats[0]["turnUnsettledWork"] == reported
    assert heartbeats[-1]["turnUnsettledWork"] is None


@pytest.mark.asyncio
async def test_live_evidence_at_the_final_read_withholds_success(monkeypatch):
    # The read that would end the quiet period is the one that shows new work.
    result, elapsed, _, _ = await _poll(
        monkeypatch,
        [_stale_idle()] * 30 + [_stale_idle("queued-input"), _stale_idle()],
    )
    assert result[0] == "completed"
    assert elapsed == 62 + 60


@pytest.mark.asyncio
async def test_response_known_to_have_ended_does_not_hold_the_turn(monkeypatch):
    result, elapsed, _, _ = await _poll(
        monkeypatch,
        [_stale_idle("ended-response")],
        start_watchdog=_watchdog(terminal_response_ids=[RESPONSE_ID]),
    )
    assert result[0] == "completed"
    assert elapsed == 60


@pytest.mark.asyncio
async def test_another_response_ending_does_not_settle_the_active_one(monkeypatch):
    with pytest.raises(execute.OmnigentSessionStillRunningError):
        await _poll(
            monkeypatch,
            [_stale_idle("active-response")],
            start_watchdog=_watchdog(terminal_response_ids=["injection-response"]),
            timeout_seconds=600,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "canceled", "timed_out"])
@pytest.mark.parametrize(
    "evidence", ["active-response", "pending-approval", "queued-input"]
)
async def test_live_evidence_never_delays_a_nonsuccess_outcome(
    monkeypatch, evidence, status
):
    _, elapsed, _, _ = await _poll(
        monkeypatch, [_stale_idle(evidence)], terminal_status=status
    )
    assert elapsed == 60

    snapshot = {**_stale_idle(evidence), "status": status}
    result, elapsed, _, _ = await _poll(monkeypatch, [snapshot])
    assert result[0] == status
    assert elapsed == 0


@pytest.mark.parametrize(
    "evidence", ["active-response", "pending-approval", "queued-input"]
)
def test_lost_host_ends_a_held_turn_within_its_grace(evidence):
    snapshot = {
        **_stale_idle(evidence),
        "runner_online": False,
        "host_online": False,
        "host_resumable": False,
    }
    state = execute._marked_turn_item_state(snapshot, marker=MARKER)
    # A preamble looks like a final answer; the live evidence says otherwise.
    assert state["terminalAssistantAfterWork"]
    watchdog = _watchdog()
    watchdog.observe(snapshot, state, observation_started_at=0)
    watchdog.observe(snapshot, state, observation_started_at=179)
    with pytest.raises(execute.OmnigentSessionHostLostError):
        watchdog.observe(snapshot, state, observation_started_at=180)


def test_input_nobody_consumes_is_bounded_by_the_stall_budget():
    snapshot = _stale_idle("queued-input")
    state = execute._marked_turn_item_state(snapshot, marker=MARKER)
    watchdog = _watchdog(stall_timeout_seconds=900)
    watchdog.observe(snapshot, state, observation_started_at=0)
    watchdog.observe(snapshot, state, observation_started_at=899)
    with pytest.raises(execute._MarkedTurnStalledError):
        watchdog.observe(snapshot, state, observation_started_at=900)


class _VirtualTimeLoop(asyncio.SelectorEventLoop):
    """Advance straight to the next timer, so real time budgets run instantly."""

    _now = 0.0

    def time(self):
        return self._now

    def _run_once(self):
        if not self._ready and self._scheduled:
            self._now = max(self._now, self._scheduled[0]._when)
        super()._run_once()


def _run_step(
    monkeypatch,
    tmp_path,
    *,
    frames,
    snapshots,
    reattached,
    stream_ends=False,
    transcript=(),
    parameters=None,
    reads=None,
):
    """Run one step on a scripted provider, with every production time budget.

    ``frames`` and ``snapshots`` map seconds after dispatch (or reattachment) to
    the stream frame sent, or the session projection that applies, from then on.
    Each session read gets only the fields it asks for, and its options are
    added to ``reads``. ``transcript`` is what the paged items route returns,
    oldest first.
    """

    posts = []
    effects = []

    class Client:
        def __init__(self, **kwargs):
            self.started = asyncio.Event()
            self.start = None
            if reattached:
                self._begin()

        def _begin(self):
            self.start = asyncio.get_running_loop().time()
            self.started.set()

        def _elapsed(self):
            return asyncio.get_running_loop().time() - self.start

        async def list_agents(self):
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload):
            assert not reattached
            return {"id": "session-1"}

        async def post_event(self, session_id, payload):
            posts.append(payload)
            self.marked = _message("user", execute._first_message_text(payload))
            self._begin()
            return {}

        async def list_session_child_sessions(self, session_id):
            return {"data": [], "has_more": False}

        async def get_session(self, session_id, **options):
            if reads is not None:
                reads.append(options)
            if self.start is None:
                return read_session({"id": "session-1", "items": []}, options)
            now = self._elapsed()
            snapshot = copy.deepcopy(
                snapshots[max(at for at in snapshots if at <= now)]
            )
            if not reattached:
                snapshot["items"][0] = self.marked
            return read_session(snapshot, options)

        async def list_session_items(self, session_id, *, after=None):
            page = list(transcript)[::-1]
            return {"data": page, "last_id": page[-1]["id"], "has_more": False}

        async def interrupt(self, session_id):
            effects.append(("interrupt", self._elapsed()))

        async def stop_session(self, session_id):
            effects.append(("stop", self._elapsed()))

        async def stream_events(self, session_id):
            await self.started.wait()
            for at, frame in sorted(frames.items()):
                await asyncio.sleep(max(0.0, at - self._elapsed()))
                yield frame
            if not stream_ends:
                await asyncio.Future()

    async def step():
        real_capture = execute._build_capture_bundle

        async def capture(**kwargs):
            effects.append(("capture", asyncio.get_running_loop().time()))
            return await real_capture(**kwargs)

        with monkeypatch.context() as scoped:
            scoped.setenv("OMNIGENT_ENABLED", "true")
            scoped.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
            scoped.setattr(execute, "OmnigentHttpClient", Client)
            scoped.setattr(execute, "_build_capture_bundle", capture)
            if reattached:
                scoped.setattr(
                    execute,
                    "_heartbeat_state",
                    lambda: {
                        "omnigentSessionId": "session-1",
                        "firstMessagePosted": True,
                        "preDispatchItemIds": ["prior-item"],
                        **reattached,
                    },
                )
            return await execute.run_omnigent_execution(
                AgentExecutionRequest(
                    agentKind="external",
                    agentId="omnigent",
                    correlationId="corr-stale-idle",
                    idempotencyKey="idem-stale-idle",
                    timeoutPolicy={
                        "timeout_seconds": 3600,
                        "progress_stall_seconds": 300,
                    },
                    parameters={
                        "omnigent": {
                            "agent": {"agentName": "codex-native-ui"},
                            "session": {"allowEmptyWorkspace": True},
                            "prompt": {"text": "Do the task"},
                        },
                        **(parameters or {}),
                    },
                ),
                artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
            )

    # Temporal ends a real Activity; a step that outlives its budget fails here.
    with asyncio.Runner(loop_factory=_VirtualTimeLoop) as runner:
        result = runner.run(asyncio.wait_for(step(), timeout=3600))
    # A held or reattached turn is watched, never prompted again.
    assert len(posts) == (0 if reattached else 1)
    return result, effects


def _edge(status, **extra):
    return {
        "type": "session.status",
        "status": status,
        "conversation_id": "session-1",
        "response_id": RESPONSE_ID,
        **extra,
    }


# Reattachment opens a new live tail: the idle edge sent before it is not replayed.
_ATTACHMENTS = pytest.mark.parametrize(
    "reattached", [None, {"eventsCaptured": 2}], ids=["live", "reattached"]
)


def _frames(reattached, **later):
    first = {} if reattached else {0.5: _edge("running"), 1: _edge("idle")}
    return {**first, **{float(at.lstrip("t")): frame for at, frame in later.items()}}


@_ATTACHMENTS
@pytest.mark.parametrize(
    "evidence", ["active-response", "pending-approval", "queued-input"]
)
def test_step_waits_for_the_tool_call_behind_a_stale_idle(
    monkeypatch, tmp_path, reattached, evidence
):
    working = _stale_idle()
    working.update(status="running", active_response_id=RESPONSE_ID)
    working["items"].append(_tool())
    answered = copy.deepcopy(working)
    answered.update(status="idle", active_response_id=None)
    answered["items"] += [
        _tool(output=True),
        _message("assistant", "The actual answer"),
    ]
    result, effects = _run_step(
        monkeypatch,
        tmp_path,
        reattached=reattached,
        snapshots={0: _stale_idle(evidence), 200: working, 260: answered},
        frames=_frames(reattached, t200=_edge("running"), t260=_edge("idle")),
    )
    assert result.metadata["normalizedStatus"] == "completed"
    assert [name for name, _ in effects] == ["capture"]
    assert effects[0][1] >= 260 + 60


_OBSERVATION_READ = {
    "include_items": True,
    "include_liveness": True,
    "include_usage": False,
}
_USAGE_READ = {
    "include_items": False,
    "include_liveness": False,
    "include_usage": True,
    "refresh_state": False,
}


def _saved_final_snapshot(root):
    [path] = root.rglob("output.omnigent.snapshot.final.json")
    return json.loads(path.read_text())


@_ATTACHMENTS
@pytest.mark.parametrize(
    "ending,outcome,earliest",
    [
        ("finished", None, 60),
        ("failed", "boom", 100),
        ("lost-host", "OMNIGENT_SESSION_HOST_LOST", 280),
        ("unanswered-approval", "OMNIGENT_APPROVAL_UNANSWERED", 300),
    ],
)
def test_usage_is_read_once_for_the_saved_chat_however_the_turn_ends(
    monkeypatch, tmp_path, reattached, ending, outcome, earliest
):
    """Omnigent sums usage over the whole child tree each time it is asked."""

    online = {"runner_online": True, "host_online": True, **USAGE}
    snapshots = {0: {**_stale_idle(), **online}}
    frames = _frames(reattached)
    if ending == "failed":
        error = {"code": "boom", "message": "The provider failed"}
        snapshots = {
            0: {**_stale_idle("active-response"), **online},
            100: {
                **_stale_idle(),
                **online,
                "status": "failed",
                "last_task_error": error,
            },
        }
        frames[100.0] = _edge("failed", error=error)
    elif ending == "lost-host":
        held = {**_stale_idle("active-response"), **online}
        lost = {"runner_online": False, "host_online": False, "host_resumable": False}
        snapshots = {0: held, 100: {**held, **lost}}
    elif ending == "unanswered-approval":
        snapshots = {0: {**_stale_idle("pending-approval"), **online}}

    reads = []
    result, effects = _run_step(
        monkeypatch,
        tmp_path,
        reattached=reattached,
        snapshots=snapshots,
        frames=frames,
        reads=reads,
    )

    assert result.provider_error_code == outcome
    assert effects[0][1] >= earliest
    # The first read records the session as it was before the turn.
    before_turn, *observations, usage = reads
    assert before_turn == {}
    assert usage == _USAGE_READ
    assert len(observations) > 5
    assert all(options == _OBSERVATION_READ for options in observations)
    saved = _saved_final_snapshot(tmp_path)
    assert {name: saved[name] for name in USAGE} == USAGE
    assert saved["usage_included"] is True
    # Only the usage comes from the extra read, which leaves these out.
    assert len(saved["items"]) == 2
    assert saved["host_online"] is (ending != "lost-host")


@_ATTACHMENTS
def test_step_reports_the_failure_behind_a_stale_idle(
    monkeypatch, tmp_path, reattached
):
    failed = {**_stale_idle(), "status": "failed"}
    failed["last_task_error"] = {"code": "boom", "message": "The provider failed"}
    result, effects = _run_step(
        monkeypatch,
        tmp_path,
        reattached=reattached,
        snapshots={0: _stale_idle("active-response"), 200: failed},
        frames=_frames(
            reattached,
            t200=_edge(
                "failed", error={"code": "boom", "message": "The provider failed"}
            ),
        ),
    )
    assert result.metadata["normalizedStatus"] == "failed"
    assert result.summary == "The provider failed"
    assert [name for name, _ in effects] == ["capture"]
    assert 200 <= effects[0][1] < 260


@_ATTACHMENTS
def test_step_reads_an_interruption_behind_a_stale_idle(
    monkeypatch, tmp_path, reattached
):
    result, effects = _run_step(
        monkeypatch,
        tmp_path,
        reattached=reattached,
        snapshots={0: _stale_idle("active-response"), 200: _stale_idle()},
        frames=_frames(
            reattached,
            t200={
                "type": "session.interrupted",
                "conversation_id": "session-1",
                "response_id": RESPONSE_ID,
            },
        ),
    )
    assert result.metadata["normalizedStatus"] == "canceled"
    assert effects[0][1] >= 200


@_ATTACHMENTS
def test_unanswered_approval_behind_a_stale_idle_ends_at_its_window(
    monkeypatch, tmp_path, reattached
):
    result, effects = _run_step(
        monkeypatch,
        tmp_path,
        reattached=reattached,
        snapshots={0: _stale_idle("pending-approval")},
        frames=_frames(reattached),
    )
    assert result.provider_error_code == "OMNIGENT_APPROVAL_UNANSWERED"
    assert "Run the build?" in result.summary
    # The 300-second window, plus at most one 30-second observation interval.
    assert 300 <= effects[0][1] <= 335


def _claude_running(*work, **fields):
    """Project a running Claude turn, which never names an active response."""

    return {
        **_terminal(),
        "harness": "claude-native",
        "status": "running",
        "items": [
            _message("user", MARKER),
            _message("assistant", "I will inspect the repository"),
            *work,
        ],
        **fields,
    }


def _repaints(first, last):
    return {
        float(at): {"type": "session.terminal.activity", "conversation_id": "session-1"}
        for at in range(first, last, 5)
    }


def _approval_wait_before_reattachment(waited):
    """The state an earlier attempt recorded after ``waited`` seconds of a prompt."""

    prompt = execute._NativePermissionPrompt()
    prompt.observe_event(
        _edge("running", blocked_on="permission prompt"),
        session_id="session-1",
        observed_at=0.0,
    )
    watchdog = execute._MarkedTurnStartWatchdog(
        loop=SimpleNamespace(time=lambda: float(waited)),
        timeout_seconds=300,
        approval_wait_timeout_seconds=300,
        native_prompt=prompt,
    )
    snapshot = _claude_running(_tool("Bash"))
    watchdog.observe(
        snapshot,
        # A reattached step finds its turn by the item frontier ``_run_step`` saved.
        execute._marked_turn_item_state(
            snapshot,
            marker="not shown",
            baseline_item_ids=frozenset({"prior-item"}),
        ),
        observation_started_at=waited,
    )
    return watchdog.heartbeat_fields()


@pytest.mark.parametrize("reattached", [False, True], ids=["live", "reattached"])
@pytest.mark.parametrize("in_snapshot", [False, True], ids=["status-edge", "snapshot"])
def test_native_permission_prompt_ends_the_step_at_its_window(
    monkeypatch, tmp_path, reattached, in_snapshot
):
    # The terminal repaints behind the prompt throughout.
    frames = _repaints(5, 400)
    waiting = _claude_running(_tool("Bash"))
    if in_snapshot:
        waiting["blocked_on"] = "permission prompt"
    elif not reattached:
        frames[2.5] = _edge("running", blocked_on="permission prompt")
    result, effects = _run_step(
        monkeypatch,
        tmp_path,
        reattached=_approval_wait_before_reattachment(100) if reattached else None,
        snapshots={0: waiting},
        frames=frames,
    )
    assert result.provider_error_code == "OMNIGENT_APPROVAL_UNANSWERED"
    assert result.retry_recommendation == "do_not_retry"
    assert "permission prompt" in result.summary
    assert "Bash" in result.summary
    # The 300-second window, plus at most one 30-second observation interval.
    expected = 200 if reattached else 300
    assert expected <= effects[0][1] <= expected + 35


def test_answered_native_prompt_keeps_the_step_running(monkeypatch, tmp_path):
    working = _claude_running(_tool("Bash"))
    done = _claude_running(
        _tool("Bash"),
        _tool("Bash", output=True),
        _message("assistant", "Built"),
        status="idle",
    )
    result, effects = _run_step(
        monkeypatch,
        tmp_path,
        reattached=None,
        snapshots={0: working, 700: done},
        frames={
            **_repaints(5, 700),
            2: _edge("running", blocked_on="permission prompt"),
            251: _edge("running"),
            # A second prompt gets its own window.
            402: _edge("running", blocked_on="permission prompt"),
            651: _edge("running"),
            700: _edge("idle"),
        },
    )
    assert result.metadata["normalizedStatus"] == "completed"
    assert effects[0][1] >= 760


def test_native_prompt_raised_during_the_quiet_wait_stops_a_completion(
    monkeypatch, tmp_path
):
    # The preamble looks like a final answer and the snapshot omits the reason,
    # so only the edge behind the completion event shows that Claude is waiting.
    result, effects = _run_step(
        monkeypatch,
        tmp_path,
        reattached=None,
        snapshots={0: _claude_running()},
        frames={
            1: _edge("running"),
            2: {"type": "response.completed", "response_id": "injection"},
            30: _edge("running", blocked_on="permission prompt"),
        },
    )
    assert result.provider_error_code == "OMNIGENT_APPROVAL_UNANSWERED"
    assert 330 <= effects[0][1] <= 365


@pytest.mark.parametrize(
    "edge,projection",
    [
        (
            {"status": "waiting", "background_agents": [{"id": "agent-1"}]},
            {"background_agents": [{"id": "agent-1"}]},
        ),
        (
            {"status": "running"},
            {"pending_inputs": [{"pending_id": "p-1", "content": []}]},
        ),
        (
            {"status": "running", "blocked_on": "Retrying (attempt 2): Overloaded"},
            {"blocked_on": "Retrying (attempt 2): Overloaded"},
        ),
    ],
    ids=["background-agents", "queued-input", "provider-retry"],
)
def test_other_waits_ask_no_operator_and_outlast_the_approval_window(
    monkeypatch, tmp_path, edge, projection
):
    done = _claude_running(
        _tool("Task"),
        _tool("Task", output=True),
        _message("assistant", "Built"),
        status="idle",
    )
    result, effects = _run_step(
        monkeypatch,
        tmp_path,
        reattached=None,
        snapshots={0: _claude_running(_tool("Task"), **projection), 500: done},
        frames={**_repaints(5, 500), 2: _edge(**edge), 500: _edge("idle")},
    )
    assert result.metadata["normalizedStatus"] == "completed"
    assert effects[0][1] >= 560
    statuses = {
        event["normalizedStatus"]
        for event in _recorded_events(tmp_path, result, "normalizedEventStreamRef")
    }
    assert not statuses & {"awaiting_approval", "intervention_requested"}


@_ATTACHMENTS
@pytest.mark.parametrize("evidence", [None, "ended-response"])
def test_finished_idle_step_completes_after_one_quiet_period(
    monkeypatch, tmp_path, reattached, evidence
):
    frames = _frames(reattached)
    if evidence and reattached:
        reattached = {**reattached, "turnTerminalResponseIds": [RESPONSE_ID]}
    elif evidence:
        frames[0.75] = {"type": "response.completed", "response_id": RESPONSE_ID}
    result, effects = _run_step(
        monkeypatch,
        tmp_path,
        reattached=reattached,
        snapshots={0: _stale_idle(evidence)},
        frames=frames,
    )
    assert result.metadata["normalizedStatus"] == "completed"
    assert 60 <= effects[0][1] <= 65


@_ATTACHMENTS
def test_terminal_event_that_arrives_late_releases_a_held_turn(
    monkeypatch, tmp_path, reattached
):
    # The projection stays stale; only the stream says the response ended.
    result, effects = _run_step(
        monkeypatch,
        tmp_path,
        reattached=reattached,
        snapshots={0: _stale_idle("ended-response")},
        frames=_frames(
            reattached,
            t200={"type": "response.completed", "response_id": RESPONSE_ID},
        ),
    )
    assert result.metadata["normalizedStatus"] == "completed"
    assert 260 <= effects[0][1] <= 265


@_ATTACHMENTS
@pytest.mark.parametrize("held_from", [0, 50])
def test_stream_that_closes_behind_a_held_turn_keeps_the_turn(
    monkeypatch, tmp_path, reattached, held_from
):
    # The hold is found on the idle edge, on reattachment, or (from 50 seconds)
    # only by a periodic observation, because that idle edge was never delivered.
    working = _stale_idle()
    working.update(status="running", active_response_id=RESPONSE_ID)
    result, effects = _run_step(
        monkeypatch,
        tmp_path,
        reattached=reattached,
        snapshots={
            0: working,
            held_from: _stale_idle("active-response"),
            200: _stale_idle(),
        },
        frames=(
            {100: {"type": "session.heartbeat"}} if held_from else _frames(reattached)
        ),
        stream_ends=True,
    )
    assert result.metadata["normalizedStatus"] == "completed"
    assert effects[0][1] >= 260
    journal = asyncio.run(
        LocalOmnigentArtifactGateway(root=tmp_path).read_text(
            result.metadata["normalizedEventStreamRef"]
        )
    )
    closing = json.loads(journal.splitlines()[-1])
    assert closing["type"] == "session.final_snapshot"
    assert closing["normalizedStatus"] == "completed"


def _working():
    working = _stale_idle()
    working.update(status="running", active_response_id=RESPONSE_ID)
    return working


def _recorded_events(tmp_path, result, ref):
    journal = asyncio.run(
        LocalOmnigentArtifactGateway(root=tmp_path).read_text(result.metadata[ref])
    )
    return [json.loads(line) for line in journal.splitlines()]


def _assert_no_private_text(tmp_path, result):
    recorded = [path.read_text() for path in tmp_path.rglob("*") if path.is_file()]
    recorded.append(result.model_dump_json())
    assert len(recorded) > 1
    assert not [text for text in PRIVATE_TEXT if any(text in r for r in recorded)]


def _with_informational_frames(first, last):
    """Put every informational frame between two lifecycle frames."""

    middle = informational_frames()
    times = [1 + index for index in range(len(middle))]
    return {0.5: first, **dict(zip(times, middle, strict=True)), 100: last}


@_ATTACHMENTS
def test_informational_frames_leave_the_turn_to_settle_once(
    monkeypatch, tmp_path, reattached
):
    frames = _with_informational_frames(_edge("running"), _edge("idle"))
    result, effects = _run_step(
        monkeypatch,
        tmp_path,
        reattached=reattached,
        snapshots={0: _working(), 100: _terminal()},
        frames=frames,
    )
    assert result.metadata["normalizedStatus"] == "completed"
    assert result.failure_class is None
    # One capture, and only once the idle edge arrived.
    assert [name for name, _ in effects] == ["capture"]
    assert effects[0][1] >= 100

    raw = _recorded_events(tmp_path, result, "rawSseStreamRef")
    normalized = _recorded_events(tmp_path, result, "normalizedEventStreamRef")
    sent = [frame["type"] for _, frame in sorted(frames.items())]
    # ``postDispatchRawEventIndex`` points into the raw journal, so every frame
    # keeps its position there.
    assert [event["type"] for event in raw] == sent
    assert [
        (event["type"], event["normalizedStatus"])
        for event in normalized
        if event["normalizedStatus"] != "running"
    ] == [("session.status", "idle"), ("session.final_snapshot", "completed")]
    assert [
        event["background_task_count"]
        for event in raw
        if event["type"] == "session.background_tasks"
    ] == [1, 0]
    assert [
        event["entry"]["content"]["status"]
        for event in raw
        if event["type"] == "session.journal.appended"
    ] == ["done", "failed"]
    _assert_no_private_text(tmp_path, result)


@_ATTACHMENTS
def test_provider_failure_after_informational_frames_still_wins(
    monkeypatch, tmp_path, reattached
):
    failed = {**_working(), "status": "failed", "active_response_id": None}
    failed["last_task_error"] = {"code": "boom", "message": "The provider failed"}
    result, effects = _run_step(
        monkeypatch,
        tmp_path,
        reattached=reattached,
        snapshots={0: _working(), 100: failed},
        frames=_with_informational_frames(
            _edge("running"),
            _edge("failed", error={"code": "boom", "message": "The provider failed"}),
        ),
    )
    assert result.metadata["normalizedStatus"] == "failed"
    assert result.summary == "The provider failed"
    assert result.provider_error_code != "omnigent_contract_error"
    assert [name for name, _ in effects] == ["capture"]
    _assert_no_private_text(tmp_path, result)


@pytest.mark.parametrize(
    "last,reported",
    [
        (
            {"type": "session.future_mutation", "conversation_id": "session-1"},
            "Unsupported Omnigent event type: session.future_mutation",
        ),
        (
            {**side_chat_frame(), "answer": None},
            "Malformed Omnigent session.btw_sidechat event: answer",
        ),
    ],
    ids=["unsupported", "malformed"],
)
def test_contract_drift_after_informational_frames_still_fails(
    monkeypatch, tmp_path, last, reported
):
    result, _ = _run_step(
        monkeypatch,
        tmp_path,
        reattached=None,
        snapshots={0: _working()},
        frames=_with_informational_frames(_edge("running"), last),
    )
    assert result.metadata["normalizedStatus"] == "failed"
    assert result.provider_error_code == "omnigent_contract_error"
    assert reported in result.summary
    assert (
        _recorded_events(tmp_path, result, "rawSseStreamRef")[-1]["type"]
        == last["type"]
    )
    _assert_no_private_text(tmp_path, result)


def test_step_is_judged_by_the_snapshot_while_the_whole_transcript_is_saved(
    monkeypatch, tmp_path
):
    """Paged items have another shape, which the turn detector must never see."""

    latest = [_message("assistant", f"Note {index}") for index in range(98)]
    done = {**_terminal(), "items": _terminal()["items"]}
    done["items"][1:1] = latest
    assert len(done["items"]) == 100
    flat = [
        {**{k: v for k, v in item.items() if k != "data"}, **item["data"]}
        for item in [
            _message("user", "An earlier request"),
            _message("assistant", "An earlier answer", phase="final_answer"),
            *done["items"],
        ]
    ]

    result, effects = _run_step(
        monkeypatch,
        tmp_path,
        reattached=None,
        snapshots={0: done},
        frames=_frames(None),
        transcript=flat,
        parameters={"reportOutput": {"enabled": True}},
    )

    assert result.metadata["normalizedStatus"] == "completed"
    assert result.metadata["lastAssistantText"] == "Done"
    assert [name for name, _ in effects] == ["capture"]
    (saved,) = tmp_path.rglob("output.omnigent.snapshot.final.json")
    items = json.loads(saved.read_text())["items"]
    assert [item["id"] for item in items] == [item["id"] for item in flat]
