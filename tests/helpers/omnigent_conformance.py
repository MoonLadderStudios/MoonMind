"""Reusable fake Omnigent host and bridge conformance helpers.

The fake host intentionally exposes stock Omnigent-shaped HTTP, SSE, and
resource endpoints. MoonMind-specific assertions live in tests that drive this
host through the bridge facade or execution adapter.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web

from tests.helpers.omnigent_children import child_created

BRIDGE_CONFORMANCE_SCENARIOS: tuple[str, ...] = (
    "successful_session_with_streamed_assistant_output",
    "failed_session_with_diagnostics",
    "stream_disconnect_and_snapshot_reconciliation",
    "retry_after_session_create_before_first_message",
    "retry_after_posting_state",
    "digest_mismatch_under_same_idempotency_key",
    "optional_diff_unavailable",
    "child_session_event_capture",
    "cancellation_via_interrupt_and_stop_session",
    "transport_status_timeout_and_malformed_responses",
    "stream_replay_overlap_and_schema_drift",
    "oversized_resources_and_secret_redaction",
    "ambiguous_first_message_response",
)

CONFORMANCE_PROFILE_VERSION = "moonmind.omnigent.conformance/v4"


@dataclass(slots=True)
class FakeOmnigentScenario:
    """Composable fault controls shared by proxy, execution, and API tests.

    Keys use stable route names (``sessions.create``, ``sessions.get``,
    ``sessions.events``, ``sessions.stream``, ``agents``, ``hosts``, and the
    ``resources.*`` names below) rather than aiohttp implementation details.
    """

    statuses: dict[str, int] = field(default_factory=dict)
    delays: dict[str, float] = field(default_factory=dict)
    malformed_json: set[str] = field(default_factory=set)
    malformed_payloads: dict[str, Any] = field(default_factory=dict)
    close_before_headers: set[str] = field(default_factory=set)
    close_during_body: set[str] = field(default_factory=set)
    close_during_sse_after: int | None = None
    stream_frames: list[bytes] | None = None
    stream_disconnect_after: int | None = None
    out_of_order_stream: bool = False
    missing_terminal_stream: bool = False
    active_snapshot_after_stream_end: bool = False
    unavailable_routes: set[str] = field(default_factory=set)
    oversized_json_items: int = 0
    oversized_binary_bytes: int = 0
    event_response_before_close: bool = False
    event_accept_before_ack_close: bool = False


@dataclass(frozen=True, slots=True)
class RunningFakeOmnigentServer:
    server: FakeOmnigentServer
    base_url: str
    runner: web.AppRunner


class FakeOmnigentServer:
    """Importable fake Omnigent host for bridge conformance tests."""

    def __init__(
        self,
        *,
        supports_diff: bool = True,
        terminal_status: str = "completed",
        stream_disconnect: bool = False,
        include_child_session_event: bool = False,
        scenario: FakeOmnigentScenario | None = None,
    ) -> None:
        self.supports_diff = supports_diff
        self.terminal_status = terminal_status
        self.stream_disconnect = stream_disconnect
        self.include_child_session_event = include_child_session_event
        self.scenario = scenario or FakeOmnigentScenario()
        self.session_ids: list[str] = []
        self.deleted_session_ids: list[str] = []
        self.items: list[dict[str, Any]] | None = None
        self.create_payloads: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.first_message_posted = asyncio.Event()
        self.route_calls: list[str] = []

    async def _fault(self, request: web.Request, route: str) -> web.Response | None:
        self.route_calls.append(route)
        delay = self.scenario.delays.get(route)
        if delay:
            await asyncio.sleep(delay)
        if route in self.scenario.close_before_headers:
            transport = request.transport
            if transport is not None:
                transport.close()
            return web.Response()
        if route in self.scenario.unavailable_routes:
            return web.json_response({"error": "capability unavailable"}, status=404)
        status = self.scenario.statuses.get(route)
        if status is not None:
            return web.json_response(
                {"error": "injected", "authorization": "Bearer fake-upstream-secret"},
                status=status,
            )
        if route in self.scenario.malformed_json:
            return web.Response(body=b'{"broken":', content_type="application/json")
        if route in self.scenario.malformed_payloads:
            return web.json_response(self.scenario.malformed_payloads[route])
        return None

    async def _maybe_close_body(
        self, request: web.Request, route: str, body: bytes
    ) -> web.StreamResponse | None:
        if route not in self.scenario.close_during_body:
            return None
        response = web.StreamResponse(status=200)
        response.content_length = len(body) + 100
        await response.prepare(request)
        await response.write(body)
        request.transport.close()
        return response

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/v1/agents", self.list_agents)
        app.router.add_get("/v1/hosts", self.list_hosts)
        app.router.add_get("/v1/sessions", self.list_sessions)
        app.router.add_post("/v1/sessions", self.create_session)
        app.router.add_get("/v1/sessions/{session_id}", self.get_session)
        app.router.add_post("/v1/sessions/{session_id}/events", self.post_event)
        app.router.add_post(
            "/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
            self.resolve_elicitation,
        )
        app.router.add_delete("/v1/sessions/{session_id}", self.delete_session)
        app.router.add_get("/v1/sessions/{session_id}/items", self.list_items)
        app.router.add_get(
            "/v1/sessions/{session_id}/child_sessions", self.list_child_sessions
        )
        app.router.add_get("/v1/sessions/{session_id}/stream", self.stream)
        app.router.add_get(
            "/v1/sessions/{session_id}/resources/environments/default/changes",
            self.list_changed_files,
        )
        app.router.add_get(
            "/v1/sessions/{session_id}/resources/environments/default/filesystem",
            self.list_workspace_files,
        )
        app.router.add_get(
            "/v1/sessions/{session_id}/resources/environments/default/"
            "filesystem/{path:.+}",
            self.get_workspace_file,
        )
        app.router.add_get(
            "/v1/sessions/{session_id}/resources/environments/default/"
            "diff/{path:.+}",
            self.get_workspace_diff,
        )
        app.router.add_get(
            "/v1/sessions/{session_id}/resources/files",
            self.list_session_files,
        )
        app.router.add_get(
            "/v1/sessions/{session_id}/resources/files/{file_id}/content",
            self.get_session_file_content,
        )
        return app

    async def list_agents(self, request: web.Request) -> web.Response:
        if (fault := await self._fault(request, "agents")) is not None:
            return fault
        return web.json_response(
            {
                "object": "list",
                "data": [{"id": "agent-1", "name": "codex-native-ui"}],
                "has_more": False,
            }
        )

    async def list_hosts(self, request: web.Request) -> web.Response:
        if (fault := await self._fault(request, "hosts")) is not None:
            return fault
        return web.json_response(
            {"hosts": [{"id": "host-1", "name": "managed", "status": "ready", "secret": "excluded"}]}
        )

    async def create_session(self, request: web.Request) -> web.Response:
        if (fault := await self._fault(request, "sessions.create")) is not None:
            return fault
        payload = await request.json()
        self.create_payloads.append(payload)
        session_id = f"session-{len(self.session_ids) + 1}"
        self.session_ids.append(session_id)
        return web.json_response({"id": session_id})

    async def get_session(self, request: web.Request) -> web.Response:
        if (fault := await self._fault(request, "sessions.get")) is not None:
            return fault
        status = (
            self.terminal_status if self.first_message_posted.is_set() else "running"
        )
        if self.scenario.active_snapshot_after_stream_end:
            status = "running"
        payload: dict[str, Any] = {
            "id": request.match_info["session_id"],
            "status": status,
            "summary": (
                "fake Omnigent failed"
                if status == "failed"
                else "fake Omnigent completed"
                if status == "completed"
                else "fake Omnigent running"
            ),
            "githubPrUrl": "https://github.example/org/repo/pull/42",
        }
        if self.items is not None:
            # Like the stock server, a snapshot holds only the latest items.
            payload["items"] = self.items[-100:]
        if status == "failed":
            payload["diagnostics"] = [
                {"code": "fake_failure", "message": "fake diagnostics"}
            ]
        return web.json_response(payload)

    async def list_items(self, request: web.Request) -> web.Response:
        items = list(self.items or [])
        if request.query.get("order") == "desc":
            items.reverse()
        after = request.query.get("after")
        start = [item["id"] for item in items].index(after) + 1 if after else 0
        end = start + min(int(request.query.get("limit", "100")), 100)
        page = items[start:end]
        return web.json_response(
            {
                "object": "list",
                "data": page,
                "last_id": page[-1]["id"] if page else None,
                "has_more": end < len(items),
            }
        )

    async def list_sessions(self, request: web.Request) -> web.Response:
        return web.json_response({"object": "list", "data": [], "has_more": False})

    async def list_child_sessions(self, request: web.Request) -> web.Response:
        return web.json_response({"object": "list", "data": [], "has_more": False})

    async def post_event(self, request: web.Request) -> web.Response:
        if (fault := await self._fault(request, "sessions.events")) is not None:
            return fault
        payload = await request.json()
        self.events.append(payload)
        if payload.get("type") not in {"interrupt", "stop_session"}:
            self.first_message_posted.set()
        if self.scenario.event_accept_before_ack_close:
            response = web.StreamResponse(status=200)
            response.content_length = 128
            await response.prepare(request)
            await response.write(b'{"pending_id":"accepted-but-ambiguous"')
            request.transport.close()
            return response
        response = web.json_response({"pending_id": "pending-1", "item_id": "item-1"})
        if self.scenario.event_response_before_close:
            response.force_close()
        return response

    async def resolve_elicitation(self, request: web.Request) -> web.Response:
        if (fault := await self._fault(request, "elicitations.resolve")) is not None:
            return fault
        payload = await request.json()
        self.events.append(
            {"type": "elicitation.resolve", "id": request.match_info["elicitation_id"], **payload}
        )
        return web.json_response({"ok": True})

    async def delete_session(self, request: web.Request) -> web.Response:
        self.deleted_session_ids.append(request.match_info["session_id"])
        self.events.append(
            {
                "type": "delete_session",
                "session_id": request.match_info["session_id"],
                "delete_branch": request.query.get("delete_branch"),
            }
        )
        return web.json_response({"ok": True})

    async def stream(self, request: web.Request) -> web.StreamResponse:
        await self.first_message_posted.wait()
        if (fault := await self._fault(request, "sessions.stream")) is not None:
            return fault
        response = web.StreamResponse(
            status=200,
            headers={"Content-Type": "text/event-stream"},
        )
        await response.prepare(request)
        frames = self.scenario.stream_frames
        if frames is None and self.scenario.out_of_order_stream:
            frames = [
                b'data: {"event_id":"provider-2","sequence":2,"type":"response.delta"}\n\n',
                b'data: {"event_id":"provider-1","sequence":1,"type":"response.delta"}\n\n',
            ]
        if frames is None and self.scenario.missing_terminal_stream:
            frames = [b'data: {"event_id":"provider-1","type":"response.delta"}\n\n']
        if frames is not None:
            for index, frame in enumerate(frames, start=1):
                await response.write(frame)
                if (
                    self.scenario.stream_disconnect_after == index
                    or self.scenario.close_during_sse_after == index
                ):
                    request.transport.close()
                    return response
            await response.write_eof()
            return response
        await response.write(b'data: {"session":{"status":"running"}}\n\n')
        if self.include_child_session_event:
            parent = request.match_info["session_id"]
            await response.write(
                f"data: {json.dumps(child_created('child-1', parent))}\n\n".encode()
            )
        if self.stream_disconnect:
            await response.write_eof()
            return response
        await response.write(
            f'data: {{"type":"response.completed","session":{{"status":'
            f'"{self.terminal_status}"}}}}\n\n'.encode("utf-8")
        )
        await response.write_eof()
        return response

    async def list_changed_files(self, request: web.Request) -> web.Response:
        if (fault := await self._fault(request, "resources.changes")) is not None:
            return fault
        return web.json_response({"items": [{"path": "src/app.py"}]})

    async def list_workspace_files(self, request: web.Request) -> web.Response:
        if (fault := await self._fault(request, "resources.workspace-list")) is not None:
            return fault
        if self.scenario.oversized_json_items:
            return web.json_response(
                {
                    "items": [
                        {"path": f"generated/{index}.txt", "type": "file"}
                        for index in range(self.scenario.oversized_json_items)
                    ]
                }
            )
        return web.json_response(
            {
                "items": [
                    {"path": "README.md", "type": "file"},
                    {"path": "src/app.py", "type": "file"},
                    {"path": "src", "type": "directory"},
                ]
            }
        )

    async def get_workspace_file(self, request: web.Request) -> web.Response:
        if (fault := await self._fault(request, "resources.workspace-file")) is not None:
            return fault
        if self.scenario.oversized_binary_bytes:
            return web.Response(body=b"x" * self.scenario.oversized_binary_bytes)
        response = await self._maybe_close_body(
            request, "resources.workspace-file", b"partial"
        )
        if response is not None:
            return response
        path = request.match_info["path"]
        body = {
            "README.md": b"# Fake repo\n",
            "src/app.py": b"print('fake')\n",
        }.get(path)
        if body is None:
            return web.Response(status=404, text="File not found")
        return web.Response(body=body, content_type="text/plain")

    async def get_workspace_diff(self, request: web.Request) -> web.Response:
        if (fault := await self._fault(request, "resources.diff")) is not None:
            return fault
        if not self.supports_diff:
            return web.json_response({"error": "diff unavailable"}, status=404)
        path = request.match_info["path"]
        return web.Response(
            body=f"diff --git a/{path} b/{path}\n".encode("utf-8"),
            content_type="text/x-diff",
        )

    async def list_session_files(self, request: web.Request) -> web.Response:
        if (fault := await self._fault(request, "resources.session-list")) is not None:
            return fault
        return web.json_response(
            {"items": [{"id": "file-1", "filename": "session.log"}]}
        )

    async def get_session_file_content(self, request: web.Request) -> web.Response:
        if (fault := await self._fault(request, "resources.session-file")) is not None:
            return fault
        return web.Response(body=b"session file evidence\n", content_type="text/plain")


# The fake host always binds 127.0.0.1. Managed-container runners may export
# HTTP(S)_PROXY with an empty NO_PROXY, which would send hermetic loopback
# calls to the egress proxy (MoonLadderStudios/MoonMind#3626). Keep only the
# loopback bypass entries present; operator proxy settings are untouched.
_LOOPBACK_NO_PROXY_ENTRIES = ("127.0.0.1", "localhost")


def _ensure_loopback_proxy_bypass() -> None:
    for name in ("NO_PROXY", "no_proxy"):
        current = os.environ.get(name, "")
        parts = [part.strip() for part in current.split(",") if part.strip()]
        missing = [
            entry for entry in _LOOPBACK_NO_PROXY_ENTRIES if entry not in parts
        ]
        if missing:
            os.environ[name] = ",".join([*parts, *missing])


async def start_fake_omnigent_server(
    server: FakeOmnigentServer,
) -> RunningFakeOmnigentServer:
    _ensure_loopback_proxy_bypass()
    runner = web.AppRunner(server.app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    sockets = site._server.sockets if site._server is not None else []
    assert sockets
    host, port = sockets[0].getsockname()[:2]
    return RunningFakeOmnigentServer(
        server=server,
        base_url=f"http://{host}:{port}",
        runner=runner,
    )
