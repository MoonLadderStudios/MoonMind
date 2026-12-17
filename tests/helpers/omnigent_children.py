"""A provider session with child sessions, answering as pinned Omnigent does.

The shapes come from ``SessionCreatedEvent``, ``SessionChildSessionUpdatedEvent``
and ``ChildSessionSummary`` in Omnigent's ``omnigent/server/schemas.py``, and the
listing rules from ``list_child_sessions`` in its ``routes_items.py``: archived
children are hidden, and a child stays readable by id after it is archived.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qsl

import httpx

PARENT = "conv_parent"


def child_created(child: str, parent: str = PARENT) -> dict[str, Any]:
    """The event Omnigent publishes on the parent's stream for a new child."""

    return {
        "type": "session.created",
        "sequence_number": None,
        "conversation_id": parent,
        "child_session_id": child,
        "agent_id": "ag_1",
        "parent_session_id": parent,
    }


def child_updated(child: str, parent: str = PARENT, **changes: Any) -> dict[str, Any]:
    """A later change to a child, which carries only what changed."""

    return {
        "type": "session.child_session.updated",
        "sequence_number": None,
        "conversation_id": parent,
        "child_session_id": child,
        "child": {"id": child, **changes},
    }


def delegated_item(child: str, *, nested: bool = True) -> dict[str, Any]:
    """The transcript item for a delegation.

    Session snapshots nest an item's own fields under ``data``; the items route
    returns them flat.
    """

    fields = {
        "event_type": "session.subagent.delegated",
        "resource_id": child,
        "resource_type": "session",
        "resource": {"title": "Explore"},
    }
    envelope = {"id": f"delegated-{child}", "type": "resource_event"}
    return {**envelope, "data": fields} if nested else {**envelope, **fields}


class ChildSessionProvider:
    """Serves one parent and its children, and records every request."""

    def __init__(self, *children: str, parent: str = PARENT) -> None:
        self.session_id = parent
        self.children = list(children)
        self.archived: set[str] = set()
        self.unreadable: set[str] = set()
        self.items: list[dict[str, Any]] = []
        self.extra_rows: list[dict[str, Any]] = []
        self.summary: dict[str, Any] = {}
        self.listing_status = 200
        self.more_children = False
        self.requests: list[str] = []

    def row(self, child: str) -> dict[str, Any]:
        return {
            "id": child,
            "object": "child_session",
            "parent_session_id": self.session_id,
            "title": f"researcher:{child}-task",
            "task_summary": None,
            "tool": "researcher",
            "session_name": f"{child}-task",
            "kind": "sub_agent",
            "created_at": 1_760_000_000 + self.children.index(child),
            "updated_at": 1_760_000_100,
            "agent_id": "ag_1",
            "current_task_status": "completed",
            "busy": False,
            "labels": {"omnigent.runner": "runner-secret"},
            "last_task_error": None,
            "last_message_preview": f"private words of {child}",
            "pending_elicitations_count": 0,
            **self.summary,
        }

    def snapshot(self) -> dict[str, Any]:
        return {"id": self.session_id, "status": "idle", "items": self.items}

    def fetched(self) -> list[str]:
        """Return every session the client opened, in order."""

        return [
            path.removeprefix("/v1/sessions/")
            for path in self.requests
            if path.count("/") == 3
        ]

    def answer(self, path: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        self.requests.append(path)
        parent_path = f"/v1/sessions/{self.session_id}"
        if path == parent_path:
            return 200, self.snapshot()
        if path.startswith((f"{parent_path}/items", f"{parent_path}/resources/")):
            return 200, {"data": [], "has_more": False}
        if path == f"{parent_path}/child_sessions":
            if self.listing_status != 200:
                return self.listing_status, {"error": {"code": "unavailable"}}
            rows = [
                self.row(child) for child in self.children if child not in self.archived
            ] + self.extra_rows
            limit = int(query.get("limit", "20"))
            return 200, {
                "object": "list",
                "data": rows[:limit],
                "has_more": self.more_children or len(rows) > limit,
            }
        child = path.removeprefix("/v1/sessions/")
        if child in self.children and child not in self.unreadable:
            return 200, {
                "id": child,
                "parent_session_id": self.session_id,
                "title": f"researcher:{child}-task"
                + (f":closed:{child}" if child in self.archived else ""),
                "status": "idle",
                "created_at": 1_760_000_000,
                "labels": {},
                "archived": child in self.archived,
                "items": [{"id": f"{child}-1", "type": "message"}],
            }
        return 404, {"error": {"code": "not_found", "message": "Not found."}}

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            status, body = self.answer(
                request.url.path, dict(parse_qsl(request.url.query.decode()))
            )
            return httpx.Response(status, json=body)

        return httpx.MockTransport(handle)
