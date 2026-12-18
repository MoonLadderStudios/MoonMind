"""What Workflow Chat shows of an Omnigent session's agent costs and context window.

Newer Omnigent servers report the display cost of each agent in a session's
tree (``GET /v1/sessions/{id}/agent_costs``) and estimate what fills the
session's context window (``GET /v1/sessions/{id}/context-breakdown``). The
bundled Omnigent has neither route, and a server without one answers 404.

Both are display figures, and they keep Omnigent's meaning here. An agent's
``cost_usd`` is its priced subtree total, which already includes its
sub-agents, so rows are never added together. ``estimated_cost_usd`` is an
ancestor's transcript estimate that the ancestor's total already includes; it
is kept only for an agent without a priced total. A null stays null, never
zero, and a tree too large for one Omnigent read reports no costs at all.
Context rows say whether each figure is measured, estimated or unknown. None of
it is a charge or remaining account quota.

Pages are parsed through strict models: one that does not parse is
unavailable, never empty.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from moonmind.omnigent.child_sessions import (
    CHAT_CHILD_SESSION_ID,
    chat_child_session_id,
)

# One Omnigent read; MoonMind does not retry it.
BREAKDOWN_READ_TIMEOUT_SECONDS = 5
# Omnigent's largest page. A tree within its read cap (the session and 2,000
# sub-agents) fits in three.
AGENT_COST_PAGE_LIMIT = 1000
AGENT_COST_MAX_PAGES = 3
# The browser's page: Omnigent's own default and range.
_COST_PAGE_DEFAULT = 100
_COST_PAGE_MAX = 1000


class BreakdownQueryError(ValueError):
    """A cost read names something outside Omnigent's own query."""


def agent_cost_query(
    params: Iterable[tuple[str, str]], *, chat_binding_id: str
) -> tuple[int, str | None]:
    """Return the page size and cursor of a browser's cost read.

    Only ``limit`` and ``after`` are read; other names are ignored. ``after``
    must be an agent id this view showed: the binding id or a child's id.
    """

    seen: dict[str, str] = {}
    for name, value in params:
        if name not in ("limit", "after"):
            continue
        if name in seen:
            raise BreakdownQueryError(f"{name} is given more than once")
        seen[name] = value
    limit = _COST_PAGE_DEFAULT
    if "limit" in seen:
        value = seen["limit"]
        if not (value.isascii() and value.isdigit() and len(value) <= 4) or not (
            1 <= int(value) <= _COST_PAGE_MAX
        ):
            raise BreakdownQueryError("limit must be a number from 1 to 1000")
        limit = int(value)
    after = seen.get("after")
    if (
        after is not None
        and after != chat_binding_id
        and not CHAT_CHILD_SESSION_ID.fullmatch(after)
    ):
        raise BreakdownQueryError("after must name an agent this view showed")
    return limit, after


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")


class _AgentCost(_Strict):
    id: str = Field(min_length=1)
    cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    estimated_cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class _AgentCostPage(_Strict):
    data: list[_AgentCost]
    last_id: str | None = None
    has_more: bool = False


async def read_agent_cost_tree(
    read_page: Callable[[int, str | None], Awaitable[Any]],
) -> list[dict[str, Any]] | None:
    """Read a session's whole cost tree from Omnigent, in tree order.

    ``read_page(limit, after)`` makes one Omnigent read, and its errors pass
    through. ``None`` means a page did not parse, named an agent twice, or the
    tree needed more than ``AGENT_COST_MAX_PAGES`` pages.
    """

    rows: dict[str, dict[str, Any]] = {}
    after: str | None = None
    for _ in range(AGENT_COST_MAX_PAGES):
        try:
            page = _AgentCostPage.model_validate(
                await read_page(AGENT_COST_PAGE_LIMIT, after)
            )
        except ValidationError:
            return None
        for row in page.data:
            if row.id in rows:
                return None
            rows[row.id] = row.model_dump()
        if not page.has_more:
            return list(rows.values())
        if not page.last_id:
            return None
        after = page.last_id
    return None


def chat_agent_costs(
    rows: Iterable[Mapping[str, Any]],
    *,
    provider_session_id: str,
    chat_binding_id: str,
    show_subagents: bool,
    limit: int,
    after: str | None,
) -> dict[str, Any] | None:
    """Return the cost page Chat shows, or ``None`` when ``after`` is not shown.

    The session is named by the binding id and each sub-agent by the id the
    Agents list gives it. Sub-agents are left out without ``show_subagents``;
    the session's own total still includes them, as its snapshot does.
    """

    shown: list[dict[str, Any]] = []
    for row in rows:
        if row["id"] == provider_session_id:
            agent = chat_binding_id
        elif show_subagents:
            agent = chat_child_session_id(chat_binding_id, row["id"])
        else:
            continue
        cost = row["cost_usd"]
        shown.append(
            {
                "id": agent,
                "cost_usd": cost,
                "estimated_cost_usd": (
                    row["estimated_cost_usd"] if cost is None else None
                ),
            }
        )
    start = 0
    if after is not None:
        position = next(
            (index for index, row in enumerate(shown) if row["id"] == after), None
        )
        if position is None:
            return None
        start = position + 1
    window = shown[start : start + limit]
    return {
        "object": "list",
        "data": window,
        "first_id": window[0]["id"] if window else None,
        "last_id": window[-1]["id"] if window else None,
        "has_more": start + limit < len(shown),
    }


class _Measured(_Strict):
    total_tokens: int = Field(ge=0)
    context_window: int | None = Field(default=None, ge=0)


class _Category(_Strict):
    kind: str = Field(pattern=r"^[a-z][a-z_]{0,31}$")
    tokens: int | None = Field(default=None, ge=0)
    source: Literal["measured", "estimated", "unknown"]
    origin: Literal["runner", "server"] = "server"
    count: int | None = Field(default=None, ge=0)
    detail: str | None = None


class _Attachment(_Strict):
    file_id: str | None = None
    filename: str | None = None
    content_type: str | None = None
    bytes: int | None = Field(default=None, ge=0)
    delivery: Literal["inline", "workspace", "missing"]
    estimated_tokens: int | None = Field(default=None, ge=0)


class _ContextBreakdown(_Strict):
    session_id: str
    measured: _Measured | None = None
    categories: list[_Category] = Field(default_factory=list)
    estimates_exceed_measured: bool = False
    attachments: list[_Attachment] = Field(default_factory=list)
    bytes_per_token: int = Field(ge=1)


def chat_context_breakdown(
    body: Any,
    *,
    provider_session_id: str,
    chat_binding_id: str,
    show_attachments: bool,
) -> dict[str, Any] | None:
    """Return the breakdown Chat shows, or ``None`` when Omnigent's is malformed.

    Without ``show_attachments`` an attachment keeps its type, size and
    delivery but not its file id or name.
    """

    if not isinstance(body, Mapping):
        return None
    try:
        parsed = _ContextBreakdown.model_validate(body)
    except ValidationError:
        return None
    if parsed.session_id != provider_session_id:
        return None

    def shown(text: str | None) -> str | None:
        return text.replace(provider_session_id, chat_binding_id) if text else text

    breakdown = parsed.model_dump()
    breakdown["session_id"] = chat_binding_id
    for category in breakdown["categories"]:
        category["detail"] = shown(category["detail"])
    for attachment in breakdown["attachments"]:
        if show_attachments:
            attachment["filename"] = shown(attachment["filename"])
        else:
            attachment["file_id"] = attachment["filename"] = None
    return breakdown


__all__ = [
    "AGENT_COST_MAX_PAGES",
    "AGENT_COST_PAGE_LIMIT",
    "BREAKDOWN_READ_TIMEOUT_SECONDS",
    "BreakdownQueryError",
    "agent_cost_query",
    "chat_agent_costs",
    "chat_context_breakdown",
    "read_agent_cost_tree",
]
