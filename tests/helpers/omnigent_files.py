"""One provider session with many files, listed the way Omnigent lists them."""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import unquote

import httpx

from moonmind.workflows.adapters.omnigent_client import OmnigentHttpClient

SESSION = "session-1"
KINDS = ("workspaceFiles", "sessionFiles")


class FileServer:
    """One session's routes, with listings paged the way Omnigent pages them."""

    def __init__(
        self,
        count: int,
        *,
        page_size: int = 1000,
        directories: int = 0,
        fault: str | None = None,
        faulty: str = "workspaceFiles",
    ) -> None:
        # A page can end before the requested limit when its entries are long.
        self.page_size = page_size
        self.fault = fault
        self.faulty = faulty
        self.changed: list[dict[str, Any]] = []
        self.exists = True
        self.entries = {
            "workspaceFiles": [
                {"id": f"dir-{i}", "path": f"dir-{i}", "type": "directory"}
                for i in range(directories)
            ]
            + [
                {"id": f"file-{i}", "path": f"file-{i}", "type": "file"}
                for i in range(count)
            ],
            "sessionFiles": [
                {"id": f"file-{i}", "filename": f"{i}.log"} for i in range(count)
            ],
        }
        self.listed: dict[str, list[dict[str, str]]] = {kind: [] for kind in KINDS}

    def page(self, kind: str, query: dict[str, str]) -> dict[str, Any]:
        entries = self.entries[kind]
        ids = [entry["id"] for entry in entries]
        after = query.get("after")
        # The runner answers a cursor it does not know with the first page.
        start = ids.index(after) + 1 if after in ids else 0
        page = entries[start:][: min(int(query.get("limit", "20")), self.page_size)]
        return {
            "object": "list",
            "data": page,
            "first_id": page[0]["id"] if page else None,
            "last_id": page[-1]["id"] if page else None,
            "has_more": start + len(page) < len(entries),
        }

    async def _listing(self, kind: str, query: dict[str, str]) -> httpx.Response:
        self.listed[kind].append(query)
        fault = self.fault if kind == self.faulty else None
        if fault == "unpaginated":
            return httpx.Response(200, json={"items": self.entries[kind]})
        if fault == "no_cursor":
            return httpx.Response(200, json={**self.page(kind, query), "last_id": None})
        if len(self.listed[kind]) == 2:
            if fault == "cursor_ignored":
                query = {**query, "after": "unknown"}
            elif fault == "empty_page":
                return httpx.Response(200, json={"data": [], "has_more": True})
            elif fault == "not_a_listing":
                return httpx.Response(200, json={"data": "unexpected"})
            elif fault == "error":
                return httpx.Response(503, json={"error": {"message": "Try later."}})
            elif fault == "hang":
                await asyncio.sleep(60)
        return httpx.Response(200, json=self.page(kind, query))

    async def answer(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path).removeprefix("/v1/sessions")
        query = dict(request.url.params)
        if not self.exists:
            return httpx.Response(404, json={"error": {"message": "Not found."}})
        if request.method == "DELETE":
            self.exists = False
            return httpx.Response(200, json={"ok": True})
        if path in {"", f"/{SESSION}/child_sessions"}:
            return httpx.Response(200, json={"data": [], "has_more": False})
        if path == f"/{SESSION}":
            return httpx.Response(
                200, json={"id": SESSION, "status": "idle", "items": []}
            )
        resource = path.removeprefix(f"/{SESSION}/resources/")
        if resource == "environments/default/changes":
            return httpx.Response(200, json={"data": self.changed})
        if resource == "environments/default/filesystem":
            return await self._listing("workspaceFiles", query)
        if resource == "files":
            return await self._listing("sessionFiles", query)
        if resource.startswith("environments/default/diff/"):
            return httpx.Response(404, json={"error": {"message": "No diff."}})
        return httpx.Response(
            200,
            content=f"content of {resource}".encode(),
            headers={"Content-Disposition": "attachment"},
        )

    def client(self) -> OmnigentHttpClient:
        return OmnigentHttpClient(
            base_url="https://omnigent.test",
            transport=httpx.MockTransport(self.answer),
            connect_outage_grace_seconds=0,
        )
