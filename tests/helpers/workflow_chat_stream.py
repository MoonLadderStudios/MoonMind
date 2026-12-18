"""Workflow Chat's native session stream, served from real journal rows.

Provider frames pass through MoonMind's own normalizer and index-row builder,
and the binding-scoped route serves them, so a native client can read exactly
the bytes a browser receives. It needs no pytest: the parser check and the
compiled-UI harness read the JSON that ``main`` prints.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api_service.api.routers import omnigent_bridge as bridge
from api_service.api.workflow_chat_access import get_workflow_chat_access
from moonmind.omnigent.bridge_events import build_omnigent_bridge_event
from moonmind.omnigent.bridge_security import redact_raw_events
from moonmind.omnigent.bridge_store import (
    BridgeEventKind,
    BridgeEventPage,
    _build_event_rows,
)
from moonmind.omnigent.effective_capabilities import CAPABILITY_NAMES
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

PROVIDER_SESSION_ID = "provider-session-1"
BRIDGE_SESSION_ID = "bridge-session-1"
CHAT_BINDING_ID = "chatb_browser_fixture"
OWNER_ID = UUID(int=1)
HIDDEN_TEXT = "internal control lease renewed"
RESPONSE_ID = "resp_fixture_1"
ITEM_ID = "msg_fixture_1"
# The native client shows streamed text in runs of 30 characters or more.
REPLY_PARTS = (
    "Hello from the live turn, ",
    "streamed in parts ",
    "and committed ",
    "once ",
    "at the end.",
)
REPLY = "".join(REPLY_PARTS)
USER_ITEM_ID = "msg_user_1"
USER_TEXT = "Say hello."
PENDING_ID = "pending_fixture_1"

_REQUEST = AgentExecutionRequest(
    agentKind="external",
    agentId="omnigent",
    executionProfileRef="profile:test",
    correlationId="corr-stream",
    idempotencyKey="idem-stream",
)


def hidden_control_row() -> dict[str, Any]:
    """A row the durable projection keeps out of the transcript.

    It carries a renderable frame, so only the visibility mark keeps it out.
    """

    return {
        "hidden": True,
        "eventType": "response.output_text.delta",
        "direction": "moonmind_system",
        "textPreview": HIDDEN_TEXT,
        "metadata": {
            "moonmind": {"workflowChatVisible": False},
            "nativeFrame": {"delta": HIDDEN_TEXT},
        },
    }


def side_chat() -> dict[str, Any]:
    """Omnigent's side chat, which the normalizer hides from Workflow Chat."""

    return {
        "type": "session.btw_sidechat",
        "conversation_id": PROVIDER_SESSION_ID,
        "question": "What is the lease?",
        "answer": HIDDEN_TEXT,
    }


def journal_rows(payloads: Sequence[dict[str, Any]], *, first: int = 1) -> list[Any]:
    """Index rows for provider frames, built as the journal writer builds them."""

    events = []
    for sequence, payload in enumerate(payloads, start=first):
        if payload.get("hidden"):
            event = {key: value for key, value in payload.items() if key != "hidden"}
            event["deduplicationKey"] = f"hidden:{sequence}"
        else:
            event = build_omnigent_bridge_event(
                payload=payload,
                sequence=sequence,
                request=_REQUEST,
                omnigent_session_id=PROVIDER_SESSION_ID,
                bridge_session_id=BRIDGE_SESSION_ID,
            ).event
        prepared = redact_raw_events([event])[0]
        prepared["sequence"] = sequence
        events.append(prepared)
    return _build_event_rows(BRIDGE_SESSION_ID, events)


def event_kind(row: Any) -> BridgeEventKind:
    """The index read the store answers in SQL, taken from an in-memory row."""

    metadata = getattr(row, "metadata_", None) or {}
    frame = metadata.get("nativeFrame") or {}
    moonmind = metadata.get("moonmind") or {}
    return BridgeEventKind(
        row.sequence,
        row.event_type,
        row.normalized_status,
        frame.get("conversation_id"),
        moonmind.get("workflowChatVisible") is not False,
    )


def status(value: str, **extra: Any) -> dict[str, Any]:
    return {
        "type": "session.status",
        "conversation_id": PROVIDER_SESSION_ID,
        "status": value,
        **extra,
    }


def response(event_type: str, state: str, **extra: Any) -> dict[str, Any]:
    return {
        "type": event_type,
        "response": {
            "id": RESPONSE_ID,
            "object": "response",
            "status": state,
            "conversation_id": PROVIDER_SESSION_ID,
            **extra,
        },
    }


def delta(text: str) -> dict[str, Any]:
    return {"type": "response.output_text.delta", "delta": text}


def message_done() -> dict[str, Any]:
    return {
        "type": "response.output_item.done",
        "item": {
            "id": ITEM_ID,
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "response_id": RESPONSE_ID,
            "content": [{"type": "output_text", "text": REPLY}],
        },
    }


def user_item() -> dict[str, Any]:
    return {
        "id": USER_ITEM_ID,
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": USER_TEXT}],
    }


def input_consumed() -> dict[str, Any]:
    item = user_item()
    return {
        "type": "session.input.consumed",
        "data": {
            "item_id": item["id"],
            "type": item["type"],
            "data": {"role": item["role"], "content": item["content"]},
            "cleared_pending_id": PENDING_ID,
        },
    }


def turn(*, failed: bool = False) -> list[dict[str, Any]]:
    """One whole turn, with hidden rows in the middle."""

    deltas = [delta(part) for part in REPLY_PARTS]
    start = [
        status("running", response_id=RESPONSE_ID),
        input_consumed(),
        response("response.created", "in_progress"),
        *deltas[:2],
        hidden_control_row(),
        side_chat(),
        *deltas[2:],
    ]
    if failed:
        error = {"code": "model_error", "message": "The model stopped."}
        return [
            *start,
            response("response.failed", "failed", error=error),
            status("failed", response_id=RESPONSE_ID, error=error),
        ]
    return [
        *start,
        message_done(),
        response("response.completed", "completed", output=[message_done()["item"]]),
        status("idle", response_id=RESPONSE_ID),
    ]


def session_row(
    *, status_value: str = "active", grants: dict[str, bool] | None = None
) -> Any:
    granted = {name: True for name in CAPABILITY_NAMES}
    caller = {**granted, **(grants or {})}
    return SimpleNamespace(
        bridge_session_id=BRIDGE_SESSION_ID,
        chat_binding_id=CHAT_BINDING_ID,
        moonmind_workflow_id="mm:stream",
        moonmind_run_id="run-stream",
        moonmind_agent_run_id="ar-stream",
        step_execution_id="step-stream",
        idempotency_key="idem-stream",
        status=status_value,
        omnigent_session_id=PROVIDER_SESSION_ID,
        omnigent_host_id="host-stream",
        compatibility_profile="omnigent.server.v1",
        terminal_refs={},
        provider_profile_id="provider-stream",
        credential_generation=1,
        effective_launch_snapshot_json={
            "executionProfileRef": "agent-profile://stream/versions/1",
            "executionProfileDigest": "sha256:agent",
            "launchPolicyRef": "policy://launch/1",
            "snapshotRef": "artifact://launch",
            "policyAuthority": {
                "snapshotRef": "artifact://policy",
                "policyDigest": "sha256:policy",
            },
        },
        metadata_={
            "callerAuthorities": {str(OWNER_ID): caller},
            "capabilityAuthority": {
                "fresh": True,
                "providerProfileGeneration": 1,
                "upstream": granted,
                "agentProfile": granted,
                "launchPolicy": granted,
                "state": {"sessionEpoch": 1, "capabilities": granted},
            },
        },
        diagnostics_ref=None,
        capture_manifest_ref=None,
        initial_snapshot_ref=None,
        final_snapshot_ref=None,
        raw_events_ref=None,
        normalized_events_ref=None,
        external_state_ref=None,
    )


class JournalStore:
    """The reads a binding-scoped stream makes, over an in-memory journal.

    ``timeline`` holds later journal states: each journal read moves to the
    next one, so a stream sees rows arrive and the session end.
    """

    def __init__(
        self,
        payloads: Sequence[dict[str, Any]] = (),
        *,
        status_value: str = "active",
        timeline: Sequence[tuple[Sequence[dict[str, Any]], str]] = (),
        earliest: int = 1,
        revoke_after: int | None = None,
    ) -> None:
        self.rows = journal_rows(payloads, first=earliest)
        self.status = status_value
        self.timeline = list(timeline)
        self.binding_reads = 0
        self.revoke_after = revoke_after

    def _append(self, payloads: Sequence[dict[str, Any]]) -> None:
        first = (self.rows[-1].sequence + 1) if self.rows else 1
        self.rows.extend(journal_rows(payloads, first=first))

    async def get_session_by_chat_binding_id(self, chat_binding_id: str) -> Any:
        self.binding_reads += 1
        if chat_binding_id != CHAT_BINDING_ID:
            return None
        if self.revoke_after is not None and self.binding_reads > self.revoke_after:
            return session_row(
                status_value=self.status, grants={"viewTranscript": False}
            )
        return session_row(status_value=self.status)

    async def get_session_by_provider_session_id(self, session_id: str) -> Any:
        return (
            session_row(status_value=self.status)
            if session_id == PROVIDER_SESSION_ID
            else None
        )

    async def get_bridge_session(self, bridge_session_id: str) -> Any:
        return session_row(status_value=self.status)

    async def list_event_page(
        self, bridge_session_id: str, *, after: int, limit: int
    ) -> BridgeEventPage:
        rows = [row for row in self.rows if row.sequence > after]
        page = BridgeEventPage(
            rows[:limit],
            len(rows) > limit,
            max((row.sequence for row in self.rows), default=0),
            min((row.sequence for row in self.rows), default=None),
            self.status,
        )
        if self.timeline:
            payloads, self.status = self.timeline.pop(0)
            self._append(payloads)
        return page

    async def list_recent_event_kinds(
        self, bridge_session_id: str, *, limit: int
    ) -> list[BridgeEventKind]:
        return [event_kind(row) for row in self.rows[-limit:]]


class _Service:
    async def describe_execution(self, workflow_id: str) -> Any:
        return SimpleNamespace(owner_id=OWNER_ID)


def _no_proxy() -> SimpleNamespace:
    # Not ``SimpleNamespace`` itself: FastAPI would read its ``**kwargs`` as a
    # required query parameter and refuse every request.
    return SimpleNamespace()


def chat_client(store: JournalStore) -> TestClient:
    app = FastAPI()
    app.include_router(
        bridge.workflow_chat_router, prefix=bridge.WORKFLOW_CHAT_BINDINGS_MOUNT_PATH
    )
    overrides = app.dependency_overrides
    overrides[get_workflow_chat_access] = lambda: SimpleNamespace(
        id=OWNER_ID, email="owner@example.com", is_superuser=False
    )
    overrides[bridge._get_execution_service] = _Service
    overrides[bridge._get_bridge_store] = lambda: store
    overrides[bridge._get_bridge_proxy] = _no_proxy
    overrides[bridge.get_capability_registry] = lambda: SimpleNamespace(
        has_live_session_authority=lambda **_: False, revoke_scope=lambda **_: []
    )
    overrides[bridge._require_bridge_enabled] = lambda: SimpleNamespace(
        host_protocol_mode="proxy"
    )
    return TestClient(app)


def stream_path(session: str = CHAT_BINDING_ID, query: str = "") -> str:
    return (
        f"{bridge.WORKFLOW_CHAT_BINDINGS_MOUNT_PATH}/{CHAT_BINDING_ID}"
        f"/omnigent/v1/sessions/{session}/stream{query}"
    )


@contextmanager
def fast_polls(
    *, idle_polls: int = 1, reauth_every: int | None = None
) -> Iterator[None]:
    """Poll without sleeping, and end an idle stream after ``idle_polls``."""

    saved = (
        bridge._BRIDGE_STREAM_POLL_SECONDS,
        bridge._BRIDGE_STREAM_MAX_IDLE_POLLS,
        bridge._FACADE_STREAM_REAUTH_EVERY_POLLS,
    )
    bridge._BRIDGE_STREAM_POLL_SECONDS = 0
    bridge._BRIDGE_STREAM_MAX_IDLE_POLLS = idle_polls
    if reauth_every is not None:
        bridge._FACADE_STREAM_REAUTH_EVERY_POLLS = reauth_every
    try:
        yield
    finally:
        (
            bridge._BRIDGE_STREAM_POLL_SECONDS,
            bridge._BRIDGE_STREAM_MAX_IDLE_POLLS,
            bridge._FACADE_STREAM_REAUTH_EVERY_POLLS,
        ) = saved


def connect(
    store: JournalStore,
    *,
    session: str = CHAT_BINDING_ID,
    query: str = "",
    headers: dict[str, str] | None = None,
    idle_polls: int = 1,
    reauth_every: int | None = None,
) -> dict[str, Any]:
    """One stream request through the real route: its status and exact body."""

    with fast_polls(idle_polls=idle_polls, reauth_every=reauth_every):
        result = chat_client(store).get(
            stream_path(session, query), headers=headers or {}
        )
    return {
        "status": result.status_code,
        "contentType": result.headers.get("content-type", ""),
        "body": result.text,
    }


def _arriving(rows: Sequence[dict[str, Any]], *, ends: str) -> JournalStore:
    """A journal whose first row is there at connect and the rest arrive later."""

    return JournalStore(
        rows[:1],
        timeline=[
            (rows[1:5], "active"),
            ((), "active"),
            (rows[5:], "active"),
            ((), ends),
        ],
    )


def scenarios() -> dict[str, list[dict[str, Any]]]:
    """Connections a native client makes, each with the route's actual answer."""

    whole = turn()
    head = whole[:5]
    committed = whole.index(message_done())
    failed = turn(failed=True)
    return {
        # Output arrives while the page is open; a confirmed terminal follows.
        "live": [connect(_arriving(whole, ends="completed"), idle_polls=10)],
        # The connection drops mid-turn, the client reconnects without a
        # cursor, and the session later ends.
        "reconnect": [
            connect(JournalStore(head)),
            connect(JournalStore(whole[: committed + 1])),
            connect(JournalStore(whole, status_value="completed")),
        ],
        # A client that names the last row it read gets only what follows.
        "resume": [
            connect(JournalStore(whole[:committed]), headers={"Last-Event-ID": "5"})
        ],
        # A cursor older than the journal keeps: the stream says so and ends.
        "gap": [
            connect(JournalStore(whole[2:], earliest=3), query="?cursor=1"),
            connect(JournalStore(whole[2:], earliest=3, status_value="completed")),
        ],
        # A turn fails while the session goes on; later the session fails.
        "failed": [
            connect(_arriving(failed, ends="active"), idle_polls=3),
            connect(JournalStore(failed, status_value="failed")),
        ],
        # Access is withdrawn while the stream is open, then on reconnect.
        "revoked": [
            connect(JournalStore(head, revoke_after=1), idle_polls=5, reauth_every=2),
            connect(JournalStore(head, revoke_after=0)),
        ],
        # The bound frame asks for another session's stream.
        "cross_binding": [connect(JournalStore(head), session="chatb_other")],
    }


def main() -> int:
    fixture = {
        "binding": CHAT_BINDING_ID,
        "providerSessionId": PROVIDER_SESSION_ID,
        "hiddenText": HIDDEN_TEXT,
        "reply": REPLY,
        "replyParts": list(REPLY_PARTS),
        "itemId": ITEM_ID,
        "userText": USER_TEXT,
        "pendingId": PENDING_ID,
        "items": [user_item(), message_done()["item"]],
        "scenarios": scenarios(),
    }
    print(json.dumps(fixture))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
