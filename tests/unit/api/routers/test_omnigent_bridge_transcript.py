"""Bridge log transcript kinds, from raw Omnigent events to the log panel.

Representative raw events are normalized and indexed by the real store, then
read through the HTTP events page and the live SSE stream. Both deliveries must
match ``tests/fixtures/omnigent/bridge_transcript_delivery.json``, which the
Workflow Detail test replays through the page and the live stream
(``frontend/src/entrypoints/workflow-detail-bridge-transcript.test.tsx``).
Regenerate it with UPDATE_BRIDGE_TRANSCRIPT_FIXTURE=1.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.api.routers.omnigent_bridge import (
    OMNIGENT_BRIDGE_MOUNT_PATH,
    _bridge_event_payload,
    _get_bridge_store,
    _get_execution_service,
    _require_bridge_enabled,
    router,
)
from api_service.auth_providers import get_instance_access
from api_service.db.base import get_async_session
from api_service.db.models import Base
from moonmind.omnigent.bridge_events import build_omnigent_bridge_event
from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from moonmind.security.operator_admission import OperatorAdmission

FIXTURE = (
    Path(__file__).parents[3] / "fixtures/omnigent/bridge_transcript_delivery.json"
)
FIXTURE_BRIDGE_SESSION_ID = "brs-transcript"
FIXTURE_TIMESTAMP = "2026-12-18T00:00:00+00:00"
FAKE_KEY = "sk-ant-api03-not-a-real-secret"
LONG_ANSWER = "".join(
    f"Line {number:02d} of an answer longer than the index preview.\n"
    for number in range(12)
)
# Larger than the native frame the index keeps, so only the preview remains.
OVERSIZED_FRAGMENT = "y" * (300 * 1024)
PREDATES_VERDICTS = "Approval resolved. This record predates verdict capture."


def _item(**item: Any) -> dict[str, Any]:
    return {"type": "response.output_item.done", "item": item}


def _tool_output(call_id: str, delta: str) -> dict[str, Any]:
    return {
        "type": "response.function_call_output.delta",
        "call_id": call_id,
        "delta": delta,
    }


def _text(delta: str) -> dict[str, Any]:
    return {"type": "response.output_text.delta", "delta": delta}


def _request(elicitation_id: str) -> dict[str, Any]:
    return {
        "type": "response.elicitation_request",
        "elicitation_id": elicitation_id,
        "params": {"message": "Allow Bash to run pytest?"},
    }


def _resolved(elicitation_id: str, **verdict: str) -> dict[str, Any]:
    return {
        "type": "response.elicitation_resolved",
        "elicitation_id": elicitation_id,
        **verdict,
    }


# (raw provider event, recorded before native frames and verdicts were kept,
# the projection fields the log panel must receive)
JOURNEY: list[tuple[dict[str, Any], bool, dict[str, Any]]] = [
    (
        _text("  Earlier answer  "),
        True,
        {
            "kind": "assistant_message_delta",
            "text": "Earlier answer",
            "lossyPreview": True,
        },
    ),
    (
        _tool_output("call_0", "earlier output\n"),
        True,
        {
            "kind": "tool_call_output_delta",
            "text": "earlier output",
            "lossyPreview": True,
        },
    ),
    (
        _item(
            id="msg-0",
            type="message",
            role="assistant",
            content=[{"type": "output_text", "text": "  Earlier answer  "}],
        ),
        True,
        {"kind": "output_item_done", "text": "Output item completed."},
    ),
    (
        _resolved("elicit-0", action="accept"),
        True,
        {"kind": "approval_resolved", "text": PREDATES_VERDICTS, "status": "resolved"},
    ),
    (
        {"type": "response.completed", "response": {"id": "r0", "status": "completed"}},
        True,
        {"kind": "response_completed"},
    ),
    (
        {
            "type": "session.input.consumed",
            "data": {
                "item_id": "item-user-1",
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Run the tests.\n"}],
                },
            },
        },
        False,
        {"kind": "user_message_submitted", "text": "Run the tests.\n"},
    ),
    (
        {"type": "session.status", "conversation_id": "conv-1", "status": "running"},
        False,
        {"kind": "session_status"},
    ),
    (
        {
            "type": "session.codex_approval_mode",
            "conversation_id": "conv-1",
            "mode": "never",
        },
        False,
        {"kind": "session_codex_approval_mode"},
    ),
    (
        {"type": "response.reasoning.started"},
        False,
        {"kind": "reasoning_started", "text": "Reasoning started."},
    ),
    (
        {"type": "response.reasoning_summary_text.delta", "delta": "SUMMARY"},
        False,
        {"kind": "reasoning_summary_delta", "text": "SUMMARY"},
    ),
    (_text("Hello"), False, {"kind": "assistant_message_delta", "text": "Hello"}),
    (_text(" world"), False, {"kind": "assistant_message_delta", "text": " world"}),
    (_text(""), False, {"kind": "assistant_message_delta", "text": ""}),
    (_text("  "), False, {"kind": "assistant_message_delta", "text": "  "}),
    (
        _text("\nline two\n"),
        False,
        {"kind": "assistant_message_delta", "text": "\nline two\n"},
    ),
    (
        _item(
            id="msg-1",
            type="message",
            role="assistant",
            status="completed",
            content=[{"type": "output_text", "text": "Hello world  \nline two\n"}],
            model="agent",
        ),
        False,
        {"kind": "assistant_message", "text": "Hello world  \nline two\n"},
    ),
    (
        _item(
            id="fc-1",
            type="function_call",
            status="completed",
            name="Bash",
            arguments='{"command": "pytest"}',
            call_id="call_1",
            model="agent",
        ),
        False,
        {
            "kind": "tool_call_started",
            "text": "Bash",
            "callId": "call_1",
            "toolName": "Bash",
        },
    ),
    (
        _item(
            id="fc-2",
            type="function_call",
            status="completed",
            name="Read",
            arguments='{"path": "README.md"}',
            call_id="call_2",
            model="agent",
        ),
        False,
        {
            "kind": "tool_call_started",
            "text": "Read",
            "callId": "call_2",
            "toolName": "Read",
        },
    ),
    (
        _tool_output("call_1", "TOOL\n"),
        False,
        {"kind": "tool_call_output_delta", "text": "TOOL\n", "callId": "call_1"},
    ),
    (
        _tool_output("call_2", "README"),
        False,
        {"kind": "tool_call_output_delta", "text": "README", "callId": "call_2"},
    ),
    (
        _tool_output("call_1", "TOOL\n"),
        False,
        {"kind": "tool_call_output_delta", "text": "TOOL\n", "callId": "call_1"},
    ),
    (
        _tool_output("call_1", f"key {FAKE_KEY}\n"),
        False,
        {"kind": "tool_call_output_delta", "callId": "call_1"},
    ),
    (
        _item(
            id="fco-2", type="function_call_output", call_id="call_2", output="README"
        ),
        False,
        {"kind": "tool_call_completed", "text": "README", "callId": "call_2"},
    ),
    (
        _item(
            id="fco-1",
            type="function_call_output",
            call_id="call_1",
            output=f"TOOL\nTOOL\nkey {FAKE_KEY}\n",
        ),
        False,
        {"kind": "tool_call_completed", "callId": "call_1"},
    ),
    (
        _item(
            id="rs-1",
            type="reasoning",
            summary=[{"type": "summary_text", "text": "SUMMARY"}],
            model="agent",
        ),
        False,
        {"kind": "reasoning", "text": "SUMMARY"},
    ),
    (
        _item(id="cmp-1", type="compaction"),
        False,
        {"kind": "output_item_done", "itemType": "compaction"},
    ),
    (
        _request("elicit-1"),
        False,
        {
            "kind": "approval_requested",
            "text": "Approval requested.",
            "elicitationId": "elicit-1",
        },
    ),
    (
        _resolved("elicit-1", action="accept"),
        False,
        {
            "kind": "approval_granted",
            "text": "Approval granted.",
            "status": "granted",
            "verdict": "accept",
            "elicitationId": "elicit-1",
        },
    ),
    (
        _resolved("elicit-2", action="decline"),
        False,
        {
            "kind": "approval_denied",
            "text": "Approval denied.",
            "status": "denied",
            "verdict": "decline",
        },
    ),
    (
        _resolved("elicit-3", action="cancel"),
        False,
        {
            "kind": "approval_denied",
            "text": "Approval denied: the prompt was dismissed.",
            "status": "denied",
            "verdict": "cancel",
        },
    ),
    (
        _resolved("elicit-4", reason="unanswered"),
        False,
        {
            "kind": "approval_unanswered",
            "text": "Approval unanswered: the prompt ended before anyone answered.",
            "status": "unanswered",
        },
    ),
    (
        _resolved("elicit-5"),
        False,
        {
            "kind": "approval_resolved",
            "text": "Approval resolved without a recorded verdict.",
            "status": "resolved",
        },
    ),
    (
        _text(LONG_ANSWER),
        False,
        {"kind": "assistant_message_delta", "text": LONG_ANSWER},
    ),
    (
        _text(OVERSIZED_FRAGMENT),
        False,
        {
            "kind": "assistant_message_delta",
            "text": "y" * 500,
            "lossyPreview": True,
        },
    ),
    (
        {"type": "response.completed", "response": {"id": "r1", "status": "completed"}},
        False,
        {"kind": "response_completed"},
    ),
]
PROJECTION_METADATA_KEYS = (
    "callId",
    "toolName",
    "elicitationId",
    "verdict",
    "status",
    "lossyPreview",
    "itemType",
)


@pytest_asyncio.fixture()
async def store(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/bridge.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield OmnigentBridgeSessionStore(session_maker)
    await engine.dispose()


async def _index_journey(store: OmnigentBridgeSessionStore) -> str:
    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="mm:wf-transcript",
        idempotencyKey="transcript-1",
    )
    row = await store.get_or_create(
        request=request,
        endpoint_ref="omnigent",
        agent_id="omnigent",
        agent_name="Omnigent",
        target_metadata={},
    )
    events = []
    for sequence, (raw, legacy, _expected) in enumerate(JOURNEY, start=1):
        event = build_omnigent_bridge_event(
            payload=raw,
            sequence=sequence,
            request=request,
            omnigent_session_id="sess-transcript",
            bridge_session_id=row.bridge_session_id,
        ).event
        if legacy:
            event["metadata"].pop("nativeFrame", None)
            event["metadata"].pop("elicitation", None)
        events.append(event)
    await store.append_events(row.bridge_session_id, events)
    await store.mark_terminal(
        request.idempotency_key,
        status="completed",
        terminal_refs={"summary": "Transcript journey completed."},
    )
    return row.bridge_session_id


def _app(store: OmnigentBridgeSessionStore) -> FastAPI:
    app = FastAPI()
    app.include_router(router, prefix=OMNIGENT_BRIDGE_MOUNT_PATH)

    def admitted(request: Request) -> OperatorAdmission:
        request.state.operator_admitted_at = monotonic()
        return OperatorAdmission(via="loopback")

    async def describe_execution(workflow_id: str):
        return SimpleNamespace(owner_id=uuid4())

    async def request_session():
        yield SimpleNamespace(close=_noop)

    app.dependency_overrides[get_instance_access] = admitted
    app.dependency_overrides[_get_execution_service] = lambda: SimpleNamespace(
        describe_execution=describe_execution
    )
    app.dependency_overrides[_require_bridge_enabled] = lambda: SimpleNamespace(
        enabled=True
    )
    app.dependency_overrides[_get_bridge_store] = lambda: store
    app.dependency_overrides[get_async_session] = request_session
    return app


async def _noop() -> None:
    return None


def _stream_events(body: str) -> tuple[list[dict[str, Any]], list[str]]:
    events: list[dict[str, Any]] = []
    names: list[str] = []
    for frame in body.split("\n\n"):
        fields = dict(
            line.split(": ", 1) for line in frame.splitlines() if ": " in line
        )
        if "event" not in fields:
            continue
        names.append(fields["event"])
        if fields["event"] == "bridge_event":
            events.append(json.loads(fields["data"]))
    return events, names


async def _deliveries(store: OmnigentBridgeSessionStore, bridge_session_id: str):
    base = f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/{bridge_session_id}"
    async with AsyncClient(
        transport=ASGITransport(app=_app(store)), base_url="http://testserver"
    ) as client:
        page = await client.get(f"{base}/events", params={"limit": 500})
        stream = await client.get(f"{base}/stream")
    assert page.status_code == 200, page.text
    assert stream.status_code == 200, stream.text
    return page.json()["items"], _stream_events(stream.text)


def _fixture_payload(item: dict[str, Any], bridge_session_id: str) -> dict[str, Any]:
    """Replace the identities a fresh index assigns with stable ones."""

    serialized = json.dumps(item).replace(bridge_session_id, FIXTURE_BRIDGE_SESSION_ID)
    payload = json.loads(serialized)
    payload["id"] = f"evt-{payload['sequence']}"
    payload["timestamp"] = FIXTURE_TIMESTAMP
    return payload


@pytest.mark.asyncio
async def test_transcript_reaches_the_page_and_the_stream_unchanged(store) -> None:
    bridge_session_id = await _index_journey(store)

    page, (streamed, stream_frames) = await _deliveries(store, bridge_session_id)

    # Replay and live delivery carry the same projection of every event.
    assert streamed == page
    assert stream_frames[-1] == "terminal"
    assert [item["sequence"] for item in page] == list(range(1, len(JOURNEY) + 1))
    for item, (_raw, _legacy, expected) in zip(page, JOURNEY, strict=True):
        projected = {"kind": item["kind"], "text": item["text"]} | {
            key: item["metadata"][key]
            for key in PROJECTION_METADATA_KEYS
            if key in item["metadata"]
        }
        assert {key: projected.get(key) for key in expected} == expected, item[
            "sequence"
        ]

    serialized = json.dumps(page)
    assert FAKE_KEY not in serialized
    assert "nativeFrame" not in serialized
    assert "[REDACTED]" in "".join(
        item["text"] for item in page if item["metadata"].get("callId") == "call_1"
    )
    answer = "".join(
        item["text"] for item in page if item["kind"].startswith("assistant_message")
    )
    for other_output in ("TOOL", "README", "SUMMARY", "Bash", "Reasoning"):
        assert other_output not in answer

    delivered = [_fixture_payload(item, bridge_session_id) for item in page]
    if os.environ.get("UPDATE_BRIDGE_TRANSCRIPT_FIXTURE") == "1":
        FIXTURE.write_text(json.dumps({"items": delivered}, indent=2) + "\n")
    assert delivered == json.loads(FIXTURE.read_text())["items"]


@pytest.mark.parametrize(
    ("event_type", "kind"),
    [
        # A suffix or a word in the name never decides what an event is.
        (
            "response.function_call_arguments.delta",
            "response_function_call_arguments_delta",
        ),
        ("response.output_item.added", "response_output_item_added"),
        ("session.codex_approval_mode", "session_codex_approval_mode"),
        # Retained direct-compat event names keep their meaning.
        ("response.output.delta", "assistant_message_delta"),
        ("response.output.completed", "assistant_message"),
        ("session.item.approval.requested", "approval_requested"),
        ("session.item.approval.resolved", "approval_resolved"),
        ("session.item.tool.output", "tool_call_output"),
        ("session.input.user_message", "user_message_submitted"),
    ],
)
def test_event_kinds_come_from_the_event_type_not_its_shape(
    event_type: str, kind: str
) -> None:
    row = SimpleNamespace(
        event_id="evt-1",
        bridge_session_id="brs-1",
        sequence=1,
        timestamp=SimpleNamespace(isoformat=lambda: FIXTURE_TIMESTAMP),
        direction="host_to_moonmind",
        event_type=event_type,
        normalized_status="running",
        text_preview="chunk",
        artifact_ref=None,
        metadata_={},
    )

    assert _bridge_event_payload(row)["kind"] == kind


def test_shown_fragment_text_is_bounded_and_marked_when_cut() -> None:
    fragment = "z" * 20_000
    row = SimpleNamespace(
        event_id="evt-1",
        bridge_session_id="brs-1",
        sequence=1,
        timestamp=SimpleNamespace(isoformat=lambda: FIXTURE_TIMESTAMP),
        direction="host_to_moonmind",
        event_type="response.function_call_output.delta",
        normalized_status="running",
        text_preview="z" * 500,
        artifact_ref=None,
        metadata_={"nativeFrame": {"call_id": "call_1", "delta": fragment}},
    )

    payload = _bridge_event_payload(row)

    assert payload["text"] == fragment[:16_384]
    assert payload["metadata"]["lossyPreview"] is True
    assert payload["metadata"]["callId"] == "call_1"
    assert "nativeFrame" not in payload["metadata"]
