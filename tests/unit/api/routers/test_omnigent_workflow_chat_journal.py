"""Workflow Chat's read-only view of an Omnigent session's task journal.

MoonLadderStudios/MoonMind#5747: newer Omnigent servers keep a journal of the
agent's plan, step statuses and notes, advertise it as ``session_journal`` in
``GET /v1/info``, and expect a reconnecting client to catch up with
``GET /v1/sessions/{id}/journal?order=asc&after=<last entry ID>``. The facade
serves that read only for the bound session, keeps what the binding may see,
and hides the feature on servers without journals.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from moonmind.omnigent.bridge_events import build_omnigent_bridge_event
from moonmind.omnigent.bridge_store import _build_event_rows
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from tests.helpers.omnigent_task_journal import (
    SAVED_WORKFLOW,
    SCHEDULED_RUN,
    SCHEDULED_RUN_FIELD,
    WORKER_SESSION,
    JournalProvider,
)
from tests.helpers.omnigent_transcript import TranscriptProvider
from tests.unit.api.routers.test_omnigent_workflow_chat import (
    _BRIDGE_SESSION_ID,
    _CHAT_BINDING_ID,
    _PROVIDER_SESSION_ID,
    _build,
    _FakeStore,
    _path,
    _production_proxy,
    _row,
    _save_transcript,
    _saved_chat,
    _saved_row,
    _without,
)

_JOURNAL = f"v1/sessions/{_CHAT_BINDING_ID}/journal"


def _provider(**kwargs: Any) -> JournalProvider:
    return JournalProvider(_PROVIDER_SESSION_ID, **kwargs)


def _chat(
    provider: JournalProvider,
    *,
    row: Any = None,
    store: _FakeStore | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> TestClient:
    """Open the chat of a session whose provider keeps ``provider``'s journal."""

    return _build(
        proxy=_production_proxy(transport or provider.transport()),
        store=store or _FakeStore(row=row if row is not None else _row()),
    )[0]


def _journal_advertised(client: TestClient) -> bool:
    response = client.get(_path("v1/info"))
    assert response.status_code == 200, response.text
    return response.json()["session_journal"]


class _TasksTab:
    """The native client's journal cache, as ``useSessionJournal`` keeps it.

    Copied from ``web/src/hooks/useSessionJournal.ts`` at Omnigent 473e54087:
    pages fill the cache newest first, a live entry or a catch-up page adds only
    ids the cache does not hold, and a catch-up reads ascending pages after the
    newest entry held.
    """

    def __init__(self, client: TestClient, *, page_size: int) -> None:
        self._client = client
        self._page_size = str(page_size)
        self._entries: dict[str, dict[str, Any]] = {}

    def _read(self, **query: str) -> dict[str, Any]:
        response = self._client.get(_path(_JOURNAL), params=query)
        assert response.status_code == 200, response.text
        assert _PROVIDER_SESSION_ID not in response.text
        page = response.json()
        assert set(page) == {"object", "data", "first_id", "last_id", "has_more"}
        return page

    def _hold(self, entries: list[dict[str, Any]]) -> int:
        fresh = [entry for entry in entries if entry["id"] not in self._entries]
        self._entries.update((entry["id"], entry) for entry in fresh)
        return len(fresh)

    def load(self) -> int:
        """Read the newest page, then every older page; return the page count."""

        query = {"order": "desc", "limit": self._page_size}
        for pages in range(1, 100):
            page = self._read(**query)
            self._hold(page["data"])
            if not page["has_more"] or not page["last_id"]:
                return pages
            query["after"] = page["last_id"]
        raise AssertionError("the journal never ended")

    def catch_up(self) -> tuple[int, int]:
        """Read what the cache missed; return the pages read and entries added."""

        cursor = max(self._entries.values(), key=lambda entry: entry["position"])
        query = {"order": "asc", "after": cursor["id"], "limit": self._page_size}
        added = 0
        for pages in range(1, 100):
            page = self._read(**query)
            added += self._hold(page["data"])
            if not page["has_more"] or not page["last_id"]:
                return pages, added
            query["after"] = page["last_id"]
        raise AssertionError("the catch-up never ended")

    def read_current_plan_and_statuses(self) -> int:
        """The overlapping reads the tab makes when older pages exist."""

        plan = self._read(kind="plan", order="desc", limit="1")["data"]
        added = self._hold(plan)
        for step in plan[0]["content"]["steps"]:
            added += self._hold(
                self._read(kind="status", step=step["id"], order="desc", limit="1")[
                    "data"
                ]
            )
        return added

    @property
    def view(self) -> list[dict[str, Any]]:
        return sorted(self._entries.values(), key=lambda entry: entry["position"])

    def current_plan(self) -> dict[str, Any]:
        return [entry for entry in self.view if entry["kind"] == "plan"][-1]

    def step_statuses(self) -> dict[str, str]:
        return {
            entry["step"]: entry["content"]["status"]
            for entry in self.view
            if entry["kind"] == "status"
        }


def _retained_stream_rows(
    provider: JournalProvider, entries: list[dict[str, Any]]
) -> list[Any]:
    """The bridge journal rows a running turn records for these appends."""

    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="mm:w1",
        idempotencyKey="idem-1",
    )
    events = [
        build_omnigent_bridge_event(
            payload=provider.appended_event(entry),
            sequence=sequence,
            request=request,
            omnigent_session_id=_PROVIDER_SESSION_ID,
            bridge_session_id=_BRIDGE_SESSION_ID,
        ).event
        for sequence, entry in enumerate(entries, start=1)
    ]
    return _build_event_rows(_BRIDGE_SESSION_ID, events)


# --- Plan, step updates and notes over several pages (AC1) --------------------


def test_tasks_tab_catches_up_once_in_order_after_a_dropped_event(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge._BRIDGE_STREAM_MAX_IDLE_POLLS", 1
    )
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge._BRIDGE_STREAM_POLL_SECONDS", 0
    )
    provider = _provider()
    provider.plan("Ship the billing fix", ("triage", []), ("patch", ["triage"]))
    provider.status("triage", "started")
    provider.note("Triage\nThe outage starts in the cache layer.")
    provider.status("triage", "done", "Root cause found")
    provider.status("patch", "started")
    store = _FakeStore(row=_row())
    client = _chat(provider, store=store)
    assert _journal_advertised(client) is True

    tab = _TasksTab(client, page_size=2)
    assert tab.load() == 3
    assert [entry["position"] for entry in tab.view] == [0, 1, 2, 3, 4]

    # The agent revises its plan and keeps reporting while the tab is away.
    missed = [
        provider.plan(
            "Ship the billing fix",
            ("triage", []),
            ("patch", ["triage"]),
            ("verify", ["patch"]),
        ),
        provider.status("patch", "done", "PR opened"),
        provider.note("Patch\nThe fix ships behind a flag."),
        provider.status("verify", "started"),
        provider.status("verify", "failed", "Canary errors rose"),
    ]
    # The live events reach MoonMind's journal, one is dropped, and the facade
    # stream carries none of them as a journal entry: a stripped copy would
    # shadow the full entry in the tab's id-keyed cache.
    rows = _retained_stream_rows(provider, missed)
    del rows[2]
    store._events = rows
    stream = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}/stream"))
    assert stream.status_code == 200
    assert "event: session.journal.appended" not in stream.text
    assert not [entry["id"] for entry in missed if entry["id"] in stream.text]
    assert [entry["position"] for entry in tab.view] == [0, 1, 2, 3, 4]

    # Reconnecting reads from the last entry the tab holds, over three pages.
    asked_before = len(provider.journal_requests())
    assert tab.catch_up() == (3, 5)
    catch_up = provider.journal_requests()[asked_before:]
    assert catch_up[0] == {
        "order": "asc",
        "after": provider.entries[4]["id"],
        "limit": "2",
    }
    # A second catch-up and the overlapping plan reads add nothing.
    assert tab.catch_up() == (1, 0)
    assert tab.read_current_plan_and_statuses() == 0

    assert [entry["id"] for entry in tab.view] == [
        entry["id"] for entry in provider.entries
    ]
    plan = tab.current_plan()
    assert plan["content"]["version"] == 2
    assert [step["id"] for step in plan["content"]["steps"]] == [
        "triage",
        "patch",
        "verify",
    ]
    assert tab.step_statuses() == {
        "triage": "done",
        "patch": "done",
        "verify": "failed",
    }
    assert [
        entry["content"]["body"] for entry in tab.view if entry["kind"] == "note"
    ] == [
        "Triage\nThe outage starts in the cache layer.",
        "Patch\nThe fix ships behind a flag.",
    ]
    # A failed plan step is the agent's report. It never becomes MoonMind
    # turn, step or binding state.
    assert store.appended == []
    assert store.lifecycle == []
    assert client.get(_path("health")).json()["state"] == "available"


def test_journal_reads_only_the_bound_session_and_keeps_its_cursors() -> None:
    provider = _provider()
    first = provider.note("One")
    provider.note("Two")
    client = _chat(provider)

    page = client.get(
        _path(_JOURNAL),
        params={"order": "asc", "after": first["id"], "limit": "1", "unknown": "x"},
    )

    assert page.status_code == 200, page.text
    assert [entry["content"]["body"] for entry in page.json()["data"]] == ["Two"]
    assert provider.journal_requests() == [
        {"order": "asc", "after": first["id"], "limit": "1"}
    ]


# --- What the binding may see (R2, AC2 unrelated references) -------------------


def test_entries_keep_only_what_the_binding_may_see() -> None:
    provider = _provider()
    provider.append(
        "plan_status",
        {"status": "started"},
        author="omnigent",
        workflow_id=SAVED_WORKFLOW,
        scheduled_run=SCHEDULED_RUN,
    )
    plan = provider.plan(
        "Nightly cleanup",
        ("sweep", []),
        workflow_id=SAVED_WORKFLOW,
        scheduled_run=SCHEDULED_RUN,
    )
    plan["content"]["steps"][0]["owner_session"] = WORKER_SESSION
    plan["content"]["source_session"] = WORKER_SESSION
    provider.append(
        "dispatch",
        {"session_id": WORKER_SESSION, "step": "sweep"},
        step="sweep",
        author="omnigent",
    )
    provider.append(
        "dispatch_result",
        {"session_id": WORKER_SESSION, "status": "done"},
        step="sweep",
        author="omnigent",
    )
    provider.status(
        "sweep",
        "done",
        f"Merged after {_PROVIDER_SESSION_ID} checked it",
        scheduled_run=SCHEDULED_RUN,
    )
    note = provider.note(f"See {_PROVIDER_SESSION_ID}/logs", workflow_id=SAVED_WORKFLOW)
    note["content"]["attachment"] = {"session": WORKER_SESSION}
    note["host_id"] = "host-private"

    response = _chat(provider).get(_path(_JOURNAL), params={"limit": "100"})

    assert response.status_code == 200, response.text
    for private in (
        SAVED_WORKFLOW,
        SCHEDULED_RUN,
        SCHEDULED_RUN_FIELD,
        "workflow_id",
        WORKER_SESSION,
        _PROVIDER_SESSION_ID,
        "host-private",
    ):
        assert private not in response.text
    data = response.json()["data"]
    # Omnigent's dispatches name the sessions doing the work; they are withheld.
    assert [entry["kind"] for entry in data] == [
        "plan_status",
        "plan",
        "status",
        "note",
    ]
    assert [entry["position"] for entry in data] == [0, 1, 4, 5]
    assert data[1]["content"] == {
        "name": "Nightly cleanup",
        "source": "agent",
        "steps": [{"id": "sweep", "name": "Sweep", "goal": None, "depends_on": []}],
        "version": 1,
        "graph_revision": plan["content"]["graph_revision"],
    }
    assert data[2]["content"] == {
        "status": "done",
        "text": f"Merged after {_CHAT_BINDING_ID} checked it",
    }
    assert data[3]["content"] == {"body": f"See {_CHAT_BINDING_ID}/logs"}
    assert data[3]["author"] == {"type": "agent"}
    # The page cursors still continue past withheld entries.
    assert response.json()["last_id"] == provider.entries[-1]["id"]


def test_a_page_that_withholds_its_last_entries_keeps_paging() -> None:
    provider = _provider()
    provider.note("Before")
    provider.append(
        "dispatch", {"session_id": WORKER_SESSION}, step="sweep", author="omnigent"
    )
    provider.note("After")
    client = _chat(provider)

    first = client.get(_path(_JOURNAL), params={"order": "asc", "limit": "2"}).json()
    second = client.get(
        _path(_JOURNAL),
        params={"order": "asc", "limit": "2", "after": first["last_id"]},
    ).json()

    assert [entry["content"]["body"] for entry in first["data"]] == ["Before"]
    assert first["has_more"] is True
    assert first["last_id"] == provider.entries[1]["id"]
    assert [entry["content"]["body"] for entry in second["data"]] == ["After"]


@pytest.mark.parametrize(
    "malformed",
    [
        ["not", "a", "page"],
        {"object": "list", "data": {"id": "x"}, "has_more": False},
        {"object": "list", "data": [{"id": "x"}], "has_more": False},
        {"object": "list", "data": [], "has_more": "no"},
        {"object": "list", "data": [], "has_more": False, "last_id": "../x"},
    ],
)
def test_a_malformed_page_is_unavailable_not_empty(malformed) -> None:
    provider = _provider()
    provider.page_body = malformed

    response = _chat(provider).get(_path(_JOURNAL))

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "omnigent_chat_journal_unavailable"


# --- Older servers and failed reads (R5, AC2 absent capability) ----------------


@pytest.mark.parametrize(
    ("change", "advertised"),
    [
        ("newer", True),
        ("bundled_pin", False),
        ("flag_false", False),
        ("flag_not_bool", False),
        ("info_not_a_mapping", False),
        ("info_fails", False),
    ],
)
def test_info_advertises_the_journal_only_when_the_server_keeps_one(
    change, advertised
) -> None:
    provider = _provider(supported=change != "bundled_pin")
    if change == "flag_false":
        provider.info_body = {"session_journal": False}
    elif change == "flag_not_bool":
        provider.info_body = {"session_journal": "true"}
    elif change == "info_not_a_mapping":
        provider.info_body = ["session_journal"]
    elif change == "info_fails":
        provider.info_status = 503

    info = _chat(provider).get(_path("v1/info"))

    assert info.status_code == 200, info.text
    body = info.json()
    assert body["session_journal"] is advertised
    # The rest of the projection stays MoonMind's own.
    assert body["accounts_enabled"] is False
    assert body["single_user"] is False
    assert "workflows" not in body
    assert provider.journal_requests() == []


def test_info_gives_up_on_a_stalled_server(monkeypatch) -> None:
    monkeypatch.setattr(
        "moonmind.omnigent.bridge_proxy.JOURNAL_READ_TIMEOUT_SECONDS", 0.05
    )

    async def stall(_request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    client = _chat(_provider(), transport=httpx.MockTransport(stall))

    assert _journal_advertised(client) is False
    response = client.get(_path(_JOURNAL))
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "omnigent_chat_journal_unavailable"


def test_bundled_server_answers_unsupported_without_a_journal_read() -> None:
    provider = _provider(supported=False)
    client = _chat(provider)

    response = client.get(_path(_JOURNAL))

    assert response.status_code == 501, response.text
    assert response.json()["detail"]["code"] == "omnigent_chat_journal_unsupported"
    assert [path for path, _query in provider.requests] == ["/v1/info"]
    assert client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}")).status_code == 200


def test_chat_works_as_before_without_the_journal(monkeypatch) -> None:
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge._BRIDGE_STREAM_MAX_IDLE_POLLS", 1
    )
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge._BRIDGE_STREAM_POLL_SECONDS", 0
    )
    client, proxy, _store = _build()

    assert _journal_advertised(client) is False
    snapshot = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}"))
    stream = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}/stream"))
    sent = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={"type": "message", "data": {"text": "hello"}},
    )

    assert snapshot.status_code == 200, snapshot.text
    assert stream.status_code == 200, stream.text
    assert sent.status_code == 200, sent.text
    assert [post["type"] for post in proxy.posted] == ["message"]


@pytest.mark.parametrize(
    ("upstream", "status", "code"),
    [
        (500, 503, "omnigent_chat_journal_unavailable"),
        (403, 503, "omnigent_chat_journal_unavailable"),
        (422, 503, "omnigent_chat_journal_unavailable"),
    ],
)
def test_a_failed_journal_read_is_unavailable(upstream, status, code) -> None:
    provider = _provider()
    provider.page_status = upstream
    provider.page_body = {
        "error": {"code": "internal", "message": _PROVIDER_SESSION_ID}
    }

    response = _chat(provider).get(_path(_JOURNAL))

    assert response.status_code == status, response.text
    assert response.json()["detail"]["code"] == code
    assert _PROVIDER_SESSION_ID not in response.text


def test_a_stale_cursor_tells_the_tab_to_start_over() -> None:
    provider = _provider()
    provider.note("One")

    response = _chat(provider).get(
        _path(_JOURNAL), params={"order": "desc", "after": "a" * 32, "limit": "1"}
    )

    # The native client recognizes ``stale_cursor`` in a 400 answer.
    assert response.status_code == 400, response.text
    assert "stale_cursor" in response.text
    assert response.json()["detail"]["code"] == "omnigent_chat_journal_stale_cursor"


@pytest.mark.parametrize(
    "query",
    [
        {"limit": "0"},
        {"limit": "ten"},
        {"limit": " 5"},
        {"limit": "1_0"},
        {"order": "sideways"},
        {"after": "not-an-entry"},
        {"before": "A" * 32},
        {"kind": "dispatch"},
        {"kind": "workflow"},
        {"step": "Not A Step"},
        {"step": "x" * 65},
    ],
)
def test_query_outside_the_reviewed_read_is_rejected_before_forwarding(query) -> None:
    provider = _provider()

    response = _chat(provider).get(_path(_JOURNAL), params=query)

    assert response.status_code == 400, response.text
    assert response.json()["detail"]["code"] == "omnigent_chat_malformed_payload"
    assert provider.journal_requests() == []


def test_page_size_is_capped() -> None:
    provider = _provider()

    response = _chat(provider).get(_path(_JOURNAL), params={"limit": "1000"})

    assert response.status_code == 200, response.text
    assert provider.journal_requests() == [{"limit": "100"}]


# --- Access (AC2 revoked access, different binding, writes) --------------------


def test_journal_needs_transcript_permission() -> None:
    provider = _provider()
    provider.note("Private plan")
    client = _chat(provider, row=_without("viewTranscript", _row()))

    response = client.get(_path(_JOURNAL))

    assert response.status_code == 403, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "omnigent_chat_operation_denied"
    assert detail["requiredCapability"] == "viewTranscript"
    assert "Private plan" not in response.text
    assert provider.journal_requests() == []
    assert _journal_advertised(client) is False


@pytest.mark.parametrize("revocation", ["capability", "caller"])
def test_revoked_access_stops_the_next_read(revocation) -> None:
    provider = _provider()
    provider.note("Private plan")
    revoked = (
        _without("viewTranscript", _row())
        if revocation == "capability"
        else _row(metadata_={**_row().metadata_, "callerAuthorities": {}})
    )
    store = _FakeStore(rows_by_call=[_row(), revoked])
    client = _chat(provider, store=store)

    assert client.get(_path(_JOURNAL)).status_code == 200
    asked_before = len(provider.requests)
    response = client.get(_path(_JOURNAL))

    assert response.status_code in {403, 404}, response.text
    assert response.json()["detail"]["code"] in {
        "omnigent_chat_operation_denied",
        "omnigent_chat_binding_unknown",
    }
    assert "Private plan" not in response.text
    assert len(provider.requests) == asked_before


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("v1/sessions/brs-2/journal", {}),
        (f"v1/sessions/{_PROVIDER_SESSION_ID}/journal", {}),
        (_JOURNAL, {"session_id": "brs-2"}),
        (_JOURNAL, {"workflow_id": SAVED_WORKFLOW}),
    ],
)
def test_another_session_journal_is_never_read(path, params) -> None:
    provider = _provider()

    response = _chat(provider).get(_path(path), params=params)

    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] in {
        "omnigent_chat_session_substitution",
        "omnigent_chat_identity_substitution",
    }
    assert provider.requests == []


def test_another_binding_sees_its_own_session_only() -> None:
    provider = _provider()
    provider.note("Bound plan")
    other = _chat(provider, row=_row(chat_binding_id="brs-2"))

    response = other.get(_path("v1/sessions/brs-2/journal", binding="brs-2"))
    crossed = other.get(_path(_JOURNAL, binding="brs-2"))

    assert response.status_code == 200, response.text
    assert crossed.status_code == 403
    assert crossed.json()["detail"]["code"] == "omnigent_chat_session_substitution"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", _JOURNAL),
        ("PUT", _JOURNAL),
        ("PATCH", _JOURNAL),
        ("DELETE", _JOURNAL),
        ("POST", f"{_JOURNAL}/input-requests"),
        ("GET", f"{_JOURNAL}/input-requests"),
        ("GET", "v1/workflows"),
        ("POST", "v1/workflows"),
        ("GET", f"v1/workflows/{SAVED_WORKFLOW}"),
        ("GET", f"v1/workflows/{SAVED_WORKFLOW}/runs"),
    ],
)
def test_runner_writes_input_requests_and_workflow_routes_stay_closed(
    method, path
) -> None:
    provider = _provider()

    response = _chat(provider).request(
        method,
        _path(path),
        json={"kind": "note", "content": {"body": "x"}},
    )

    assert response.status_code == 404, response.text
    assert response.json()["detail"]["code"] == "omnigent_chat_route_not_allowlisted"
    assert provider.requests == []


# --- Ended and missing sessions (AC2 expired upstream sessions) ----------------


def test_session_that_has_not_started_has_no_journal_yet() -> None:
    provider = _provider()
    client = _chat(provider, row=_row(omnigent_session_id=""))

    response = client.get(_path(_JOURNAL))

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "omnigent_chat_session_not_ready"
    assert _journal_advertised(client) is False
    assert provider.requests == []


def test_journal_of_a_deleted_upstream_session_has_expired() -> None:
    provider = _provider()
    provider.note("Gone soon")
    client = _chat(provider)
    assert client.get(_path(_JOURNAL)).status_code == 200
    provider.gone = True

    response = client.get(_path(_JOURNAL))

    assert response.status_code == 410, response.text
    assert response.json()["detail"]["code"] == "omnigent_chat_journal_expired"
    assert _PROVIDER_SESSION_ID not in response.text


def test_ended_session_keeps_its_transcript_without_the_journal(
    monkeypatch, tmp_path: Path
) -> None:
    transcript = TranscriptProvider(_PROVIDER_SESSION_ID, 2)
    client = _saved_chat(
        monkeypatch, tmp_path, _saved_row(_save_transcript(transcript, tmp_path))
    )

    journal = client.get(_path(_JOURNAL))
    snapshot = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}"))

    assert journal.status_code == 410, journal.text
    assert journal.json()["detail"]["code"] == "omnigent_chat_journal_expired"
    assert _journal_advertised(client) is False
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["readOnly"] is True
