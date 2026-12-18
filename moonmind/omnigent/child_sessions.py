"""What MoonMind records and shows about the child sessions of one session.

Capture and Workflow Chat share these rules. A child is identified only by the
fields Omnigent reserves for it, never by an id that happens to appear in its
data, and only reviewed summary fields leave the provider's payloads. A summary
is evidence that a child existed; it grants no access to the child.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from typing import Any

from moonmind.utils.logging import redact_sensitive_text

_CHILD_SESSION_EVENT_TYPES = ("session.created", "session.child_session.updated")
# One listing read: a busy session's children, and no longer than Chat or the
# files of a finishing run can wait for them.
CHILD_LISTING_LIMIT = 100
CHILD_LISTING_TIMEOUT_SECONDS = 5
_MAX_SUMMARY_TEXT = 200
_TEXT_FIELDS = ("task_summary", "tool", "session_name", "current_task_status")
_NUMBER_FIELDS = ("created_at", "updated_at", "pending_elicitations_count")
_DETAIL_FIELDS = (*_TEXT_FIELDS, *_NUMBER_FIELDS, "busy", "title", "labels")
_FINAL_TASK_STATUSES = frozenset({"completed", "failed", "cancelled"})
_WRAPPER_LABEL = "omnigent.wrapper"
_UI_AGENT_TITLE_PREFIX = "ui"
# What ``chat_child_session_id`` returns.
CHAT_CHILD_SESSION_ID = re.compile(r"child_[0-9a-f]{32}")


def child_session_from_event(
    event: Mapping[str, Any], *, parent_session_id: str
) -> str | None:
    """Return the child that an event announces or updates for this parent."""

    child = event.get("child_session_id")
    if (
        event.get("type") in _CHILD_SESSION_EVENT_TYPES
        and isinstance(child, str)
        and child not in ("", parent_session_id)
        and event.get("conversation_id") in (None, parent_session_id)
        and event.get("parent_session_id") in (None, parent_session_id)
    ):
        return child
    return None


def delegated_child_sessions(snapshot: Mapping[str, Any]) -> list[str]:
    """Return the sub-agents that a transcript records delegating work to.

    Session snapshots nest an item's fields under ``data``; transcript pages
    return them flat.
    """

    children: dict[str, None] = {}
    for item in snapshot.get("items") or []:
        if not isinstance(item, Mapping):
            continue
        fields = item["data"] if isinstance(item.get("data"), Mapping) else item
        if (
            fields.get("resource_type") == "session"
            and str(fields.get("event_type") or "").startswith("session.subagent.")
            and fields.get("resource_id")
        ):
            children[str(fields["resource_id"])] = None
    return list(children)


def listed_child_sessions(
    page: Any, *, parent_session_id: str, limit: int
) -> tuple[list[Mapping[str, Any]], str | None]:
    """Return a listing's direct children, and why it may lack some of them."""

    rows = page.get("data") if isinstance(page, Mapping) else None
    if not isinstance(rows, list):
        return [], "unrecognized_listing"
    children: dict[str, Mapping[str, Any]] = {}
    for row in rows[:limit]:
        if (
            isinstance(row, Mapping)
            and isinstance(row.get("id"), str)
            and row["id"] not in ("", parent_session_id)
            and row.get("parent_session_id") in (None, parent_session_id)
        ):
            children.setdefault(row["id"], row)
    if page.get("has_more") or len(rows) > limit:
        return list(children.values()), "listing_truncated"
    if len(children) < len(rows):
        return list(children.values()), "unidentified_entry"
    return list(children.values()), None


def child_session_summary(details: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the reviewed fields that identify a child and say how it ended.

    Message previews, error text, labels and the raw title stay out. The session
    name of a sub-agent mirrored from a native CLI is that CLI's own thread id,
    which only the labels reveal, so a name without labels is left out as well.
    """

    fields = dict(details)
    if not fields.get("tool") and isinstance(fields.get("title"), str):
        # Omnigent appends this marker and the child's id when an agent closes it.
        title = fields["title"].partition(":closed:")[0]
        tool, _, name = title.partition(":")
        if tool == _UI_AGENT_TITLE_PREFIX and ":" in name:
            tool, _, name = name.partition(":")
        fields["tool"] = tool
        fields["session_name"] = fields.get("session_name") or name
    labels = fields.get("labels")
    if not isinstance(labels, Mapping) or str(
        labels.get(_WRAPPER_LABEL) or ""
    ).endswith("-subagent"):
        fields["session_name"] = None
    summary: dict[str, Any] = {}
    for key in _TEXT_FIELDS:
        if isinstance(value := fields.get(key), str) and value.strip():
            summary[key] = redact_sensitive_text(value.strip())[:_MAX_SUMMARY_TEXT]
    for key in _NUMBER_FIELDS:
        if isinstance(value := fields.get(key), int) and not isinstance(value, bool):
            summary[key] = value
    if isinstance(fields.get("busy"), bool):
        summary["busy"] = fields["busy"]
    return summary


class ObservedChildSessions:
    """The children that one capture saw, each once, however often it saw them."""

    def __init__(self, parent_session_id: str) -> None:
        self._parent_session_id = parent_session_id
        self._parents: dict[str, str] = {}
        self._sources: dict[str, dict[str, None]] = {}
        self._details: dict[str, dict[str, Any]] = {}

    def __len__(self) -> int:
        return len(self._parents)

    def ids(self) -> list[str]:
        return list(self._parents)

    def observe(
        self,
        child_session_id: str,
        source: str,
        *,
        parent_session_id: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> bool:
        """Record one sighting, and return whether the child is new."""

        if child_session_id == self._parent_session_id:
            return False
        new = child_session_id not in self._parents
        self._parents.setdefault(
            child_session_id, parent_session_id or self._parent_session_id
        )
        self._sources.setdefault(child_session_id, {})[source] = None
        self.describe(child_session_id, details)
        return new

    def observe_events(self, events: Iterable[Mapping[str, Any]]) -> None:
        for event in events:
            if child := child_session_from_event(
                event, parent_session_id=self._parent_session_id
            ):
                details = event.get("child")
                self.observe(
                    child,
                    str(event["type"]),
                    details=details if isinstance(details, Mapping) else None,
                )

    def describe(
        self, child_session_id: str, details: Mapping[str, Any] | None
    ) -> None:
        """Add what a later sighting says; an unknown value replaces nothing."""

        known = self._details.setdefault(child_session_id, {})
        for key in _DETAIL_FIELDS:
            value = (details or {}).get(key)
            if key == "labels" and isinstance(value, Mapping):
                # A label can mark the name as a vendor's thread id for good.
                known[key] = {**known.get(key, {}), **value}
            elif value is not None and key != "labels":
                known[key] = value

    def evidence(self, child_session_id: str) -> dict[str, Any]:
        return {
            "childSessionId": child_session_id,
            "parentSessionId": self._parents[child_session_id],
            "observedIn": list(self._sources[child_session_id]),
            "summary": child_session_summary(self._details[child_session_id]),
        }


def live_child_sessions(
    page: Any, *, parent_session_id: str, limit: int
) -> tuple[list[dict[str, Any]], bool] | None:
    """Return a running session's children and whether the list lacks some.

    None means that Omnigent did not answer with a listing.
    """

    rows, gap = listed_child_sessions(
        page, parent_session_id=parent_session_id, limit=limit
    )
    if gap == "unrecognized_listing":
        return None
    return [{**child_session_summary(row), "id": row["id"]} for row in rows], bool(gap)


def saved_child_sessions(
    manifest: Mapping[str, Any], *, parent_session_id: str
) -> tuple[list[dict[str, Any]], bool] | None:
    """Return a capture's direct children and whether it may lack some of them.

    None means that the capture does not tell whether the session had children:
    it names none, and it did not read their whole listing or left them out.
    """

    evidence = manifest.get("childSessionEvidence")
    evidence = evidence if isinstance(evidence, list) else []
    rows = [
        {
            **(item["summary"] if isinstance(item.get("summary"), Mapping) else {}),
            "id": str(item["childSessionId"]),
        }
        for item in evidence
        if isinstance(item, Mapping) and item.get("childSessionId")
        # Older captures recorded ids without showing whose children they were.
        and item.get("parentSessionId") == parent_session_id
    ]
    for row in rows:
        # The session has ended, so nothing is working, whatever was last seen.
        row["busy"] = False
        row["pending_elicitations_count"] = 0
        if row.get("current_task_status") not in _FINAL_TASK_STATUSES:
            row["current_task_status"] = None
    complete = manifest.get("childSessionsListed") is True and manifest.get(
        "childSessions"
    ) == len(evidence)
    return (rows, not complete) if rows or complete else None


def chat_child_session_id(chat_binding_id: str, child_session_id: str) -> str:
    """Name a child in Chat: stable for one binding and meaningless elsewhere."""

    digest = hashlib.sha256(f"{chat_binding_id}:{child_session_id}".encode())
    return "child_" + digest.hexdigest()[:32]


def chat_child_sessions(
    rows: Iterable[Mapping[str, Any]],
    *,
    partial: bool,
    parent_session_id: str,
    chat_binding_id: str,
) -> dict[str, Any]:
    """Build the list that Chat shows, with ids that mean nothing elsewhere.

    The ids identify rows and are stable for one binding. No route opens a
    session by them; the agent cost read takes one only as its page cursor.
    """

    rows = list(rows)
    shown_ids = {
        row["id"]: chat_child_session_id(chat_binding_id, row["id"]) for row in rows
    }
    replacements = {**shown_ids, parent_session_id: chat_binding_id}
    # Longest first, so that no id is replaced inside a longer one.
    provider_ids = re.compile(
        "|".join(map(re.escape, sorted(replacements, key=len, reverse=True)))
    )

    def shown(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        return provider_ids.sub(lambda found: replacements[found.group()], value)

    data = [
        {
            **{key: shown(row.get(key)) for key in _TEXT_FIELDS + _NUMBER_FIELDS},
            "busy": row.get("busy") is True,
            "id": shown_ids[row["id"]],
            "object": "child_session",
            "parent_session_id": chat_binding_id,
            "kind": "sub_agent",
            "title": None,
        }
        for row in rows
    ]
    return {
        "object": "list",
        "data": data,
        "first_id": data[0]["id"] if data else None,
        "last_id": data[-1]["id"] if data else None,
        "has_more": partial,
    }
