"""One provider session with a long transcript, paged the way Omnigent pages it."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx

from moonmind.omnigent.bridge_artifacts import (
    LocalOmnigentArtifactGateway,
    OmnigentCaptureBundle,
    _build_capture_bundle_impl,
)
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from moonmind.workflows.adapters.omnigent_client import OmnigentHttpClient
from tests.helpers.omnigent_children import ChildSessionProvider
from tests.helpers.omnigent_journal import SavedJournal

SNAPSHOT_ITEMS = 100


def native_items(count: int, session_id: str) -> list[dict[str, Any]]:
    """Return turns that repeat the same texts, with a tool call and its result."""

    items: list[dict[str, Any]] = []
    for index in range(count):
        turn = index // 4
        fields: dict[str, Any] = [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Continue."}],
            },
            {
                "type": "function_call",
                "name": "sys_os_shell",
                "arguments": '{"command":"make test"}',
                "call_id": f"call-{turn}",
            },
            {
                "type": "function_call_output",
                "call_id": f"call-{turn}",
                # A tool can print the provider's own id, which chat must hide.
                "output": session_id if turn % 2 else "ok",
            },
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Still working."}],
            },
        ][index % 4]
        items.append(
            {
                "id": f"item-{index}",
                "response_id": f"turn-{turn}",
                "status": "completed",
                "created_at": 1_760_000_000 + index,
                **fields,
            }
        )
    return items


class TranscriptProvider:
    """Serves the session snapshot and the items route until it is removed."""

    _ENVELOPE = {"id", "response_id", "status", "created_at", "type"}

    def __init__(self, session_id: str, count: int) -> None:
        self.session_id = session_id
        self.items = native_items(count, session_id)
        self.removed = False
        # Item reads answered before the route starts failing.
        self.pages_before_failure: int | None = None
        self.item_reads = 0

    def stored(self, item: dict[str, Any]) -> dict[str, Any]:
        """Return the envelope that snapshots use instead of the flat item."""

        return {
            **{key: value for key, value in item.items() if key in self._ENVELOPE},
            "created_by": None,
            "data": {
                key: value for key, value in item.items() if key not in self._ENVELOPE
            },
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "id": self.session_id,
            "object": "session",
            "status": "idle",
            "items": [self.stored(item) for item in self.items[-SNAPSHOT_ITEMS:]],
        }

    def answer(self, url: str) -> tuple[int, dict[str, Any]]:
        parts = urlsplit(url)
        session_path = f"/v1/sessions/{self.session_id}"
        if self.removed or parts.path not in {session_path, f"{session_path}/items"}:
            return 404, {"error": {"code": "not_found", "message": "Not found."}}
        if parts.path == session_path:
            return 200, self.snapshot()
        self.item_reads += 1
        if (
            self.pages_before_failure is not None
            and self.item_reads > self.pages_before_failure
        ):
            return 503, {"error": {"code": "unavailable", "message": "Try later."}}
        return self._page(dict(parse_qsl(parts.query)))

    def _page(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        limit = int(query.get("limit", "100"))
        rows = list(self.items)
        if query.get("order") == "desc":
            rows.reverse()
        ids = [row["id"] for row in rows]
        for name in ("after", "before"):
            cursor = query.get(name)
            if not cursor:
                continue
            if cursor not in ids:
                return 400, {
                    "error": {
                        "code": "stale_cursor",
                        "message": f"pagination cursor {cursor!r} no longer exists",
                    }
                }
            index = ids.index(cursor)
            rows = rows[index + 1 :] if name == "after" else rows[:index]
        page = rows[:limit]
        return 200, {
            "object": "list",
            "data": page,
            "first_id": page[0]["id"] if page else None,
            "last_id": page[-1]["id"] if page else None,
            "has_more": len(rows) > limit,
        }

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            status, body = self.answer(str(request.url))
            return httpx.Response(status, json=body)

        return httpx.MockTransport(handle)


async def capture_finished_session(
    provider: TranscriptProvider | ChildSessionProvider,
    root: Path,
    *,
    transport: httpx.MockTransport | None = None,
    final_snapshot: dict[str, Any] | None = None,
    raw_events: list[dict[str, Any]] | None = None,
    harvest_resources: bool = False,
) -> OmnigentCaptureBundle:
    """Run the ordinary capture of a completed turn, saving below ``root``."""

    return await _build_capture_bundle_impl(
        client=OmnigentHttpClient(
            base_url="https://omnigent.test",
            transport=transport or provider.transport(),
            connect_outage_grace_seconds=0,
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=root),
        request=AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-long",
            idempotencyKey="idem-long",
        ),
        session_id=provider.session_id,
        agent_id="agent-1",
        initial_snapshot=None,
        final_snapshot=final_snapshot or provider.snapshot(),
        first_message_request=None,
        first_message_response=None,
        first_message_posted=True,
        first_message_response_identifiers=None,
        journal=SavedJournal(raw_events or []),
        terminal_status="completed",
        diagnostics={},
        harvest_resources=harvest_resources,
    )
