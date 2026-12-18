"""Unit coverage for Omnigent bridge event normalization (MM-1157)."""

from __future__ import annotations

import json

import pytest

from moonmind.omnigent.bridge_artifacts import OmnigentContractError
from moonmind.omnigent.bridge_events import (
    BRIDGE_EVENT_SCHEMA_VERSION,
    bounded_deduplication_key,
    build_omnigent_bridge_event,
    normalize_omnigent_observation,
    retained_omnigent_event,
)
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from tests.helpers.omnigent_informational_frames import (
    PRIVATE_TEXT,
    background_tasks_frame,
    informational_frames,
    journal_frame,
    side_chat_frame,
    title_frame,
)


def _request() -> AgentExecutionRequest:
    return AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        executionProfileRef="profile:test",
        correlationId="corr-1",
        idempotencyKey="idem-1",
    )


def test_bounded_deduplication_key_hashes_the_full_identity() -> None:
    shared_prefix = "provider:" + "event-segment:" * 20
    first = bounded_deduplication_key(f"{shared_prefix}attempt:1")
    second = bounded_deduplication_key(f"{shared_prefix}attempt:2")

    assert len(first) == 128
    assert len(second) == 128
    assert first != second
    assert bounded_deduplication_key("provider:short") == "provider:short"


def test_build_omnigent_bridge_event_emits_v1_shape() -> None:
    result = build_omnigent_bridge_event(
        payload={
            "type": "response.delta",
            "timestamp": "2026-07-08T12:00:00Z",
            "data": {"text": "Editing auth callback"},
            "outputRefs": ["artifact://omnigent/corr-1/output.txt"],
        },
        sequence=42,
        request=_request(),
        omnigent_session_id="sess-1",
        bridge_session_id="brs-1",
    )

    event = result.event
    assert result.diagnostic is None
    assert event["schemaVersion"] == BRIDGE_EVENT_SCHEMA_VERSION
    assert event["sequence"] == 42
    assert event["bridgeSessionId"] == "brs-1"
    assert event["omnigentSessionId"] == "sess-1"
    assert event["moonmindWorkflowId"] == "corr-1"
    assert event["moonmindAgentRunId"] == "corr-1"
    assert event["direction"] == "host_to_moonmind"
    assert event["type"] == "response.delta"
    assert event["eventType"] == "response.delta"
    assert event["normalizedStatus"] == "running"
    assert event["data"] == {"text": "Editing auth callback"}
    assert event["artifactRefs"] == {
        "outputRefs": ["artifact://omnigent/corr-1/output.txt"]
    }
    assert event["metadata"]["moonmind"] == {
        "workflowChatVisible": True,
        "source": "omnigent_stream",
    }
    assert event["textPreview"] == "Editing auth callback"
    assert event["artifactRef"] == "artifact://omnigent/corr-1/output.txt"


def _native_frame(payload: dict) -> dict | None:
    event = build_omnigent_bridge_event(
        payload=payload,
        sequence=1,
        request=_request(),
        omnigent_session_id="sess-1",
        bridge_session_id="brs-1",
    ).event
    return event["metadata"].get("nativeFrame")


def test_native_frames_keep_what_the_native_client_reads() -> None:
    assert _native_frame(
        {"type": "response.output_text.delta", "sequence_number": 7, "delta": "  a\n"}
    ) == {"delta": "  a\n"}
    assert _native_frame(
        {"type": "session.status", "conversation_id": "sess-1", "status": "idle"}
    ) == {"conversation_id": "sess-1", "status": "idle"}
    consumed = {"item_id": "item-1", "type": "message", "data": {"role": "user"}}
    assert _native_frame({"type": "session.input.consumed", "data": consumed}) == {
        "data": consumed
    }
    # MoonMind's own observations and frames the client does not read.
    assert _native_frame({"type": "session.status", "status": "running"}) is None
    assert _native_frame({"type": "response.delta", "data": {"text": "x"}}) is None


def test_native_frames_are_redacted_and_bounded() -> None:
    secret = _native_frame(
        {"type": "response.output_text.delta", "delta": "key sk-proj-0123456789abc"}
    )
    assert "sk-proj-0123456789abc" not in secret["delta"]

    huge = "x" * (300 * 1024)
    assert _native_frame({"type": "response.output_text.delta", "delta": huge}) is None
    completed = _native_frame(
        {
            "type": "response.completed",
            "response": {"id": "resp-1", "status": "completed", "output": [huge]},
        }
    )
    # The client rereads the turn's items when it ends.
    assert completed == {"response": {"id": "resp-1", "status": "completed"}}


def test_informational_native_frames_keep_only_retained_evidence() -> None:
    background = _native_frame(background_tasks_frame(1))
    assert background == {"conversation_id": "session-1", "background_task_count": 1}
    status = {**background_tasks_frame(1), "type": "session.status", "status": "idle"}
    assert _native_frame(status) == {
        "conversation_id": "session-1",
        "status": "idle",
        "background_task_count": 1,
    }
    assert _native_frame(side_chat_frame()) is None
    assert _native_frame(journal_frame("done")) is None


@pytest.mark.parametrize(
    "event_type",
    [
        "response.unexpected",
        "session.future_mutation",
        # Neighbours of the accepted informational types are not accepted.
        "session.background_tasks.killed",
        "session.title.locked",
        "session.btw_sidechat.committed",
        "session.journal",
        "session.journal.rewritten",
    ],
)
def test_execution_critical_drift_fails_closed(event_type) -> None:
    with pytest.raises(OmnigentContractError, match="Unsupported Omnigent event type"):
        normalize_omnigent_observation({"type": event_type})


@pytest.mark.parametrize("frame", informational_frames())
def test_informational_frames_say_nothing_about_the_turn(frame) -> None:
    assert normalize_omnigent_observation(frame) is None
    # Not even through a field that would be a turn status on another event.
    assert normalize_omnigent_observation({**frame, "status": "failed"}) is None

    result = build_omnigent_bridge_event(
        payload=frame,
        sequence=4,
        request=_request(),
        omnigent_session_id="session-1",
    )

    assert result.diagnostic is None
    assert result.event["eventType"] == frame["type"]
    assert result.event["normalizedStatus"] == "running"
    assert "textPreview" not in result.event
    recorded = json.dumps([result.event, retained_omnigent_event(frame)])
    assert not [text for text in PRIVATE_TEXT if text in recorded]


def test_retained_informational_evidence_keeps_what_explains_the_frame() -> None:
    assert retained_omnigent_event(background_tasks_frame(1)) == {
        "type": "session.background_tasks",
        "conversation_id": "session-1",
        "background_task_count": 1,
    }
    assert retained_omnigent_event({**title_frame(), "title": "t" * 5000}) == {
        "type": "session.title",
        "conversation_id": "session-1",
        "title": "t" * 500,
    }
    assert retained_omnigent_event(side_chat_frame()) == {
        "type": "session.btw_sidechat",
        "conversation_id": "session-1",
        "question": "[REDACTED]",
        "answer": "[REDACTED]",
        "truncated": False,
    }
    # The task's own status stays nested in the entry it belongs to.
    assert retained_omnigent_event(journal_frame("done")) == {
        "type": "session.journal.appended",
        "conversation_id": "session-1",
        "entry": {
            "id": "0f9a6f1c2b7d4e55a1c3d5e7f9b1a3c5",
            "position": 3,
            "created_at": 1797500000,
            "step": "deploy",
            "kind": "status",
            "content": {"status": "done"},
        },
    }


@pytest.mark.parametrize("frame", informational_frames())
def test_text_added_to_an_informational_frame_is_not_recorded(frame) -> None:
    added = {
        **frame,
        "text": PRIVATE_TEXT[0],
        "data": {"message": PRIVATE_TEXT[1], "outputRef": PRIVATE_TEXT[2]},
    }
    event = build_omnigent_bridge_event(
        payload=added,
        sequence=1,
        request=_request(),
        omnigent_session_id="session-1",
    ).event
    recorded = json.dumps([event, retained_omnigent_event(added)])
    assert not [text for text in PRIVATE_TEXT if text in recorded]


def test_retained_evidence_leaves_other_events_alone() -> None:
    frame = {"type": "response.output_text.delta", "delta": "x", "extra": {"a": 1}}
    assert retained_omnigent_event(frame) == frame


@pytest.mark.parametrize("kind", ["note", "plan", "a_kind_added_later"])
def test_journal_entries_without_a_status_are_informational_too(kind) -> None:
    frame = journal_frame("done")
    frame["entry"].update(kind=kind, content={"body": PRIVATE_TEXT[0]}, step=None)
    assert normalize_omnigent_observation(frame) is None
    assert retained_omnigent_event(frame)["entry"]["content"] == {}


def test_only_side_chat_is_hidden_from_workflow_chat() -> None:
    visible = {
        frame["type"]: build_omnigent_bridge_event(
            payload=frame,
            sequence=1,
            request=_request(),
            omnigent_session_id="session-1",
        ).event["metadata"]["moonmind"]["workflowChatVisible"]
        for frame in informational_frames()
    }
    assert visible == {
        "session.background_tasks": True,
        "session.title": True,
        "session.btw_sidechat": False,
        "session.journal.appended": True,
    }


def _without(frame, *path):
    *parents, field = path
    target = frame
    for parent in parents:
        target = target[parent]
    del target[field]
    return frame


@pytest.mark.parametrize(
    "frame,named",
    [
        (_without(background_tasks_frame(1), "background_task_count"), "_count"),
        ({**background_tasks_frame(0), "background_task_count": -1}, "_count"),
        ({**background_tasks_frame(0), "background_task_count": "1"}, "_count"),
        ({**background_tasks_frame(0), "background_task_count": True}, "_count"),
        ({**background_tasks_frame(0), "background_tasks": ["sh"]}, "_tasks.0"),
        (_without(title_frame(), "title"), "title"),
        ({**title_frame(), "title": None}, "title"),
        (_without(title_frame(), "conversation_id"), "conversation_id"),
        (_without(side_chat_frame(), "answer"), "answer"),
        ({**side_chat_frame(), "question": [PRIVATE_TEXT[0]]}, "question"),
        (
            {
                "type": "session.btw_sidechat",
                "conversation_id": "session-1",
                "data": {"question": PRIVATE_TEXT[0], "text": PRIVATE_TEXT[1]},
            },
            "question",
        ),
        (_without(journal_frame("done"), "entry"), "entry"),
        ({**journal_frame("done"), "entry": PRIVATE_TEXT[3]}, "entry"),
        (_without(journal_frame("done"), "entry", "id"), "entry.id"),
        (_without(journal_frame("done"), "entry", "content"), "entry.content"),
    ],
)
def test_malformed_informational_frames_fail_closed_without_content(
    frame, named
) -> None:
    for normalize in (
        normalize_omnigent_observation,
        lambda payload: build_omnigent_bridge_event(
            payload=payload,
            sequence=1,
            request=_request(),
            omnigent_session_id="session-1",
        ),
    ):
        with pytest.raises(OmnigentContractError) as caught:
            normalize(frame)
        message = str(caught.value)
        assert message.startswith(f"Malformed Omnigent {frame['type']} event: ")
        assert named in message
        assert not [text for text in PRIVATE_TEXT if text in message]
        # A chained validation error would quote the payload in tracebacks.
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None
    assert retained_omnigent_event(frame) == {"type": frame["type"]}


@pytest.mark.parametrize(
    "payload",
    (
        {"type": "session.collaboration_mode", "conversation_id": "c", "mode": "plan"},
        # claude-native counterpart: the Claude forwarder reports the pane's
        # permission mode, a transient UI state that never changes run status.
        {
            "type": "session.permission_mode",
            "conversation_id": "c",
            "permission_mode": "auto",
        },
    ),
)
def test_native_session_mode_updates_are_non_terminal_state(payload) -> None:
    assert normalize_omnigent_observation(payload) is None


def test_session_created_normalizes_without_explicit_status() -> None:
    assert normalize_omnigent_observation({"type": "session.created"}) == "created"


def test_stock_session_heartbeat_normalizes_as_running_liveness() -> None:
    result = build_omnigent_bridge_event(
        payload={
            "type": "session.heartbeat",
            "server_time": "2026-08-05T19:37:00Z",
        },
        sequence=1,
        request=_request(),
        omnigent_session_id="sess-1",
    )

    assert result.event["eventType"] == "session.heartbeat"
    assert result.event["normalizedStatus"] == "running"
    assert result.diagnostic is None


def test_resume_gap_is_a_durable_non_terminal_diagnostic() -> None:
    result = build_omnigent_bridge_event(
        payload={
            "type": "stream.resume_gap",
            "status": "running",
            "metadata": {"reason": "upstream_replay_unavailable"},
        },
        sequence=8,
        request=_request(),
        omnigent_session_id="sess-1",
    )

    assert result.event["eventType"] == "stream.resume_gap"
    assert result.event["normalizedStatus"] == "running"
    assert result.diagnostic is None


def test_optional_resource_drift_degrades_with_diagnostic() -> None:
    result = build_omnigent_bridge_event(
        payload={"type": "resource.future_file", "status": "not-a-status"},
        sequence=3,
        request=_request(),
        omnigent_session_id="sess-1",
    )

    assert result.event["normalizedStatus"] == "running"
    assert result.diagnostic == {
        "code": "omnigent_optional_resource_contract_drift",
        "eventType": "resource.future_file",
        "message": "Unsupported Omnigent event type: resource.future_file",
        "sequence": 3,
        "severity": "degraded",
    }
    assert (
        result.event["metadata"]["moonmind"]["contractDrift"]
        == result.diagnostic
    )


def test_direct_codex_and_omnigent_shared_fixtures_emit_same_event_classes() -> None:
    shared_behaviors = (
        ("session startup", "session.started"),
        ("user input", "session.input.user_message"),
        ("assistant output", "response.output"),
        ("tool completion", "session.item.tool.completed"),
        ("approval request", "session.item.approval.requested"),
        ("terminal completion", "response.completed"),
    )

    direct_classes = {
        build_omnigent_bridge_event(
            payload={"type": event_type, "status": "running"},
            sequence=index,
            request=_request(),
            omnigent_session_id="direct-session",
        ).event["eventType"]
        for index, (_behavior, event_type) in enumerate(shared_behaviors, start=1)
    }
    omnigent_classes = {
        build_omnigent_bridge_event(
            payload={"type": event_type, "status": "running"},
            sequence=index,
            request=_request(),
            omnigent_session_id="omnigent-session",
        ).event["eventType"]
        for index, (_behavior, event_type) in enumerate(shared_behaviors, start=1)
    }

    assert direct_classes == omnigent_classes == {
        event_type for _behavior, event_type in shared_behaviors
    }


@pytest.mark.parametrize(
    ("payload", "recorded"),
    [
        (
            {"type": "response.elicitation_request", "elicitation_id": "elicit-1"},
            {"elicitationId": "elicit-1"},
        ),
        (
            {
                "type": "response.elicitation_resolved",
                "elicitation_id": "elicit-1",
                "action": "decline",
            },
            {"elicitationId": "elicit-1", "action": "decline"},
        ),
        (
            {
                "type": "response.elicitation_resolved",
                "elicitation_id": "elicit-2",
                "reason": "unanswered",
            },
            {"elicitationId": "elicit-2", "reason": "unanswered"},
        ),
        (
            {"type": "response.elicitation_resolved", "elicitation_id": "elicit-3"},
            {"elicitationId": "elicit-3"},
        ),
        (
            # Only Omnigent's verdict vocabulary is kept.
            {
                "type": "response.elicitation_resolved",
                "elicitation_id": "elicit-4",
                "action": "approve everything",
                "reason": "operator said so",
            },
            {"elicitationId": "elicit-4"},
        ),
    ],
)
def test_approval_events_record_their_identity_and_verdict(payload, recorded) -> None:
    # No native frame is kept for approvals, so the index row needs the verdict.
    event = build_omnigent_bridge_event(
        payload=payload,
        sequence=1,
        request=_request(),
        omnigent_session_id="sess-1",
    ).event

    assert event["metadata"]["elicitation"] == recorded


def test_other_events_record_no_approval_evidence() -> None:
    event = build_omnigent_bridge_event(
        payload={"type": "response.output_text.delta", "delta": "hi"},
        sequence=1,
        request=_request(),
        omnigent_session_id="sess-1",
    ).event

    assert "elicitation" not in event["metadata"]
