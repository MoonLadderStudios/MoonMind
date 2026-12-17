"""A workflow step cannot wait indefinitely on an approval nobody answers.

mm:7baa29a9-4ad1-4578-a0be-b27af4042b65-2026-11-19T07:09:16Z held a Codex
command-approval prompt for six hours while its session projected ``running``
with the prompt in ``pending_elicitations``. The step now ends after its stall
window with a typed failure that names the prompt; an operator answering in
Workflow Chat within that window keeps the step running.

mm:60ed24ce-899d-45df-b045-7355974a23be-2026-11-23T17:40:00Z then held a Claude
prompt for four hours: the TUI repainted about once a second behind it, and
Omnigent sends heartbeats only on an idle stream, so the step never re-read the
snapshot that carried the prompt.

A prompt that Omnigent does not mirror shows only in the terminal. ``blocked_on``
names it: on ``session.status`` edges, and on newer servers also in the snapshot.
"""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from moonmind.omnigent.bridge_artifacts import LocalOmnigentArtifactGateway
from moonmind.omnigent.execute import (
    OmnigentApprovalUnansweredError,
    OmnigentTurnUnrecoverableError,
    _approval_wait_timeout_seconds,
    _enqueue_stream_events,
    _MarkedTurnStartWatchdog,
    _NativePermissionPrompt,
    _stream_queue,
    run_omnigent_execution,
)
from moonmind.omnigent.harness_platform.failures import remediation_for
from moonmind.schemas.agent_runtime_models import (
    AgentExecutionRequest,
    ExecutionBudgetContext,
    resolve_execution_budget,
)
from moonmind.workflows.adapters.omnigent_client import OmnigentClientError

_STATE = {"boundarySource": "marker", "progress": True, "signature": ["work"]}


def _snapshot(*elicitations):
    return {
        "status": "running",
        "active_response_id": "resp-1",
        "pending_elicitations": list(elicitations),
    }


_PROMPT = {
    "elicitation_id": "elicit-1",
    "params": {
        "message": "Codex wants to run **/bin/sh -lc 'cat SKILL.md'**",
        "phase": "codex_command_approval",
    },
    "reason": "May I read the skill outside the unavailable shell sandbox?",
}


def _watchdog(loop, **kwargs):
    return _MarkedTurnStartWatchdog(
        loop=loop,
        timeout_seconds=300,
        approval_wait_timeout_seconds=900,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_unanswered_approval_ends_the_step_after_its_window():
    loop = asyncio.get_running_loop()
    watchdog = _watchdog(loop)
    start = loop.time()
    watchdog.observe(_snapshot(_PROMPT), _STATE, observation_started_at=start)
    watchdog.observe(_snapshot(_PROMPT), _STATE, observation_started_at=start + 899)

    with pytest.raises(OmnigentApprovalUnansweredError) as failure:
        watchdog.observe(_snapshot(_PROMPT), _STATE, observation_started_at=start + 901)

    message = str(failure.value)
    assert "Codex wants to run" in message
    assert "unavailable shell sandbox" in message
    assert failure.value.code == "OMNIGENT_APPROVAL_UNANSWERED"
    # The execution boundary finalizes typed unrecoverable turns as terminal
    # failures; retrying would only reach the same prompt again.
    assert isinstance(failure.value, OmnigentTurnUnrecoverableError)
    assert remediation_for(failure.value.code) == "do_not_retry"
    assert failure.value.terminal_diagnostics()["approvalWaitSeconds"] >= 900


@pytest.mark.asyncio
async def test_answered_approval_restarts_the_window():
    loop = asyncio.get_running_loop()
    watchdog = _watchdog(loop)
    start = loop.time()
    watchdog.observe(_snapshot(_PROMPT), _STATE, observation_started_at=start)
    watchdog.observe(_snapshot(), _STATE, observation_started_at=start + 600)
    watchdog.observe(_snapshot(_PROMPT), _STATE, observation_started_at=start + 700)

    watchdog.observe(_snapshot(_PROMPT), _STATE, observation_started_at=start + 1500)
    with pytest.raises(OmnigentApprovalUnansweredError):
        watchdog.observe(
            _snapshot(_PROMPT), _STATE, observation_started_at=start + 1601
        )


@pytest.mark.asyncio
async def test_a_new_prompt_after_an_answer_gets_its_own_window():
    # Codex can ask again right after an answer, before any snapshot shows
    # an empty prompt list; the operator who answered must not be penalized.
    loop = asyncio.get_running_loop()
    watchdog = _watchdog(loop)
    start = loop.time()
    second = {**_PROMPT, "elicitation_id": "elicit-2"}
    watchdog.observe(_snapshot(_PROMPT), _STATE, observation_started_at=start)
    watchdog.observe(_snapshot(second), _STATE, observation_started_at=start + 800)

    watchdog.observe(_snapshot(second), _STATE, observation_started_at=start + 1600)
    with pytest.raises(OmnigentApprovalUnansweredError):
        watchdog.observe(_snapshot(second), _STATE, observation_started_at=start + 1701)


@pytest.mark.asyncio
async def test_quiet_work_without_a_prompt_is_not_an_approval_wait():
    loop = asyncio.get_running_loop()
    watchdog = _watchdog(loop)
    start = loop.time()
    watchdog.observe(_snapshot(), _STATE, observation_started_at=start)
    watchdog.observe(_snapshot(), _STATE, observation_started_at=start + 5000)


@pytest.mark.asyncio
async def test_prompt_text_is_redacted_before_it_names_the_failure():
    loop = asyncio.get_running_loop()
    watchdog = _watchdog(loop)
    start = loop.time()
    prompt = {
        "elicitation_id": "elicit-1",
        "params": {"message": "Run **deploy --region eu password=hunter2hunter2**?"},
        "reason": "x" * 600,
    }
    watchdog.observe(_snapshot(prompt), _STATE, observation_started_at=start)
    with pytest.raises(OmnigentApprovalUnansweredError) as failure:
        watchdog.observe(_snapshot(prompt), _STATE, observation_started_at=start + 901)

    assert "deploy --region eu" in str(failure.value)
    assert "hunter2" not in str(failure.value)
    assert len(str(failure.value)) < 800


@pytest.mark.asyncio
async def test_a_prompt_before_any_item_is_not_a_turn_that_never_started():
    # The approval window outlasts the 300-second start budget; the prompt must
    # still name the failure, and answering it leaves the turn time to go on.
    loop = asyncio.get_running_loop()
    state = {**_STATE, "progress": False}
    waiting = {**_snapshot(_PROMPT), "active_response_id": None}
    answered = {**_snapshot(), "active_response_id": None}

    watchdog = _watchdog(loop)
    start = loop.time()
    for at in (0, 400, 899):
        watchdog.observe(waiting, state, observation_started_at=start + at)
    with pytest.raises(OmnigentApprovalUnansweredError):
        watchdog.observe(waiting, state, observation_started_at=start + 901)

    watchdog = _watchdog(loop)
    for at, snapshot in ((0, waiting), (400, waiting), (430, answered)):
        watchdog.observe(snapshot, state, observation_started_at=start + at)
    with pytest.raises(OmnigentTurnUnrecoverableError) as failure:
        watchdog.observe(answered, state, observation_started_at=start + 701)
    assert failure.value.code == "OMNIGENT_CURRENT_TURN_NOT_STARTED"


class _NativeSession:
    """Drive the watchdog as a step does, on a clock the test sets.

    Older servers report ``blocked_on`` only on status edges. ``snapshot_reason``
    stands for one that projects it, with every edge missed: the snapshot alone
    has to be enough.
    """

    def __init__(self, *, snapshot_reason=False, restored=None):
        self.now = 0.0
        self.reason = None
        self.snapshot_reason = snapshot_reason
        self.prompt = _NativePermissionPrompt()
        self.watchdog = _MarkedTurnStartWatchdog(
            loop=SimpleNamespace(time=lambda: self.now),
            timeout_seconds=300,
            approval_wait_timeout_seconds=900,
            native_prompt=self.prompt,
        )
        if restored is not None:
            self.watchdog.restore_approval_wait(restored)
            self.watchdog.restore_progress(restored)

    def edge(self, at, reason=None, *, status="running", session_id="session-1"):
        self.now = at
        if session_id == "session-1":
            self.reason = reason
        if self.snapshot_reason:
            return
        self.prompt.observe_event(
            {
                "type": "session.status",
                "conversation_id": session_id,
                "status": status,
                **({"blocked_on": reason} if reason else {}),
            },
            session_id="session-1",
            observed_at=at,
        )

    def observe(self, at, *elicitations, work="work", **fields):
        self.now = at
        snapshot = {
            "status": "running",
            "active_response_id": None,
            "pending_elicitations": list(elicitations),
            **({"blocked_on": self.reason} if self.snapshot_reason else {}),
            **fields,
        }
        self.watchdog.observe(
            snapshot,
            {**_STATE, "signature": [work], "unfinishedToolName": "Bash"},
            observation_started_at=at,
        )

    def unanswered(self, at, *elicitations, **fields):
        with pytest.raises(OmnigentApprovalUnansweredError) as failure:
            self.observe(at, *elicitations, **fields)
        return str(failure.value)


_DELIVERY = pytest.mark.parametrize(
    "snapshot_reason", [False, True], ids=["status-edge", "snapshot"]
)


@_DELIVERY
def test_native_prompt_ends_the_step_after_its_window(snapshot_reason):
    session = _NativeSession(snapshot_reason=snapshot_reason)
    session.observe(0)
    session.edge(10, "permission prompt")
    for at in (10, 300, 909):
        session.observe(at)
    message = session.unanswered(911)
    assert "permission prompt" in message
    assert "terminal" in message
    assert "Bash" in message


@_DELIVERY
def test_answering_a_native_prompt_restarts_the_window(snapshot_reason):
    session = _NativeSession(snapshot_reason=snapshot_reason)
    session.edge(0, "permission prompt")
    session.observe(0)
    session.edge(600)
    session.observe(610)
    session.observe(5000)

    session.edge(5010, "permission prompt")
    session.observe(5010)
    session.observe(5900)
    session.unanswered(5911)


def test_a_second_native_prompt_between_two_reads_gets_its_own_window():
    session = _NativeSession()
    session.edge(0, "permission prompt")
    session.observe(0)
    session.observe(790)
    session.edge(800)
    session.edge(801, "permission prompt")
    session.observe(820)
    session.observe(1700)
    session.unanswered(1702)


@_DELIVERY
def test_mirroring_a_native_prompt_does_not_restart_its_window(snapshot_reason):
    session = _NativeSession(snapshot_reason=snapshot_reason)
    session.edge(0, "permission prompt")
    session.observe(0)
    session.observe(600, _PROMPT)
    assert "Codex wants to run" in session.unanswered(901, _PROMPT)


@_DELIVERY
def test_answering_the_mirrored_card_outlives_a_late_terminal_edge(snapshot_reason):
    # The card is resolved in Workflow Chat a moment before the terminal says so.
    session = _NativeSession(snapshot_reason=snapshot_reason)
    session.edge(0, "permission prompt")
    session.observe(0, _PROMPT)
    session.observe(899, _PROMPT)
    session.observe(901)
    session.edge(902)
    session.observe(930)
    session.observe(5000)


@_DELIVERY
@pytest.mark.parametrize(
    "reason",
    [
        "Retrying (attempt 2): Overloaded",
        "dialog open",
        "input needed",
        "terminal prompt",
        "authentication",
        "permission reply failed for per_1",
    ],
)
def test_other_blocked_reasons_never_start_the_window(snapshot_reason, reason):
    session = _NativeSession(snapshot_reason=snapshot_reason)
    session.edge(0, reason)
    session.observe(0)
    session.observe(5000)
    # One that replaces a permission prompt also ends that prompt's window.
    session.edge(5010, "permission prompt")
    session.observe(5010)
    session.edge(5020, reason)
    session.observe(5030)
    session.observe(9000)


def test_background_agents_and_queued_input_never_start_the_window():
    session = _NativeSession()
    session.edge(0, status="waiting")
    agents = {"background_agents": [{"id": "agent-1", "type": "agent"}]}
    queued = {"pending_inputs": [{"pending_id": "p_1", "content": []}]}
    for at in (0, 5000):
        session.observe(at, **agents)
        session.observe(at, **queued)
    # A child session's prompt is its own.
    session.edge(5000, "permission prompt", session_id="child-1")
    session.observe(5000)
    session.observe(9000)


@_DELIVERY
@pytest.mark.parametrize("elicitations", [(), (_PROMPT,)], ids=["native", "structured"])
@pytest.mark.parametrize("source", ["heartbeat", "journal"])
def test_reattaching_keeps_the_original_window(snapshot_reason, elicitations, source):
    first = _NativeSession(snapshot_reason=snapshot_reason)
    if not elicitations:
        first.edge(0, "permission prompt")
    first.observe(0, *elicitations)
    first.observe(600, *elicitations)
    state = first.watchdog.heartbeat_fields()

    # The new attempt's clock starts over and its stream replays no status edge.
    second = _NativeSession(snapshot_reason=snapshot_reason)
    second.reason = first.reason
    if source == "heartbeat":
        second.watchdog.restore_approval_wait(state)
    else:
        second.watchdog.restore_progress_events(
            [{"metadata": {"reconciliation": state}}]
        )
    second.observe(0, *elicitations)
    second.observe(295, *elicitations)
    second.unanswered(305, *elicitations)


def test_reattaching_ignores_a_prompt_answered_before_the_attempt_ended():
    first = _NativeSession()
    first.edge(0, "permission prompt")
    first.observe(0)
    waiting = first.watchdog.heartbeat_fields()
    first.edge(600)
    first.observe(600)
    answered = first.watchdog.heartbeat_fields()

    second = _NativeSession()
    # The journal committed the answer after the last recorded heartbeat.
    second.watchdog.restore_progress_events(
        [{"metadata": {"reconciliation": state}} for state in (waiting, answered)]
    )
    second.watchdog.restore_approval_wait(waiting)
    second.observe(0)
    second.observe(5000)


@pytest.mark.parametrize(
    "later", [{"work": "more work"}, {"status": "idle"}], ids=["progress", "idle"]
)
def test_a_prompt_answered_while_nobody_listened_is_not_reported(later):
    # Reattachment can miss the edge that cleared the prompt. A transcript that
    # moved on, or a session no longer running, shows that somebody answered.
    first = _NativeSession()
    first.edge(0, "permission prompt")
    first.observe(0)
    second = _NativeSession(restored=first.watchdog.heartbeat_fields())
    second.observe(10, **later)
    second.observe(5000, **later)


def test_parallel_work_does_not_hide_a_prompt_on_a_connected_stream():
    session = _NativeSession()
    session.edge(0, "permission prompt")
    session.observe(0)
    session.observe(600, work="a parallel call finished")
    session.unanswered(901, work="another one finished")


def test_a_stale_idle_snapshot_does_not_clear_a_prompt_on_a_connected_stream():
    session = _NativeSession()
    session.edge(0, "permission prompt")
    session.observe(0, status="idle")
    assert session.watchdog.unsettled_work == "pending_permission_prompt"
    session.unanswered(901, status="idle")


@pytest.mark.asyncio
async def test_a_broken_stream_no_longer_vouches_for_a_prompt():
    class Client:
        async def stream_events(self, session_id):
            yield {
                "type": "session.status",
                "conversation_id": session_id,
                "status": "running",
                "blocked_on": "permission prompt",
            }
            try:
                raise httpx.ReadError("connection lost")
            except httpx.ReadError as exc:
                raise OmnigentClientError("stream read failed") from exc

    session = _NativeSession()
    posted = asyncio.Event()
    posted.set()
    diagnostics = []
    task = asyncio.create_task(
        _enqueue_stream_events(
            client=Client(),
            session_id="session-1",
            queue=_stream_queue(),
            message_posted=posted,
            observation_diagnostics=diagnostics,
            native_prompt=session.prompt,
        )
    )
    while not diagnostics:
        await asyncio.sleep(0)
    start = session.prompt.pending_since
    assert start is not None
    session.observe(start)
    session.observe(start + 600, work="the answered command's output")
    session.observe(start + 5000, work="the answered command's output")
    task.cancel()


def _execution_request(**updates):
    return AgentExecutionRequest(
        **{
            "agentKind": "external",
            "agentId": "omnigent",
            "correlationId": "mm:wf",
            "idempotencyKey": "mm:wf:node-1",
            **updates,
        }
    )


def test_approval_window_follows_the_admitted_step_budget():
    budget = resolve_execution_budget(
        timeout_policy={"timeout_seconds": 3600, "progress_stall_seconds": 420}
    )
    request = _execution_request(
        executionBudget=ExecutionBudgetContext(
            budget=budget,
            logicalStepId="node-1",
            attemptId="attempt-1",
            admittedAt=datetime.now(UTC),
        )
    )

    assert _approval_wait_timeout_seconds(request) == budget.progress_stall_seconds


def test_approval_window_without_an_admitted_budget_uses_the_resolved_default():
    request = _execution_request()
    default = resolve_execution_budget(agent_kind=request.agent_kind)

    assert _approval_wait_timeout_seconds(request) == default.progress_stall_seconds


@pytest.mark.asyncio
async def test_a_repainting_terminal_cannot_hide_an_unanswered_prompt(
    monkeypatch, tmp_path
):
    marker = (
        "MoonMind-Omnigent-Run:\n"
        "  correlationId: corr-busy-prompt\n"
        "  idempotencyKey: idem-busy-prompt"
    )
    prompt = {
        "elicitation_id": "elicit-claude-1",
        "params": {
            "message": "Claude wants to call **Bash**",
            "phase": "pre_tool_use",
            "permission_mode": "bypassPermissions",
        },
    }
    waiting = {
        "status": "running",
        "active_response_id": "resp-1",
        "pending_elicitations": [prompt],
        "items": [
            {"id": "prior-item", "type": "message"},
            {
                "id": "marked-user",
                "type": "message",
                "status": "completed",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": marker}],
                },
            },
            {
                "id": "call-1",
                "type": "function_call",
                "status": "completed",
                "data": {"call_id": "call-1"},
            },
        ],
    }

    class FakeClient:
        def __init__(self, **_: object) -> None:
            self.posted = asyncio.Event()

        async def list_agents(self):
            return {"items": [{"id": "agent-1", "name": "claude-native-ui"}]}

        async def create_session(self, payload):
            return {"id": "session-1"}

        async def post_event(self, session_id, payload):
            self.posted.set()
            return {"pending_id": "pending-1"}

        async def stream_events(self, session_id):
            await self.posted.wait()
            while True:
                # Frames arrive far faster than the idle tick, and Omnigent
                # sends no heartbeat while they do.
                yield {"type": "session.terminal.activity"}
                await asyncio.sleep(0.002)

        async def get_session(self, session_id, **_):
            if not self.posted.is_set():
                return {
                    "status": "idle",
                    "active_response_id": None,
                    "items": [{"id": "prior-item", "type": "message"}],
                }
            return waiting

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)
    monkeypatch.setattr(
        "moonmind.omnigent.execute._TERMINAL_RECONCILIATION_INTERVAL_SECONDS", 0.2
    )
    monkeypatch.setattr(
        "moonmind.omnigent.execute._approval_wait_timeout_seconds", lambda _: 0.5
    )

    execution = run_omnigent_execution(
        _execution_request(
            correlationId="corr-busy-prompt",
            idempotencyKey="idem-busy-prompt",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "claude-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "do the work"},
                },
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
    )
    # Before the fix this waited until the step's execution deadline.
    result = await asyncio.wait_for(execution, timeout=10)

    assert result.provider_error_code == "OMNIGENT_APPROVAL_UNANSWERED"
    assert "Claude wants to call **Bash**" in result.summary
