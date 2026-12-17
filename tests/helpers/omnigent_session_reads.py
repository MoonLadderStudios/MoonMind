"""Session reads answered the way pinned Omnigent's read options select them.

The rules come from ``get_session`` in Omnigent's
``omnigent/server/routes/sessions/routes_core.py``: an option that is not sent
keeps its default, and a skipped field is empty or null rather than absent.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from tests.helpers.omnigent_transcript import TranscriptProvider

USAGE = {
    "total_cost_usd": 4.25,
    "usage_by_model": {
        "claude-sonnet-4-6": {
            "input_tokens": 12000,
            "output_tokens": 3400,
            "total_tokens": 15400,
            "cache_read_input_tokens": 8000,
            "cache_creation_input_tokens": 2000,
            "total_cost_usd": 4.25,
        }
    },
}
UNKNOWN_USAGE = {"total_cost_usd": None, "usage_by_model": None}


def read_session(
    snapshot: Mapping[str, Any], options: Mapping[str, str | bool]
) -> dict[str, Any]:
    """Answer one read of ``snapshot``, which holds every field."""

    def wants(name: str) -> bool:
        return str(options.get(name, True)).lower() == "true"

    answer = {
        **UNKNOWN_USAGE,
        **snapshot,
        "usage_included": wants("include_usage"),
    }
    if not wants("include_items"):
        answer["items"] = []
    if not wants("include_liveness"):
        answer.update(runner_online=None, host_online=None)
    if not wants("include_usage"):
        answer.update(UNKNOWN_USAGE)
    return answer


class SessionReadProvider(TranscriptProvider):
    """Records the query and the size of every read of one session.

    ``honors_options=False`` answers like a server from before the options: it
    ignores the query and never says whether usage is included.
    """

    def __init__(
        self, session_id: str, count: int, *, honors_options: bool = True
    ) -> None:
        super().__init__(session_id, count)
        self.honors_options = honors_options
        self.session_reads: list[dict[str, str]] = []

    def snapshot(self) -> dict[str, Any]:
        return {
            **super().snapshot(),
            "runner_online": True,
            "host_online": True,
            **USAGE,
        }

    def answer(self, url: str) -> tuple[int, dict[str, Any]]:
        status, body = super().answer(url)
        parts = urlsplit(url)
        if not parts.path.endswith(f"/{self.session_id}"):
            return status, body
        query = dict(parse_qsl(parts.query))
        self.session_reads.append(query)
        if status != 200 or not self.honors_options:
            return status, body
        return status, read_session(body, query)
