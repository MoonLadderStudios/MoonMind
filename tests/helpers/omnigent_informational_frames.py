"""Informational Omnigent frames in the shape the server publishes them.

Copied from ``SessionBackgroundTasksEvent``, ``SessionTitleEvent``,
``SessionBtwSidechatEvent`` and ``SessionJournalAppendedEvent`` in Omnigent's
``omnigent/server/schemas.py``. The journal entry omits the null link to a
scheduled run, whose upstream name MoonMind's terminology check rejects. The
``PRIVATE_TEXT`` values must not reach a journal, an index row or a view.
"""

from __future__ import annotations

from typing import Any

SIDE_CHAT_QUESTION = "/btw which teammate owns the billing outage?"
SIDE_CHAT_ANSWER = "Marisol does, but she asked me to keep it quiet."
BACKGROUND_COMMAND = "sleep 120 && ./notify-billing.sh"
JOURNAL_TEXT = "Waiting on the billing owner before the rollout"
PRIVATE_TEXT = (SIDE_CHAT_QUESTION, SIDE_CHAT_ANSWER, BACKGROUND_COMMAND, JOURNAL_TEXT)


def background_tasks_frame(count: int) -> dict[str, Any]:
    tasks = [
        {
            "id": f"terminal-{index}",
            "type": "shell",
            "status": "running",
            "description": None,
            "command": BACKGROUND_COMMAND,
        }
        for index in range(count)
    ]
    return {
        "type": "session.background_tasks",
        "sequence_number": None,
        "conversation_id": "session-1",
        "background_task_count": count,
        "background_tasks": tasks,
    }


def title_frame() -> dict[str, Any]:
    return {
        "type": "session.title",
        "sequence_number": None,
        "conversation_id": "session-1",
        "title": "auth-refactor",
    }


def side_chat_frame() -> dict[str, Any]:
    return {
        "type": "session.btw_sidechat",
        "sequence_number": None,
        "conversation_id": "session-1",
        "question": SIDE_CHAT_QUESTION,
        "answer": SIDE_CHAT_ANSWER,
        "truncated": False,
    }


def journal_frame(status: str) -> dict[str, Any]:
    """A journal entry whose own ``status`` describes one Omnigent plan step."""

    return {
        "type": "session.journal.appended",
        "sequence_number": None,
        "conversation_id": "session-1",
        "entry": {
            "id": "0f9a6f1c2b7d4e55a1c3d5e7f9b1a3c5",
            "position": 3,
            "created_at": 1797500000,
            "step": "deploy",
            "author": {"type": "agent"},
            "kind": "status",
            "content": {"status": status, "text": JOURNAL_TEXT},
            "workflow_id": None,
        },
    }


def informational_frames() -> list[dict[str, Any]]:
    """Every informational frame, with the background count going from 1 to 0."""

    return [
        background_tasks_frame(1),
        background_tasks_frame(0),
        title_frame(),
        side_chat_frame(),
        journal_frame("done"),
        journal_frame("failed"),
    ]
