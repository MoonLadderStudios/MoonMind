"""Workflow Chat's on-demand reads of Omnigent agent costs and the context breakdown.

MoonLadderStudios/MoonMind#5748: newer Omnigent servers report each agent's
display cost in a session's tree (``GET /v1/sessions/{id}/agent_costs``) and what
fills the session's context window (``GET /v1/sessions/{id}/context-breakdown``).
The facade serves both for the bound session only, while a native view asks,
keeps Omnigent's meaning of every figure, and answers older servers in the way
the native client already treats as "no breakdown".
"""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.helpers.omnigent_breakdowns import (
    BreakdownProvider,
    measured_breakdown,
    unmeasured_breakdown,
)
from tests.helpers.omnigent_transcript import TranscriptProvider
from tests.unit.api.routers.test_omnigent_workflow_chat import (
    _CHAT_BINDING_ID,
    _PROVIDER_SESSION_ID,
    _build,
    _FakeStore,
    _live_chat,
    _path,
    _production_proxy,
    _row,
    _save_transcript,
    _saved_chat,
    _saved_row,
    _without,
)

_COSTS = f"v1/sessions/{_CHAT_BINDING_ID}/agent_costs"
_CONTEXT = f"v1/sessions/{_CHAT_BINDING_ID}/context-breakdown"
_AGENTS = f"v1/sessions/{_CHAT_BINDING_ID}/child_sessions"


def _provider(**kwargs: Any) -> BreakdownProvider:
    return BreakdownProvider(_PROVIDER_SESSION_ID, **kwargs)


def _chat(
    provider: BreakdownProvider,
    *,
    row: Any = None,
    store: _FakeStore | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> TestClient:
    """Open the chat of a running session whose provider is ``provider``."""

    return _build(
        proxy=_production_proxy(transport or provider.transport()),
        store=store or _FakeStore(row=row if row is not None else _row()),
    )[0]


def _private(response: httpx.Response, *values: str) -> None:
    for value in (_PROVIDER_SESSION_ID, *values):
        assert value not in response.text


class _CostView:
    """The native client's cost read, as ``fetchAgentCosts`` makes it.

    Copied from ``web/src/hooks/useAgentCosts.ts`` and ``isStaleCursorResponse``
    in ``web/src/hooks/useChildSessions.ts`` at Omnigent 473e54087: a first-page
    404 means the server gives no breakdown, a 400 whose ``error.code`` is
    ``stale_cursor`` on a later page restarts the walk once, and any other
    failure throws.
    """

    def __init__(self, client: TestClient, *, page_size: int = 1000) -> None:
        self._client = client
        self._page_size = str(page_size)
        self.pages = 0
        self.restarts = 0

    def _stale(self, response: httpx.Response) -> bool:
        if response.status_code != 400:
            return False
        try:
            body = response.json()
        except ValueError:
            return False
        error = body.get("error") if isinstance(body, dict) else None
        return isinstance(error, dict) and error.get("code") == "stale_cursor"

    def load(self) -> dict[str, tuple[float | None, bool]] | None:
        costs: dict[str, tuple[float | None, bool]] = {}
        after: str | None = None
        restarted = False
        for _ in range(100):
            params = {"limit": self._page_size}
            if after is not None:
                params["after"] = after
            response = self._client.get(_path(_COSTS), params=params)
            self.pages += 1
            _private(response)
            if response.status_code == 404 and after is None:
                return None
            if after is not None and not restarted and self._stale(response):
                self.restarts += 1
                costs, after, restarted = {}, None, True
                continue
            if not 200 <= response.status_code < 300:
                raise RuntimeError(f"{response.status_code}: {response.text}")
            page = response.json()
            for row in page["data"]:
                estimated = row.get("cost_usd") is None and isinstance(
                    row.get("estimated_cost_usd"), (int, float)
                )
                costs[row["id"]] = (
                    row.get("estimated_cost_usd") if estimated else row.get("cost_usd"),
                    estimated,
                )
            if not (page["has_more"] and page["last_id"]):
                return costs
            after = page["last_id"]
        raise AssertionError("the cost walk never ended")


def _label(cost: tuple[float | None, bool] | None) -> str | None:
    """``agentCostLabel``: no label for an unknown cost, ``~`` for an estimate."""

    if cost is None or not isinstance(cost[0], (int, float)):
        return None
    return f"{'~' if cost[1] else ''}${cost[0]:.2f}"


def _context_view(body: dict[str, Any]) -> dict[str, Any]:
    """The native tray's model, as ``getSessionContextBreakdown`` builds it."""

    measured = body.get("measured")
    return {
        "measured": (
            {
                "totalTokens": measured["total_tokens"],
                "contextWindow": measured.get("context_window"),
            }
            if measured
            else None
        ),
        "categories": [
            {
                "kind": row["kind"],
                "tokens": row.get("tokens"),
                "source": row["source"],
                "origin": row.get("origin") or "server",
                "count": row.get("count"),
                "detail": row.get("detail"),
            }
            for row in body.get("categories") or []
        ],
        "estimatesExceedMeasured": body.get("estimates_exceed_measured") or False,
        "attachments": [
            {
                "fileId": row.get("file_id"),
                "filename": row.get("filename"),
                "contentType": row.get("content_type"),
                "bytes": row.get("bytes"),
                "delivery": row["delivery"],
                "estimatedTokens": row.get("estimated_tokens"),
            }
            for row in body.get("attachments") or []
        ],
    }


def _nested_tree(provider: BreakdownProvider) -> dict[str, str]:
    """Root $1.00 with a priced child and grandchild, an estimate and an unknown."""

    provider.price(_PROVIDER_SESSION_ID, 1.0)
    provider.spawn("conv_writer", priced=0.5)
    provider.spawn("conv_writer_helper", parent="conv_writer", priced=0.25)
    provider.spawn("conv_claude_task")
    provider.report_estimate(_PROVIDER_SESSION_ID, "conv_claude_task", 0.1)
    provider.spawn("conv_unpriced")
    return {
        "writer": "conv_writer",
        "helper": "conv_writer_helper",
        "estimated": "conv_claude_task",
        "unknown": "conv_unpriced",
    }


# --- Costs over several pages of a nested tree (AC1) -----------------------------


def test_cost_view_keeps_subtree_totals_estimates_and_unknowns_apart() -> None:
    provider = _provider()
    tree = _nested_tree(provider)
    client = _chat(provider)
    agents = client.get(_path(_AGENTS))
    assert agents.status_code == 200, agents.text

    view = _CostView(client, page_size=2)
    costs = view.load()

    assert costs is not None
    assert view.pages == 3
    # The Agents list and the cost rows name each direct child the same way.
    listed = [row["id"] for row in agents.json()["data"]]
    assert len(listed) == 3
    assert set(listed) < set(costs)
    shown = dict(zip(["root", *tree], costs.values(), strict=True))
    assert list(costs)[0] == _CHAT_BINDING_ID
    assert shown == {
        # The root's total already includes every priced sub-agent once.
        "root": (1.75, False),
        "writer": (0.75, False),
        "helper": (0.25, False),
        # An ancestor's estimate, which the root's total already includes.
        "estimated": (0.1, True),
        # Unknown pricing stays unknown: no zero, no label.
        "unknown": (None, False),
    }
    assert [_label(cost) for cost in shown.values()] == [
        "$1.75",
        "$0.75",
        "$0.25",
        "~$0.10",
        None,
    ]
    # Nothing was added together: each figure is Omnigent's own.
    upstream = {row["id"]: row["cost_usd"] for row in provider.costs()}
    assert shown["root"][0] == upstream[_PROVIDER_SESSION_ID]
    assert sum(cost for cost, _ in shown.values() if cost) != shown["root"][0]
    # One upstream read per page, always of the whole small tree.
    assert provider.cost_requests() == [{"limit": "1000"}] * 3


def test_unpriced_tree_answers_null_never_zero() -> None:
    provider = _provider()
    provider.spawn("conv_a")
    client = _chat(provider)

    response = client.get(_path(_COSTS))

    assert response.status_code == 200, response.text
    rows = response.json()["data"]
    assert [row["cost_usd"] for row in rows] == [None, None]
    assert [row["estimated_cost_usd"] for row in rows] == [None, None]
    assert '"cost_usd":null' in response.text.replace(" ", "")


def test_an_estimate_is_kept_only_for_an_agent_without_a_priced_total() -> None:
    provider = _provider()
    provider.costs_body = {
        "object": "list",
        "data": [
            {"id": _PROVIDER_SESSION_ID, "cost_usd": 0.4, "estimated_cost_usd": 0.3},
            {"id": "conv_child", "cost_usd": None, "estimated_cost_usd": 0.2},
        ],
        "first_id": _PROVIDER_SESSION_ID,
        "last_id": "conv_child",
        "has_more": False,
    }

    rows = _chat(provider).get(_path(_COSTS)).json()["data"]

    assert [(row["cost_usd"], row["estimated_cost_usd"]) for row in rows] == [
        (0.4, None),
        (None, 0.2),
    ]


def test_a_tree_past_one_omnigent_page_is_read_whole() -> None:
    provider = _provider()
    provider.price(_PROVIDER_SESSION_ID, 0.01)
    for index in range(1_200):
        parent = f"conv_lead_{index // 100}" if index >= 12 else None
        agent = f"conv_lead_{index}" if index < 12 else f"conv_worker_{index}"
        provider.spawn(agent, parent=parent, priced=0.01 if index % 3 else None)
    client = _chat(provider)

    view = _CostView(client)
    costs = view.load()

    assert costs is not None
    assert view.pages == 2
    assert len(costs) == 1_201
    upstream = provider.costs()
    assert costs[_CHAT_BINDING_ID][0] == upstream[0]["cost_usd"]
    assert [cost for cost, _ in costs.values()].count(None) == sum(
        row["cost_usd"] is None for row in upstream
    )
    # Each browser page read Omnigent's two pages, continuing by provider id.
    requests = provider.cost_requests()
    assert [request.get("after") for request in requests] == [
        None,
        upstream[999]["id"],
    ] * 2


def test_a_stale_cursor_answers_as_omnigent_does() -> None:
    provider = _provider()
    _nested_tree(provider)
    client = _chat(provider)
    first = client.get(_path(_COSTS), params={"limit": "2"}).json()
    # The tree outgrows one read while the view is paging.
    provider.read_cap = 3

    stale = client.get(_path(_COSTS), params={"limit": "2", "after": first["last_id"]})

    # The native client looks for this code in a 400 answer.
    assert stale.status_code == 400, stale.text
    assert stale.json()["error"]["code"] == "stale_cursor"
    _private(stale)


def test_a_walk_whose_tree_outgrows_the_read_restarts_once_and_shows_nothing() -> None:
    provider = _provider()
    _nested_tree(provider)
    reads = {"count": 0}
    base = provider.transport()

    async def outgrow_after_first_page(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/agent_costs"):
            reads["count"] += 1
            if reads["count"] == 2:
                provider.read_cap = 3
        return await base.handle_async_request(request)

    client = _chat(provider, transport=httpx.MockTransport(outgrow_after_first_page))
    view = _CostView(client, page_size=2)

    costs = view.load()

    # The oversized tree reports no costs, and the view shows none, not zeros.
    assert costs == {}
    assert view.restarts == 1
    assert view.pages == 3


def test_an_unknown_cursor_is_stale_and_a_malformed_one_is_refused() -> None:
    provider = _provider()
    _nested_tree(provider)
    client = _chat(provider)

    unknown = client.get(_path(_COSTS), params={"after": "child_" + "0" * 32})
    malformed = client.get(_path(_COSTS), params={"after": "conv_writer"})

    assert unknown.status_code == 400, unknown.text
    assert unknown.json()["error"]["code"] == "stale_cursor"
    assert malformed.status_code == 400, malformed.text
    assert malformed.json()["detail"]["code"] == "omnigent_chat_malformed_payload"
    assert len(provider.cost_requests()) == 1


def test_an_oversized_tree_stays_empty() -> None:
    provider = _provider()
    provider.read_cap = 3
    for index in range(5):
        provider.spawn(f"conv_{index}", priced=1.0)

    response = _chat(provider).get(_path(_COSTS))

    assert response.status_code == 200, response.text
    assert response.json() == {
        "object": "list",
        "data": [],
        "first_id": None,
        "last_id": None,
        "has_more": False,
    }


def test_a_tree_that_changes_between_omnigent_pages_is_not_half_shown(
    monkeypatch,
) -> None:
    monkeypatch.setattr("moonmind.omnigent.session_breakdowns.AGENT_COST_PAGE_LIMIT", 2)
    provider = _provider()
    _nested_tree(provider)
    reads = {"count": 0}
    base = provider.transport()

    async def outgrow_mid_walk(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/agent_costs"):
            reads["count"] += 1
            if reads["count"] == 2:
                provider.read_cap = 3
        return await base.handle_async_request(request)

    client = _chat(provider, transport=httpx.MockTransport(outgrow_mid_walk))

    response = client.get(_path(_COSTS))

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "omnigent_chat_breakdown_unavailable"


def test_descendant_costs_need_permission_to_see_sub_agents() -> None:
    provider = _provider()
    _nested_tree(provider)
    client = _chat(provider, row=_without("viewSubagents", _row()))

    response = client.get(_path(_COSTS))

    assert response.status_code == 200, response.text
    body = response.json()
    # The session's own total is still the figure its snapshot shows.
    assert body["data"] == [
        {"id": _CHAT_BINDING_ID, "cost_usd": 1.75, "estimated_cost_usd": None}
    ]
    assert body["first_id"] == body["last_id"] == _CHAT_BINDING_ID
    assert "child_" not in response.text


def test_cost_rows_differ_by_binding_and_never_name_provider_sessions() -> None:
    provider = _provider()
    tree = _nested_tree(provider)

    first = _chat(provider).get(_path(_COSTS))
    other = _chat(provider, row=_row(chat_binding_id="brs-2")).get(
        _path("v1/sessions/brs-2/agent_costs", binding="brs-2")
    )

    assert first.status_code == other.status_code == 200
    _private(first, *tree.values())
    _private(other, *tree.values())
    ids = [row["id"] for row in first.json()["data"]]
    other_ids = [row["id"] for row in other.json()["data"]]
    assert ids[0] == _CHAT_BINDING_ID and other_ids[0] == "brs-2"
    assert not set(ids[1:]) & set(other_ids[1:])


@pytest.mark.parametrize(
    "malformed",
    [
        ["not", "a", "page"],
        {"object": "list", "data": {"id": "x"}, "has_more": False},
        {"object": "list", "data": [{"cost_usd": 1.0}], "has_more": False},
        {"object": "list", "data": [{"id": "x", "cost_usd": "1.0"}], "has_more": False},
        {"object": "list", "data": [{"id": "x", "cost_usd": True}], "has_more": False},
        {"object": "list", "data": [{"id": "x", "cost_usd": -1.0}], "has_more": False},
        {"object": "list", "data": [{"id": "x"}, {"id": "x"}], "has_more": False},
        {"object": "list", "data": [], "has_more": "no"},
        {"object": "list", "data": [{"id": "x"}], "has_more": True, "last_id": None},
    ],
)
def test_a_malformed_cost_page_is_unavailable_not_empty(malformed) -> None:
    provider = _provider()
    provider.costs_body = malformed

    response = _chat(provider).get(_path(_COSTS))

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "omnigent_chat_breakdown_unavailable"


@pytest.mark.parametrize(
    "query",
    [
        {"limit": "0"},
        {"limit": "1001"},
        {"limit": "ten"},
        {"limit": " 5"},
        {"after": _PROVIDER_SESSION_ID},
        {"after": "child_" + "A" * 32},
        {"after": "child_" + "0" * 31},
    ],
)
def test_cost_query_outside_omnigent_read_is_rejected_before_forwarding(
    query,
) -> None:
    provider = _provider()

    response = _chat(provider).get(_path(_COSTS), params=query)

    assert response.status_code == 400, response.text
    assert response.json()["detail"]["code"] == "omnigent_chat_malformed_payload"
    assert provider.requests == []


def test_a_repeated_cost_query_value_is_refused() -> None:
    provider = _provider()

    response = _chat(provider).get(_path(f"{_COSTS}?limit=2&limit=3"))

    assert response.status_code == 400, response.text
    assert provider.requests == []


# --- What fills the context window (AC2) -----------------------------------------


def test_measured_breakdown_keeps_every_figure_and_label() -> None:
    provider = _provider()
    client = _chat(provider)

    response = client.get(_path(_CONTEXT))

    assert response.status_code == 200, response.text
    _private(response)
    expected = measured_breakdown(_PROVIDER_SESSION_ID)
    expected["session_id"] = _CHAT_BINDING_ID
    assert response.json() == expected
    view = _context_view(response.json())
    assert view["measured"] == {"totalTokens": 48_200, "contextWindow": 200_000}
    sources = {row["kind"]: row["source"] for row in view["categories"]}
    assert sources["free"] == "measured"
    assert sources["history"] == sources["other"] == "estimated"
    assert sources["tools"] == "unknown"
    free = view["categories"][-1]
    assert free["tokens"] == 200_000 - 48_200
    # The tray reads on open only, once.
    assert provider.context_requests() == [{}]


def test_unmeasured_breakdown_has_no_remainder_or_free_space() -> None:
    provider = _provider()
    provider.breakdown = unmeasured_breakdown(_PROVIDER_SESSION_ID)

    response = _chat(provider).get(_path(_CONTEXT))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["measured"] is None
    assert [row["kind"] for row in body["categories"]] == ["system_prompt", "history"]
    # A row without a figure stays without one.
    assert body["categories"][1]["tokens"] is None
    assert body["categories"][1]["source"] == "unknown"


def test_partial_breakdown_keeps_high_estimates_and_an_unknown_window() -> None:
    provider = _provider()
    breakdown = measured_breakdown(_PROVIDER_SESSION_ID)
    breakdown["measured"] = {"total_tokens": 20_000}
    breakdown["estimates_exceed_measured"] = True
    breakdown["categories"] = [
        {"kind": "history", "tokens": 30_000, "source": "estimated", "count": 24},
        {
            "kind": "message",
            "tokens": 900,
            "source": "estimated",
            "origin": "runner",
        },
        {
            "kind": "other",
            "tokens": 0,
            "source": "estimated",
            "detail": "The estimates above add up to more than the last measured total",
        },
    ]
    del breakdown["attachments"]
    provider.breakdown = breakdown

    response = _chat(provider).get(_path(_CONTEXT))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["measured"] == {"total_tokens": 20_000, "context_window": None}
    assert body["estimates_exceed_measured"] is True
    assert body["attachments"] == []
    assert [row["kind"] for row in body["categories"]] == [
        "history",
        "message",
        "other",
    ]
    assert body["categories"][1]["origin"] == "runner"
    assert body["categories"][2]["tokens"] == 0
    assert "free" not in response.text


def test_attachment_names_need_permission_to_read_resources() -> None:
    provider = _provider()
    breakdown = provider.breakdown
    breakdown["categories"][0]["detail"] = f"Instructions of {_PROVIDER_SESSION_ID}"
    breakdown["attachments"][0]["filename"] = f"{_PROVIDER_SESSION_ID}-report.png"

    allowed = _chat(provider).get(_path(_CONTEXT))
    withheld = _chat(provider, row=_without("readResources", _row())).get(
        _path(_CONTEXT)
    )

    assert allowed.status_code == withheld.status_code == 200
    _private(allowed)
    _private(withheld, "file_report", "spec.pdf", "report.png")
    assert allowed.json()["categories"][0]["detail"] == (
        f"Instructions of {_CHAT_BINDING_ID}"
    )
    assert [row["file_id"] for row in allowed.json()["attachments"]] == [
        "file_report",
        "file_spec",
    ]
    assert allowed.json()["attachments"][0]["filename"] == (
        f"{_CHAT_BINDING_ID}-report.png"
    )
    assert [
        (row["file_id"], row["filename"], row["bytes"], row["delivery"])
        for row in withheld.json()["attachments"]
    ] == [(None, None, 48_000, "inline"), (None, None, 210_000, "inline")]


@pytest.mark.parametrize(
    "change",
    [
        lambda body: body.update(session_id="conv_other"),
        lambda body: body["categories"][0].update(source="guessed"),
        lambda body: body["categories"][0].update(kind="Not A Kind"),
        lambda body: body["categories"][0].update(tokens=-1),
        lambda body: body["categories"][0].update(tokens="3100"),
        lambda body: body["attachments"][0].update(delivery="emailed"),
        lambda body: body.pop("bytes_per_token"),
        lambda body: body.update(measured={"context_window": 10}),
        lambda body: body.update(estimates_exceed_measured="no"),
    ],
)
def test_a_malformed_breakdown_is_unavailable_not_empty(change) -> None:
    provider = _provider()
    breakdown = copy.deepcopy(provider.breakdown)
    change(breakdown)
    provider.breakdown = breakdown

    response = _chat(provider).get(_path(_CONTEXT))

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "omnigent_chat_breakdown_unavailable"
    _private(response, "conv_other")


# --- Older servers and failed reads (R6) -----------------------------------------


def test_bundled_server_has_no_breakdown_and_chat_is_unchanged() -> None:
    provider = _provider(supported=False)
    client = _chat(provider)

    view = _CostView(client)
    costs = view.load()
    context = client.get(_path(_CONTEXT))
    snapshot = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}"))

    # A first-page 404 is the native client's final "no breakdown".
    assert costs is None
    assert view.pages == 1
    assert context.status_code == 404, context.text
    assert context.json()["detail"]["code"] == "omnigent_chat_breakdown_unsupported"
    assert snapshot.status_code == 200, snapshot.text
    assert [path.rsplit("/", 1)[-1] for path, _ in provider.requests] == [
        "agent_costs",
        "context-breakdown",
        _PROVIDER_SESSION_ID,
    ]


@pytest.mark.parametrize("route", [_COSTS, _CONTEXT])
@pytest.mark.parametrize("upstream", [500, 403, 422, 409])
def test_a_failed_read_is_unavailable(route, upstream) -> None:
    provider = _provider()
    provider.costs_status = provider.context_status = upstream
    provider.costs_body = provider.context_body = {
        "error": {"code": "internal", "message": _PROVIDER_SESSION_ID}
    }

    response = _chat(provider).get(_path(route))

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "omnigent_chat_breakdown_unavailable"
    _private(response)


@pytest.mark.parametrize("route", [_COSTS, _CONTEXT])
def test_a_stalled_server_is_unavailable_after_one_bounded_read(
    route, monkeypatch
) -> None:
    monkeypatch.setattr(
        "moonmind.omnigent.bridge_proxy.BREAKDOWN_READ_TIMEOUT_SECONDS", 0.05
    )
    started: list[str] = []

    async def stall(request: httpx.Request) -> httpx.Response:
        started.append(request.url.path)
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    client = _chat(_provider(), transport=httpx.MockTransport(stall))

    response = client.get(_path(route))

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "omnigent_chat_breakdown_unavailable"
    assert len(started) == 1


def _send_and_leave(route: str) -> tuple[list[str], list[int]]:
    """Ask for ``route``, then close the browser connection while Omnigent reads."""

    started = asyncio.Event()
    cancelled: list[str] = []

    async def read(request: httpx.Request) -> httpx.Response:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(request.url.path)
            raise
        raise AssertionError("unreachable")

    app = _build(proxy=_production_proxy(httpx.MockTransport(read)))[0].app
    path = _path(route)
    left = asyncio.Event()
    statuses: list[int] = []

    asked: list[bool] = []

    async def receive() -> dict[str, Any]:
        if not asked:
            asked.append(True)
            return {"type": "http.request", "body": b"", "more_body": False}
        await left.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    async def run() -> None:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"testserver")],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
        }
        handled = asyncio.create_task(app(scope, receive, send))
        await asyncio.wait_for(started.wait(), 2)
        left.set()
        await asyncio.wait_for(handled, 2)

    asyncio.run(run())
    return cancelled, statuses


@pytest.mark.parametrize("route", [_COSTS, _CONTEXT])
def test_switching_away_cancels_the_omnigent_read(route) -> None:
    cancelled, statuses = _send_and_leave(route)

    # The read stopped with the browser, well before its own time limit.
    assert len(cancelled) == 1
    assert cancelled[0].endswith(route.rsplit("/", 1)[-1])
    assert statuses in ([], [499])


# --- Access (AC2 cross-binding denial and revocation) ----------------------------


@pytest.mark.parametrize("route", [_COSTS, _CONTEXT])
def test_breakdowns_need_transcript_permission(route) -> None:
    provider = _provider()
    client = _chat(provider, row=_without("viewTranscript", _row()))

    response = client.get(_path(route))

    assert response.status_code == 403, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "omnigent_chat_operation_denied"
    assert detail["requiredCapability"] == "viewTranscript"
    assert provider.requests == []


@pytest.mark.parametrize("route", [_COSTS, _CONTEXT])
@pytest.mark.parametrize("revocation", ["capability", "caller"])
def test_revoked_access_stops_the_next_read(route, revocation) -> None:
    provider = _provider()
    _nested_tree(provider)
    revoked = (
        _without("viewTranscript", _row())
        if revocation == "capability"
        else _row(metadata_={**_row().metadata_, "callerAuthorities": {}})
    )
    client = _chat(provider, store=_FakeStore(rows_by_call=[_row(), revoked]))

    assert client.get(_path(route)).status_code == 200
    asked_before = len(provider.requests)
    response = client.get(_path(route))

    assert response.status_code in {403, 404}, response.text
    assert response.json()["detail"]["code"] in {
        "omnigent_chat_operation_denied",
        "omnigent_chat_binding_unknown",
    }
    assert "cost_usd" not in response.text and "categories" not in response.text
    assert len(provider.requests) == asked_before


@pytest.mark.parametrize("suffix", ["agent_costs", "context-breakdown"])
@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("v1/sessions/brs-2/{suffix}", {}),
        (f"v1/sessions/{_PROVIDER_SESSION_ID}/{{suffix}}", {}),
        (f"v1/sessions/{_CHAT_BINDING_ID}/{{suffix}}", {"session_id": "brs-2"}),
    ],
)
def test_another_session_is_never_read(suffix, path, params) -> None:
    provider = _provider()

    response = _chat(provider).get(_path(path.format(suffix=suffix)), params=params)

    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] in {
        "omnigent_chat_session_substitution",
        "omnigent_chat_identity_substitution",
    }
    assert provider.requests == []


def test_another_binding_is_denied_the_bound_session() -> None:
    provider = _provider()
    other = _chat(provider, row=_row(chat_binding_id="brs-2"))

    for route in (_COSTS, _CONTEXT):
        crossed = other.get(_path(route, binding="brs-2"))
        assert crossed.status_code == 403, crossed.text
        assert crossed.json()["detail"]["code"] == "omnigent_chat_session_substitution"
    assert provider.requests == []


@pytest.mark.parametrize("route", [_COSTS, _CONTEXT])
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_breakdowns_are_read_only(route, method) -> None:
    provider = _provider()

    response = _chat(provider).request(method, _path(route), json={})

    assert response.status_code == 404, response.text
    assert response.json()["detail"]["code"] == "omnigent_chat_route_not_allowlisted"
    assert provider.requests == []


# --- Ended and unstarted sessions --------------------------------------------------


@pytest.mark.parametrize("route", [_COSTS, _CONTEXT])
def test_session_that_has_not_started_has_no_breakdown_yet(route) -> None:
    provider = _provider()

    response = _chat(provider, row=_row(omnigent_session_id="")).get(_path(route))

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "omnigent_chat_session_not_ready"
    assert provider.requests == []


@pytest.mark.parametrize("route", [_COSTS, _CONTEXT])
def test_ended_session_whose_provider_session_is_gone_has_expired(
    route, monkeypatch, tmp_path: Path
) -> None:
    transcript = TranscriptProvider(_PROVIDER_SESSION_ID, 2)
    client = _saved_chat(
        monkeypatch, tmp_path, _saved_row(_save_transcript(transcript, tmp_path))
    )

    response = client.get(_path(route))
    snapshot = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}"))

    assert response.status_code == 410, response.text
    assert response.json()["detail"]["code"] == "omnigent_chat_breakdown_expired"
    assert snapshot.status_code == 200, snapshot.text


@pytest.mark.parametrize("route", [_COSTS, _CONTEXT])
def test_ended_session_reads_omnigent_while_it_still_has_the_session(route) -> None:
    provider = _provider()
    _nested_tree(provider)

    response = _chat(provider, row=_row(status="completed")).get(_path(route))

    assert response.status_code == 200, response.text
    _private(response)


# --- Ordinary chat never reads them (AC2 hidden views) -----------------------------


class _Upstream:
    """One newer Omnigent that has the transcript routes and both breakdowns."""

    def __init__(self) -> None:
        self.session_id = _PROVIDER_SESSION_ID
        self.transcript = TranscriptProvider(_PROVIDER_SESSION_ID, 3)
        self.breakdowns = _provider()
        self.paths: list[str] = []

    def answer(self, url: str) -> tuple[int, Any]:
        parts = urlsplit(url)
        self.paths.append(parts.path)
        if parts.path.endswith(
            ("/agent_costs", "/context-breakdown", "/child_sessions")
        ):
            return self.breakdowns.answer(parts.path, dict(parse_qsl(parts.query)))
        if parts.path == "/v1/info":
            return 200, {"accounts_enabled": True, "single_user": False}
        return self.transcript.answer(url)

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            status, body = self.answer(str(request.url))
            return httpx.Response(status, json=body)

        return httpx.MockTransport(handle)


def test_opening_ordinary_chat_reads_no_costs_or_context(monkeypatch) -> None:
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge._BRIDGE_STREAM_MAX_IDLE_POLLS", 1
    )
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge._BRIDGE_STREAM_POLL_SECONDS", 0
    )
    upstream = _Upstream()
    client = _live_chat(monkeypatch, upstream)

    for route in (
        "health",
        "v1/info",
        "v1/me",
        "v1/harnesses",
        "v1/sessions",
        f"v1/sessions/{_CHAT_BINDING_ID}",
        f"v1/sessions/{_CHAT_BINDING_ID}/agent",
        f"v1/sessions/{_CHAT_BINDING_ID}/resources/environments/default",
        f"v1/sessions/{_CHAT_BINDING_ID}/items?order=desc&limit=20",
        _AGENTS,
        f"v1/sessions/{_CHAT_BINDING_ID}/stream",
    ):
        response = client.get(_path(route))
        assert response.status_code == 200, (route, response.text)

    info = client.get(_path("v1/info")).json()
    # The native cost view stays off: its whole Session Overview is unreviewed.
    assert "features" not in info
    assert upstream.paths
    assert not [
        path
        for path in upstream.paths
        if path.endswith(("/agent_costs", "/context-breakdown"))
    ]
