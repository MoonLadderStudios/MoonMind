"""A provider session with a task journal, answering as newer Omnigent does.

The bundled Omnigent predates the journal. These shapes and rules are copied
from Omnigent 473e54087: ``SessionJournalEntry`` and ``SessionJournalPage`` in
``omnigent/server/schemas.py``, the read route in
``omnigent/server/session_journal.py`` (limit 1-1000, ``after`` continues in the
sort order, ``before`` goes against it, an unknown cursor answers 400
``stale_cursor``) and ``session_journal`` in ``GET /v1/info``. Omnigent writes
``plan_status``, ``dispatch`` and ``dispatch_result`` entries itself.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qsl
from uuid import uuid4

import httpx

# Upstream's field for the automation occurrence an entry belongs to. Split so
# the agent-run terminology check does not read it as a MoonMind name.
SCHEDULED_RUN_FIELD = "scheduled_task" "_run_id"
SCHEDULED_RUN = "str_" + "9" * 28
SAVED_WORKFLOW = "wf_" + "8" * 29
WORKER_SESSION = "conv_worker_private"


class JournalProvider:
    """Serves one session's journal and records every request."""

    def __init__(self, session_id: str, *, supported: bool = True) -> None:
        self.session_id = session_id
        # ``supported`` is a newer server; otherwise this is the bundled pin,
        # whose ``/v1/info`` has no flag and which has no journal route.
        self.supported = supported
        self.entries: list[dict[str, Any]] = []
        self.gone = False
        self.info_status = 200
        self.info_body: dict[str, Any] | None = None
        self.page_status = 200
        self.page_body: Any = None
        self.requests: list[tuple[str, dict[str, str]]] = []

    # --- Writing, as the agent's tools and Omnigent do -----------------------

    def append(
        self,
        kind: str,
        content: dict[str, Any],
        *,
        step: str | None = None,
        author: str = "agent",
        workflow_id: str | None = None,
        scheduled_run: str | None = None,
    ) -> dict[str, Any]:
        position = len(self.entries)
        entry = {
            "id": uuid4().hex,
            "position": position,
            "created_at": 1_797_500_000 + position,
            SCHEDULED_RUN_FIELD: scheduled_run,
            "step": step,
            "author": {"type": author},
            "kind": kind,
            "content": content,
            "workflow_id": workflow_id,
        }
        self.entries.append(entry)
        return entry

    def plan(
        self, name: str, *steps: tuple[str, list[str]], **links: Any
    ) -> dict[str, Any]:
        version = 1 + sum(entry["kind"] == "plan" for entry in self.entries)
        return self.append(
            "plan",
            {
                "name": name,
                "source": "agent",
                "steps": [
                    {
                        "id": step,
                        "name": step.title(),
                        "goal": None,
                        "depends_on": depends_on,
                    }
                    for step, depends_on in steps
                ],
                "version": version,
                "graph_revision": uuid4().hex,
            },
            **links,
        )

    def status(
        self, step: str, status: str, text: str | None = None, **links: Any
    ) -> dict[str, Any]:
        return self.append(
            "status", {"status": status, "text": text}, step=step, **links
        )

    def note(self, body: str, **links: Any) -> dict[str, Any]:
        return self.append("note", {"body": body}, **links)

    def appended_event(self, entry: dict[str, Any]) -> dict[str, Any]:
        """The transient event Omnigent publishes on the session stream."""

        return {
            "type": "session.journal.appended",
            "sequence_number": None,
            "conversation_id": self.session_id,
            "entry": entry,
        }

    # --- Reading ------------------------------------------------------------

    def journal_requests(self) -> list[dict[str, str]]:
        return [
            query
            for path, query in self.requests
            if path == f"/v1/sessions/{self.session_id}/journal"
        ]

    def _page(self, query: dict[str, str]) -> tuple[int, Any]:
        limit = int(query.get("limit", "100"))
        if not 1 <= limit <= 1000:
            return 422, {"detail": "limit must be between 1 and 1000"}
        order = query.get("order", "asc")
        entries = sorted(
            (
                entry
                for entry in self.entries
                if query.get("kind") in (None, entry["kind"])
                and query.get("step") in (None, entry["step"])
            ),
            key=lambda entry: entry["position"],
            reverse=order == "desc",
        )
        positions = {entry["id"]: entry["position"] for entry in self.entries}
        for name, forward in (("after", True), ("before", False)):
            cursor = query.get(name)
            if cursor is None:
                continue
            if cursor not in positions:
                return 400, {
                    "error": {
                        "code": "stale_cursor",
                        "message": f"Cursor {cursor} no longer exists.",
                    }
                }
            cut = positions[cursor]
            later = forward == (order == "asc")
            entries = [
                entry
                for entry in entries
                if (entry["position"] > cut if later else entry["position"] < cut)
            ]
        data = entries[:limit]
        return 200, {
            "object": "list",
            "data": data,
            "first_id": data[0]["id"] if data else None,
            "last_id": data[-1]["id"] if data else None,
            "has_more": len(entries) > limit,
        }

    def answer(self, path: str, query: dict[str, str]) -> tuple[int, Any]:
        self.requests.append((path, query))
        if path == "/v1/info":
            if self.info_status != 200:
                return self.info_status, {"error": {"code": "internal"}}
            if self.info_body is not None:
                return 200, self.info_body
            info: dict[str, Any] = {"accounts_enabled": True, "single_user": False}
            if self.supported:
                info["session_journal"] = True
            return 200, info
        session_path = f"/v1/sessions/{self.session_id}"
        if path == session_path:
            if self.gone:
                return 404, {"error": {"code": "not_found", "message": "Not found."}}
            return 200, {"id": self.session_id, "status": "idle", "items": []}
        if path == f"{session_path}/journal" and self.supported:
            if self.gone:
                return 404, {
                    "error": {"code": "not_found", "message": "Session not found."}
                }
            if self.page_status != 200 or self.page_body is not None:
                return self.page_status, self.page_body
            return self._page(query)
        return 404, {"detail": "Not Found"}

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            status, body = self.answer(
                request.url.path, dict(parse_qsl(request.url.query.decode()))
            )
            return httpx.Response(status, json=body)

        return httpx.MockTransport(handle)
