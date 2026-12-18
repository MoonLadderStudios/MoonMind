"""A provider session with agent costs and a context breakdown, as newer Omnigent answers.

The bundled Omnigent has neither route. These shapes and rules are copied from
Omnigent 473e54087: ``AgentCost``, ``AgentCostList``, ``SessionContextBreakdown``
and its parts in ``omnigent/server/schemas.py``; ``list_agent_costs`` in
``routes/sessions/routes_items.py`` (limit 1-1000, ``after`` must name an agent
of the subtree, a tree past the read cap reports no costs and a later page then
answers 400 ``stale_cursor``); ``_agent_costs`` in ``_sessions/orchestration.py``
(an agent's cost is its priced subtree total, and an agent with nothing priced
gets its nearest reporting ancestor's estimate, which no total adds); and
``remainder_categories`` in ``server/context_breakdown.py``. A server without a
route answers like the pinned server's API fallback.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qsl

import httpx

# Upstream's SPAWN_TREE_READ_CAP: sub-agents one cost read may load.
SPAWN_TREE_READ_CAP = 2000
_NOT_FOUND = {"error": {"code": "not_found", "message": "Not found"}}
_SESSION_NOT_FOUND = {"error": {"code": "not_found", "message": "Session not found"}}


def _stale(cursor: str) -> dict[str, Any]:
    return {
        "error": {
            "code": "stale_cursor",
            "message": f"pagination cursor {cursor!r} no longer exists",
        }
    }


class BreakdownProvider:
    """Serves one session's agent tree, its costs and its context breakdown."""

    def __init__(self, session_id: str, *, supported: bool = True) -> None:
        self.session_id = session_id
        # ``supported`` is a newer server; otherwise this is the bundled pin.
        self.supported = supported
        self.read_cap = SPAWN_TREE_READ_CAP
        self.gone = False
        # Agents in spawn order: id -> parent, own priced cost, reported estimates.
        self.agents: dict[str, dict[str, Any]] = {
            session_id: {"parent": None, "priced": None, "reports": {}}
        }
        self.breakdown: dict[str, Any] = measured_breakdown(session_id)
        self.costs_status = 200
        self.costs_body: Any = None
        self.context_status = 200
        self.context_body: Any = None
        self.requests: list[tuple[str, dict[str, str]]] = []

    # --- The agent tree, as Omnigent records it --------------------------------

    def spawn(
        self, agent_id: str, *, parent: str | None = None, priced: float | None = None
    ) -> str:
        self.agents[agent_id] = {
            "parent": parent or self.session_id,
            "priced": priced,
            "reports": {},
        }
        return agent_id

    def price(self, agent_id: str, priced: float | None) -> None:
        self.agents[agent_id]["priced"] = priced

    def report_estimate(self, reporter: str, agent_id: str, estimate: float) -> None:
        """A harness's transcript estimate for a nested agent it ran."""

        self.agents[reporter]["reports"][agent_id] = estimate

    def _ancestors(self, agent_id: str) -> list[str]:
        found: list[str] = []
        parent = self.agents[agent_id]["parent"]
        while parent is not None:
            found.append(parent)
            parent = self.agents[parent]["parent"]
        return found

    def costs(self) -> list[dict[str, Any]]:
        # Agents are spawned after their parents, so walking backwards adds each
        # finished subtree to its parent once.
        totals: dict[str, float] = {}
        for agent_id in reversed(list(self.agents)):
            agent = self.agents[agent_id]
            if agent["priced"] is not None:
                totals[agent_id] = totals.get(agent_id, 0.0) + agent["priced"]
            if agent_id in totals and agent["parent"] is not None:
                totals[agent["parent"]] = (
                    totals.get(agent["parent"], 0.0) + totals[agent_id]
                )
        rows = []
        for agent_id in self.agents:
            total = totals.get(agent_id)
            estimate = None
            if total is None:
                estimate = next(
                    (
                        self.agents[ancestor]["reports"][agent_id]
                        for ancestor in self._ancestors(agent_id)
                        if agent_id in self.agents[ancestor]["reports"]
                    ),
                    None,
                )
            rows.append(
                {"id": agent_id, "cost_usd": total, "estimated_cost_usd": estimate}
            )
        return rows

    def direct_children(self) -> list[str]:
        return [
            agent_id
            for agent_id, agent in self.agents.items()
            if agent["parent"] == self.session_id
        ]

    # --- Reading ---------------------------------------------------------------

    def cost_requests(self) -> list[dict[str, str]]:
        return self._requests_to("agent_costs")

    def context_requests(self) -> list[dict[str, str]]:
        return self._requests_to("context-breakdown")

    def _requests_to(self, route: str) -> list[dict[str, str]]:
        return [
            query
            for path, query in self.requests
            if path == f"/v1/sessions/{self.session_id}/{route}"
        ]

    def _cost_page(self, query: dict[str, str]) -> tuple[int, Any]:
        limit = int(query.get("limit", "100"))
        if not 1 <= limit <= 1000:
            return 422, {"detail": "limit must be between 1 and 1000"}
        after = query.get("after")
        if len(self.agents) > self.read_cap + 1:
            # Subtree totals need the whole tree, so an oversized one reports none.
            if after is not None:
                return 400, _stale(after)
            return 200, {
                "object": "list",
                "data": [],
                "first_id": None,
                "last_id": None,
                "has_more": False,
            }
        costs = self.costs()
        start = 0
        if after is not None:
            position = next(
                (index for index, cost in enumerate(costs) if cost["id"] == after),
                None,
            )
            if position is None:
                return 400, _stale(after)
            start = position + 1
        window = costs[start : start + limit]
        return 200, {
            "object": "list",
            "data": window,
            "first_id": window[0]["id"] if window else None,
            "last_id": window[-1]["id"] if window else None,
            "has_more": start + limit < len(costs),
        }

    def answer(self, path: str, query: dict[str, str]) -> tuple[int, Any]:
        self.requests.append((path, query))
        session_path = f"/v1/sessions/{self.session_id}"
        if path == session_path:
            if self.gone:
                return 404, _SESSION_NOT_FOUND
            return 200, {"id": self.session_id, "status": "idle", "items": []}
        if path == f"{session_path}/child_sessions":
            rows = [
                {
                    "id": child,
                    "object": "child_session",
                    "parent_session_id": self.session_id,
                    "tool": "researcher",
                    "kind": "sub_agent",
                    "busy": False,
                    "current_task_status": "completed",
                }
                for child in self.direct_children()
            ]
            return 200, {"object": "list", "data": rows, "has_more": False}
        routes = {
            f"{session_path}/agent_costs": ("costs", self._cost_page),
            f"{session_path}/context-breakdown": (
                "context",
                lambda _query: (200, self.breakdown),
            ),
        }
        if path in routes and self.supported:
            name, read = routes[path]
            if self.gone:
                return 404, _SESSION_NOT_FOUND
            status = getattr(self, f"{name}_status")
            body = getattr(self, f"{name}_body")
            if status != 200 or body is not None:
                return status, body
            return read(query)
        return 404, _NOT_FOUND

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            status, body = self.answer(
                request.url.path, dict(parse_qsl(request.url.query.decode()))
            )
            return httpx.Response(status, json=body)

        return httpx.MockTransport(handle)


def measured_breakdown(session_id: str) -> dict[str, Any]:
    """A breakdown after a reported turn of a model with a known window."""

    return {
        "session_id": session_id,
        "measured": {"total_tokens": 48_200, "context_window": 200_000},
        "categories": [
            {
                "kind": "system_prompt",
                "tokens": 3_100,
                "source": "estimated",
                "origin": "server",
                "count": None,
                "detail": "Agent instructions and Omnigent guidance",
            },
            {
                "kind": "skills",
                "tokens": 400,
                "source": "estimated",
                "origin": "server",
                "count": 3,
                "detail": None,
            },
            {
                "kind": "tools",
                "tokens": None,
                "source": "unknown",
                "origin": "server",
                "count": None,
                "detail": "MCP: github · 12 built-in tools",
            },
            {
                "kind": "attachments",
                "tokens": 1_200,
                "source": "estimated",
                "origin": "server",
                "count": 2,
                "detail": "Plus 1 sent without an estimate, counted in Other",
            },
            {
                "kind": "history",
                "tokens": 30_000,
                "source": "estimated",
                "origin": "server",
                "count": 24,
                "detail": "24 messages and tool calls",
            },
            {
                "kind": "other",
                "tokens": 13_500,
                "source": "estimated",
                "origin": "server",
                "count": None,
                "detail": "Tool schemas, content the harness adds itself",
            },
            {
                "kind": "free",
                "tokens": 151_800,
                "source": "measured",
                "origin": "server",
                "count": None,
                "detail": None,
            },
        ],
        "estimates_exceed_measured": False,
        "attachments": [
            {
                "file_id": "file_report",
                "filename": "report.png",
                "content_type": "image/png",
                "bytes": 48_000,
                "delivery": "inline",
                "estimated_tokens": 1_200,
            },
            {
                "file_id": "file_spec",
                "filename": "spec.pdf",
                "content_type": "application/pdf",
                "bytes": 210_000,
                "delivery": "inline",
                "estimated_tokens": None,
            },
        ],
        "bytes_per_token": 4,
    }


def unmeasured_breakdown(session_id: str) -> dict[str, Any]:
    """A breakdown before the harness reports any usage: no other or free row."""

    return {
        "session_id": session_id,
        "measured": None,
        "categories": [
            {
                "kind": "system_prompt",
                "tokens": 3_100,
                "source": "estimated",
                "origin": "server",
                "count": None,
                "detail": "Agent instructions and Omnigent guidance",
            },
            {
                "kind": "history",
                "source": "unknown",
                "origin": "server",
                "count": 2,
                "detail": "2 messages and tool calls stored; this harness keeps its own history",
            },
        ],
        "estimates_exceed_measured": False,
        "attachments": [],
        "bytes_per_token": 4,
    }
