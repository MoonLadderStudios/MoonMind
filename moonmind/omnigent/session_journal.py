"""What Workflow Chat shows of an Omnigent session's task journal.

Newer Omnigent servers keep a journal of what a session's agent plans and
reports: plans, step statuses and notes. Its live append events are transient,
and a client catches up by reading pages after the last entry it holds. The
bundled Omnigent predates the journal, so the feature exists only when the
server advertises ``session_journal`` in ``GET /v1/info``.

A page is projected through reviewed fields only. Links to Omnigent's saved
workflows and automation occurrences are dropped, and ``dispatch`` and
``dispatch_result`` entries, which name the sessions doing the work, are
withheld. The page's own cursors are kept, so paging continues past a withheld
entry. The statuses describe steps of the agent's own plan, never a MoonMind
step or turn.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

# One journal read. The native client asks for 100 entries or one.
JOURNAL_PAGE_LIMIT = 100
JOURNAL_READ_TIMEOUT_SECONDS = 5
# The kinds a person follows. Omnigent's dispatch entries name other sessions.
_SHOWN_KINDS = frozenset({"plan", "status", "note", "plan_status"})
_ENTRY_ID = re.compile(r"[0-9a-f]{32}")
_STEP_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_COUNT = re.compile(r"[0-9]{1,9}")


class JournalQueryError(ValueError):
    """A journal read names something outside the reviewed query."""


def journal_query(params: Iterable[tuple[str, str]]) -> dict[str, str | int]:
    """Return the upstream query for a browser's journal read.

    Only Omnigent's own read parameters are forwarded; other names are ignored.
    The page size is capped, and a repeated or malformed value is refused.
    """

    seen: dict[str, str] = {}
    for name, value in params:
        if name not in ("limit", "order", "after", "before", "kind", "step"):
            continue
        if name in seen:
            raise JournalQueryError(f"{name} is given more than once")
        seen[name] = value
    query: dict[str, str | int] = {"limit": JOURNAL_PAGE_LIMIT}
    if "limit" in seen:
        if not _COUNT.fullmatch(seen["limit"]) or int(seen["limit"]) < 1:
            raise JournalQueryError("limit must be a positive number")
        query["limit"] = min(int(seen["limit"]), JOURNAL_PAGE_LIMIT)
    if "order" in seen:
        if seen["order"] not in ("asc", "desc"):
            raise JournalQueryError("order must be asc or desc")
        query["order"] = seen["order"]
    for cursor in ("after", "before"):
        if cursor in seen:
            if not _ENTRY_ID.fullmatch(seen[cursor]):
                raise JournalQueryError(f"{cursor} must be a journal entry id")
            query[cursor] = seen[cursor]
    if "kind" in seen:
        if seen["kind"] not in _SHOWN_KINDS:
            raise JournalQueryError("kind is not one that is shown")
        query["kind"] = seen["kind"]
    if "step" in seen:
        if not _STEP_ID.fullmatch(seen["step"]):
            raise JournalQueryError("step must be a plan step id")
        query["step"] = seen["step"]
    return query


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")


class _Author(_Strict):
    type: Literal["agent", "omnigent"]


class _PlanStep(_Strict):
    id: str
    name: str
    goal: str | None = None
    depends_on: list[str] = Field(default_factory=list)


class _PlanContent(_Strict):
    name: str
    source: str
    steps: list[_PlanStep]
    version: int
    graph_revision: str | int | None = None
    description: str | None = None


class _StatusContent(_Strict):
    status: str
    text: str | None = None


class _NoteContent(_Strict):
    body: str


class _RunBoundaryContent(_Strict):
    status: str


_CONTENT: dict[str, type[_Strict]] = {
    "plan": _PlanContent,
    "status": _StatusContent,
    "note": _NoteContent,
    "plan_status": _RunBoundaryContent,
}


class _Entry(_Strict):
    id: str = Field(pattern=_ENTRY_ID.pattern)
    position: int = Field(ge=0)
    created_at: int
    step: str | None = None
    kind: str
    author: dict[str, Any]
    content: dict[str, Any]


class _Page(_Strict):
    data: list[_Entry]
    first_id: str | None = Field(default=None, pattern=_ENTRY_ID.pattern)
    last_id: str | None = Field(default=None, pattern=_ENTRY_ID.pattern)
    has_more: bool


def chat_journal_page(
    page: Any, *, provider_session_id: str, chat_binding_id: str
) -> dict[str, Any] | None:
    """Return the page Chat shows, or ``None`` when Omnigent's page is malformed."""

    def shown(value: Any) -> Any:
        if isinstance(value, str) and provider_session_id:
            return value.replace(provider_session_id, chat_binding_id)
        if isinstance(value, list):
            return [shown(item) for item in value]
        if isinstance(value, dict):
            return {key: shown(item) for key, item in value.items()}
        return value

    if not isinstance(page, Mapping):
        return None
    try:
        parsed = _Page.model_validate(page)
        data = [
            {
                **entry.model_dump(include={"id", "position", "created_at", "step"}),
                "author": _Author.model_validate(entry.author).model_dump(),
                "kind": entry.kind,
                "content": shown(
                    _CONTENT[entry.kind]
                    .model_validate(entry.content)
                    .model_dump(exclude_unset=True)
                ),
            }
            for entry in parsed.data
            if entry.kind in _SHOWN_KINDS
        ]
    except ValidationError:
        return None
    return {
        "object": "list",
        "data": data,
        "first_id": parsed.first_id,
        "last_id": parsed.last_id,
        "has_more": parsed.has_more,
    }


__all__ = [
    "JOURNAL_PAGE_LIMIT",
    "JOURNAL_READ_TIMEOUT_SECONDS",
    "JournalQueryError",
    "chat_journal_page",
    "journal_query",
]
