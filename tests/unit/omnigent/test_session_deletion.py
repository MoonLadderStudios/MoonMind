"""An Omnigent session is deleted only after its evidence is durably saved.

Both opt-in deletion paths run here against a real bridge store: operator
cancellation of ``run_omnigent_execution`` and the bridge's harvest + delete.
Source issue: MoonLadderStudios/MoonMind#5730.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.api.routers import omnigent_bridge as bridge_router
from api_service.db.models import Base, OmnigentBridgeSession
from moonmind.config.settings import settings
from moonmind.omnigent.bridge_artifacts import (
    LocalOmnigentArtifactGateway,
    OmnigentArtifactError,
    TemporalOmnigentArtifactGateway,
)
from moonmind.omnigent.bridge_config import parse_bridge_config
from moonmind.omnigent.bridge_proxy import (
    OmnigentBridgeError,
    OmnigentBridgeSessionProxy,
)
from moonmind.omnigent.bridge_store import (
    CHAT_BINDING_STATE_ENDED,
    PROVIDER_SESSION_DELETED_KEY,
    OmnigentBridgeSessionStore,
)
from moonmind.omnigent.execute import run_omnigent_execution
from moonmind.schemas.agent_runtime_models import (
    AgentExecutionRequest,
    AgentRuntimeStepExecutionLaunch,
)
from moonmind.workflows.adapters.omnigent_client import (
    OmnigentClientError,
    OmnigentPatchUnsupportedError,
)
from tests.helpers.omnigent_children import delegated_item

pytestmark = pytest.mark.asyncio

SESSION = "session-1"
MANIFEST = "output.omnigent.capture_manifest.json"


def _error(status: int | None, message: str = "injected") -> OmnigentClientError:
    return OmnigentClientError(message, status_code=status)


class _Omnigent:
    """One provider session that really disappears when it is deleted."""

    def __init__(self, **state: Any) -> None:
        self.calls: list[str] = []
        self.streaming = asyncio.Event()
        self.exists = True
        self.deletions = 0
        self.items = [{"id": "item-1", "type": "message", "content": "hello"}]
        self.changed: list[dict[str, Any]] = [{"path": "src/app.py"}]
        self.files: list[dict[str, Any]] = [{"id": "file-0", "filename": "run.log"}]
        self.more_files = False
        self.children: dict[str, list[dict[str, Any]]] = {}
        self.child_files: list[dict[str, Any]] = []
        self.more_child_files = False
        # Children whose parent is not the session itself, and closed children.
        self.parents: dict[str, str] = {}
        self.archived: set[str] = set()
        # Sub-agents mirrored from a native CLI, which get no grant of their own.
        self.ungranted: set[str] = set()
        self.snapshot_id = SESSION
        self.failures: dict[str, Exception] = {}
        self.diff_error: Exception | None = None
        self.delete_error: Exception | None = None
        self.delete_takes_effect = True
        self.__dict__.update(state)

    def _read(self, name: str) -> None:
        self.calls.append(name)
        if not self.exists:
            raise _error(404, "session not found")
        if name in self.failures:
            raise self.failures[name]

    async def list_agents(self) -> dict[str, Any]:
        return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

    async def create_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append("create_session")
        return {"id": SESSION}

    async def post_event(self, session_id: str, payload: Any) -> dict[str, Any]:
        self.calls.append("post_event")
        return {}

    async def stream_events(self, session_id: str):
        self.streaming.set()
        await asyncio.Event().wait()
        yield {}

    async def interrupt(self, session_id: str) -> dict[str, Any]:
        self.calls.append("interrupt")
        return {}

    async def stop_session(self, session_id: str) -> dict[str, Any]:
        self.calls.append("stop_session")
        return {}

    async def get_session(self, session_id: str) -> dict[str, Any]:
        if session_id in self.children:
            return {"id": session_id, "items": self.children[session_id]}
        # The run itself reads the session before its turn starts; only the
        # reads after the turn belong to the capture.
        if "create_session" not in self.calls or self.streaming.is_set():
            self._read("get_session")
        # Stock snapshots carry only the 100 most recent items.
        return {
            "id": self.snapshot_id,
            "status": "running",
            "items": self.items[-100:],
        }

    async def list_session_items(
        self, session_id: str, *, after: str | None = None
    ) -> dict[str, Any]:
        self._read("list_session_items")
        newest_first = self.items[::-1]
        ids = [item["id"] for item in newest_first]
        start = ids.index(after) + 1 if after else 0
        page = newest_first[start : start + 60]
        return {
            "data": page,
            "last_id": page[-1]["id"] if page else None,
            "has_more": start + 60 < len(newest_first),
        }

    async def list_session_child_sessions(
        self, session_id: str, **_: Any
    ) -> dict[str, Any]:
        # The stock route hides an archived child and everything below it.
        self._read("list_session_child_sessions")
        shown = [
            {"id": child}
            for child in self.children
            if child not in self.archived and child not in self.parents
        ]
        return {"data": shown, "has_more": False}

    async def list_sessions(
        self, *, kind: str = "any", after: str | None = None
    ) -> dict[str, Any]:
        self._read("list_sessions")
        rows = [{"id": "unrelated-child", "parent_session_id": "unrelated"}] + [
            {"id": child, "parent_session_id": self.parents.get(child, SESSION)}
            for child in self.children
            if child not in self.ungranted
        ]
        start = [row["id"] for row in rows].index(after) + 1 if after else 0
        page = rows[start : start + 1]
        return {
            "data": page,
            "last_id": page[-1]["id"],
            "has_more": start + 1 < len(rows),
        }

    async def list_changed_files(self, session_id: str, **_: Any) -> dict[str, Any]:
        self._read("list_changed_files")
        return {"data": self.changed, "has_more": False}

    async def list_workspace_files(self, session_id: str, **_: Any) -> dict[str, Any]:
        self._read("list_workspace_files")
        return {"data": [{"path": "src", "type": "directory"}], "has_more": False}

    async def get_workspace_file(self, session_id: str, path: str, **_: Any) -> bytes:
        self._read("get_workspace_file")
        if any(e["path"] == path and e.get("status") == "deleted" for e in self.changed):
            raise _error(404, "file not found")
        return b"print('saved')\n"

    async def get_workspace_diff(self, session_id: str, path: str, **_: Any) -> bytes:
        self._read("get_workspace_diff")
        if self.diff_error is not None:
            raise self.diff_error
        return b"diff --git a/src/app.py b/src/app.py\n"

    async def list_session_files(self, session_id: str, **_: Any) -> dict[str, Any]:
        if session_id in self.children:
            return {"data": self.child_files, "has_more": self.more_child_files}
        self._read("list_session_files")
        return {"data": self.files, "has_more": self.more_files}

    async def get_session_file_content(
        self, session_id: str, file_id: str, **_: Any
    ) -> bytes:
        self._read("get_session_file_content")
        return b"log\n"

    async def delete_session(self, session_id: str) -> dict[str, Any]:
        self._read("delete_session")
        if self.delete_takes_effect:
            self.exists = False
            self.deletions += 1
        if self.delete_error is not None:
            raise self.delete_error
        return {"ok": True}


class _Gateway(LocalOmnigentArtifactGateway):
    """Durable files, except for one artifact name that cannot be written."""

    def __init__(self, root: Path, *, fail: str | None = None) -> None:
        super().__init__(root=root)
        self._fail = fail

    async def write_json(self, *, name: str, **kwargs: Any) -> str:
        if name == self._fail:
            raise OmnigentArtifactError("injected artifact write failure")
        return await super().write_json(name=name, **kwargs)


@pytest_asyncio.fixture()
async def db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/bridge.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield OmnigentBridgeSessionStore(maker), maker
    await engine.dispose()


async def _row(maker, key: str = "idem-1") -> OmnigentBridgeSession:
    async with maker() as session:
        return (
            await session.execute(
                select(OmnigentBridgeSession).where(
                    OmnigentBridgeSession.idempotency_key == key
                )
            )
        ).scalar_one()


def _request(key: str = "idem-1") -> AgentExecutionRequest:
    return AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="corr-1",
        idempotencyKey=key,
    )


async def _seed(store, key: str = "idem-1", workflow_id: str = "mm:w1") -> None:
    await store.get_or_create(
        request=_request(key),
        endpoint_ref="default",
        agent_id="agent-1",
        agent_name="codex",
        target_metadata={},
        workflow_id=workflow_id,
        agent_run_id="ar-1",
    )
    await store.attach_session(key, SESSION)
    await store.record_session_created(key, session_id=SESSION)


def _proxy(store, provider, gateway, *, delete: bool = True):
    return OmnigentBridgeSessionProxy(
        run_store=store,
        client=provider,
        artifact_gateway=gateway,
        default_agent_name="codex",
        config=parse_bridge_config(
            {"sessionDefaults": {"deleteProviderSessionAfterHarvest": delete}}
        ),
    )


async def _cancel_run(
    monkeypatch,
    provider,
    gateway,
    store,
    *,
    capture: dict[str, Any] | None = None,
    step: AgentRuntimeStepExecutionLaunch | None = None,
) -> None:
    """Start a turn, cancel it while it streams, and require the cancellation."""

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(
        "moonmind.omnigent.execute.OmnigentHttpClient", lambda **_: provider
    )
    task = asyncio.create_task(
        run_omnigent_execution(
            AgentExecutionRequest(
                agentKind="external",
                agentId="omnigent",
                correlationId="corr-1",
                idempotencyKey="idem-1",
                stepExecution=step,
                parameters={
                    "omnigent": {
                        "agent": {"agentName": "codex-native-ui"},
                        "session": {"allowEmptyWorkspace": True},
                        "prompt": {"text": "Do the task"},
                        "capture": {
                            "deleteOmnigentSessionAfterHarvest": True,
                            **(capture or {}),
                        },
                    }
                },
            ),
            artifact_gateway=gateway,
            run_store=store,
        )
    )
    started = asyncio.create_task(provider.streaming.wait())
    await asyncio.wait({task, started}, return_when="FIRST_COMPLETED", timeout=30)
    assert provider.streaming.is_set(), "the turn ended before it streamed"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def _history(monkeypatch, row, root: Path) -> list[dict[str, Any]]:
    """Read the saved transcript the way Workflow Chat does."""

    monkeypatch.setattr(
        bridge_router,
        "LocalOmnigentArtifactGateway",
        lambda: LocalOmnigentArtifactGateway(root=root),
    )
    captured = await bridge_router._captured_terminal_snapshot(row)
    return captured["items"]


SAVE_FAILURES = {
    "final_snapshot_read": ({"failures": {"get_session": _error(503)}}, None),
    "file_read": ({"failures": {"get_session_file_content": _error(404)}}, None),
    "manifest_write": ({}, MANIFEST),
    "listing_has_more": ({"more_files": True}, None),
    "listing_over_cap": (
        {"files": [{"id": f"f-{i}", "filename": f"{i}.log"} for i in range(101)]},
        None,
    ),
    "unidentified_entry": ({"files": [{"filename": "no-id.log"}]}, None),
    "diff_read": ({"diff_error": _error(503)}, None),
    "child_listing": ({"failures": {"list_session_child_sessions": _error(503)}}, None),
    "session_listing": ({"failures": {"list_sessions": _error(503)}}, None),
    "child_files": (
        {"children": {"child-1": []}, "child_files": [{"id": "child-file"}]},
        None,
    ),
    "child_files_held_back": (
        {"children": {"child-1": []}, "more_child_files": True},
        None,
    ),
    "archived_child_files": (
        {
            "children": {"child-1": []},
            "archived": {"child-1"},
            "child_files": [{"id": "child-file"}],
        },
        None,
    ),
    "other_session": ({"snapshot_id": "session-2"}, None),
    "transcript_page": (
        {
            "items": [{"id": f"item-{i}"} for i in range(130)],
            "failures": {"list_session_items": _error(503)},
        },
        None,
    ),
}


# --- operator cancellation ---------------------------------------------------


@pytest.mark.parametrize("case", SAVE_FAILURES)
async def test_cancellation_keeps_session_when_save_is_unproven(
    case, db, monkeypatch, tmp_path
) -> None:
    store, maker = db
    state, failed_write = SAVE_FAILURES[case]
    provider = _Omnigent(**state)

    await _cancel_run(
        monkeypatch, provider, _Gateway(tmp_path / "a", fail=failed_write), store
    )

    row = await _row(maker)
    assert "delete_session" not in provider.calls
    assert provider.calls.count("create_session") == 1
    assert row.omnigent_session_id == SESSION
    assert PROVIDER_SESSION_DELETED_KEY not in row.metadata_
    # The cancellation itself still stands, with the reason left on the row.
    assert row.status == "canceled"
    receipt = row.metadata_["capture_receipt"]
    assert receipt["omnigentSessionId"] == SESSION
    assert receipt["missingEvidence"]
    events = await store.list_events(row.bridge_session_id)
    assert any(
        event.event_type == "provider_session_deletion"
        and event.metadata_["code"] == "capture_incomplete"
        for event in events
    )


async def test_cancellation_keeps_session_when_receipt_commit_fails(
    db, monkeypatch, tmp_path, caplog
) -> None:
    store, maker = db
    provider = _Omnigent()

    async def fail(*_: Any, **__: Any) -> None:
        raise RuntimeError("injected commit failure token=private-test-token")

    monkeypatch.setattr(store, "mark_terminal", fail)
    await _cancel_run(monkeypatch, provider, _Gateway(tmp_path / "a"), store)

    row = await _row(maker)
    assert "delete_session" not in provider.calls
    assert row.omnigent_session_id == SESSION
    assert "capture_receipt" not in row.metadata_
    assert "private-test-token" not in caplog.text
    assert "capture_receipt_uncommitted" in caplog.text


async def test_cancellation_without_durable_store_keeps_session(
    monkeypatch, tmp_path
) -> None:
    provider = _Omnigent()
    await _cancel_run(monkeypatch, provider, _Gateway(tmp_path / "a"), None)
    assert "delete_session" not in provider.calls


async def test_cancellation_with_evidence_capture_disabled_keeps_session(
    db, monkeypatch, tmp_path
) -> None:
    store, maker = db
    provider = _Omnigent()
    await _cancel_run(
        monkeypatch,
        provider,
        _Gateway(tmp_path / "a"),
        store,
        capture={"evidence": False},
    )
    assert "delete_session" not in provider.calls
    assert (await _row(maker)).omnigent_session_id == SESSION


async def test_cancellation_without_deletion_policy_keeps_session(
    db, monkeypatch, tmp_path
) -> None:
    store, maker = db
    provider = _Omnigent()
    await _cancel_run(
        monkeypatch,
        provider,
        _Gateway(tmp_path / "a"),
        store,
        capture={"deleteOmnigentSessionAfterHarvest": False},
    )
    row = await _row(maker)
    assert "stop_session" in provider.calls
    assert "delete_session" not in provider.calls
    assert "capture_receipt" not in row.metadata_


@pytest.mark.parametrize(
    "state",
    [
        {},
        {"diff_error": _error(404)},
        {"diff_error": OmnigentPatchUnsupportedError("not a complete patch")},
        {"changed": [{"path": "gone.py", "status": "deleted"}]},
        {"children": {"child-1": [{"id": "c-1"}]}},
    ],
    ids=[
        "everything_saved",
        "diff_unsupported",
        "diff_not_a_patch",
        "deleted_file",
        "child_session",
    ],
)
async def test_cancellation_deletes_once_after_verified_save(
    state, db, monkeypatch, tmp_path
) -> None:
    store, maker = db
    provider = _Omnigent(
        items=[{"id": f"item-{i}", "type": "message"} for i in range(130)], **state
    )

    await _cancel_run(monkeypatch, provider, _Gateway(tmp_path / "a"), store)

    row = await _row(maker)
    assert provider.deletions == 1
    assert provider.calls.count("delete_session") == 1
    assert row.status == "canceled"
    assert row.omnigent_session_id is None
    assert row.metadata_[PROVIDER_SESSION_DELETED_KEY]
    assert row.metadata_["capture_receipt"]["missingEvidence"] == []
    # The whole transcript stays readable, not only the snapshot's last 100.
    history = await _history(monkeypatch, row, tmp_path / "a")
    assert [item["id"] for item in history] == [f"item-{i}" for i in range(130)]
    binding = await store.resolve_chat_binding(workflow_id=row.moonmind_workflow_id)
    assert binding.state == CHAT_BINDING_STATE_ENDED


async def test_cancellation_confirms_deletion_after_lost_acknowledgement(
    db, monkeypatch, tmp_path
) -> None:
    store, maker = db
    provider = _Omnigent(delete_error=_error(504, "acknowledgement lost"))

    await _cancel_run(monkeypatch, provider, _Gateway(tmp_path / "a"), store)

    row = await _row(maker)
    assert provider.calls.count("delete_session") == 1
    assert row.omnigent_session_id is None
    assert row.metadata_[PROVIDER_SESSION_DELETED_KEY]


async def test_unconfirmed_deletion_stays_listed_until_it_is_finished(
    db, monkeypatch, tmp_path
) -> None:
    from moonmind.omnigent.session_deletion import delete_captured_session

    store, maker = db
    gateway = _Gateway(tmp_path / "a")
    provider = _Omnigent(
        delete_error=_error(None, "connection dropped"), delete_takes_effect=False
    )
    await _cancel_run(monkeypatch, provider, gateway, store)

    row = await _row(maker)
    assert row.status == "canceled"
    assert row.omnigent_session_id == SESSION
    assert PROVIDER_SESSION_DELETED_KEY not in row.metadata_
    recent = datetime.now(UTC) - timedelta(hours=1)
    assert await store.list_unconfirmed_session_deletions(requested_after=recent) == [
        SESSION
    ]
    later = datetime.now(UTC) + timedelta(hours=1)
    assert await store.list_unconfirmed_session_deletions(requested_after=later) == []

    provider.delete_error, provider.delete_takes_effect = None, True
    await delete_captured_session(
        store=store, client=provider, artifact_gateway=gateway, session_id=SESSION
    )
    assert provider.deletions == 1
    assert (await _row(maker)).omnigent_session_id is None
    assert await store.list_unconfirmed_session_deletions(requested_after=recent) == []


# --- bridge harvest and delete -----------------------------------------------


@pytest.mark.parametrize("case", SAVE_FAILURES)
async def test_bridge_keeps_session_when_save_is_unproven(case, db, tmp_path) -> None:
    store, maker = db
    await _seed(store)
    state, failed_write = SAVE_FAILURES[case]
    provider = _Omnigent(**state)
    proxy = _proxy(store, provider, _Gateway(tmp_path / "a", fail=failed_write))

    try:
        harvested = await proxy.harvest_session(SESSION)
    except OmnigentBridgeError:
        assert case in {"final_snapshot_read", "manifest_write"}
    else:
        assert harvested["status"] == "incomplete"
        assert harvested["moonmind"]["diagnostics"]
    provider.failures.pop("get_session", None)
    with pytest.raises(OmnigentBridgeError) as refused:
        await proxy.delete_session(SESSION)

    assert refused.value.code == "omnigent_bridge_harvest_required"
    assert refused.value.status_code == 409
    assert "delete_session" not in provider.calls
    row = await _row(maker)
    assert row.omnigent_session_id == SESSION
    assert row.final_snapshot_ref is None


async def test_bridge_keeps_session_when_receipt_commit_fails(
    db, monkeypatch, tmp_path
) -> None:
    store, _maker = db
    await _seed(store)
    provider = _Omnigent()
    proxy = _proxy(store, provider, _Gateway(tmp_path / "a"))

    async def fail(*_: Any, **__: Any) -> None:
        raise RuntimeError("injected commit failure")

    monkeypatch.setattr(store, "record_capture_receipt", fail)
    with pytest.raises(RuntimeError):
        await proxy.harvest_session(SESSION)
    with pytest.raises(OmnigentBridgeError):
        await proxy.delete_session(SESSION)
    assert "delete_session" not in provider.calls


async def test_bridge_ignores_completion_timestamp_without_receipt(
    db, tmp_path
) -> None:
    """A row harvested before receipts existed never proved what was saved."""

    store, maker = db
    await _seed(store)
    async with maker() as session:
        row = (await session.execute(select(OmnigentBridgeSession))).scalar_one()
        row.metadata_ = {
            **row.metadata_,
            "resource_harvest_completed_at": "2026-01-01T00:00:00+00:00",
        }
        await session.commit()
    provider = _Omnigent()

    with pytest.raises(OmnigentBridgeError) as refused:
        await _proxy(store, provider, _Gateway(tmp_path / "a")).delete_session(SESSION)
    assert refused.value.code == "omnigent_bridge_harvest_required"
    assert "delete_session" not in provider.calls


async def test_bridge_policy_disabled_keeps_harvested_session(db, tmp_path) -> None:
    store, _maker = db
    await _seed(store)
    provider = _Omnigent()
    proxy = _proxy(store, provider, _Gateway(tmp_path / "a"), delete=False)

    assert (await proxy.harvest_session(SESSION))["status"] == "completed"
    with pytest.raises(OmnigentBridgeError) as refused:
        await proxy.delete_session(SESSION)
    assert refused.value.code == "omnigent_bridge_capability_unavailable"
    assert "delete_session" not in provider.calls


async def test_bridge_keeps_session_that_continued_after_harvest(db, tmp_path) -> None:
    store, _maker = db
    await _seed(store)
    provider = _Omnigent()
    proxy = _proxy(store, provider, _Gateway(tmp_path / "a"))
    await proxy.harvest_session(SESSION)

    provider.items.append({"id": "item-2", "type": "message"})
    with pytest.raises(OmnigentBridgeError) as refused:
        await proxy.delete_session(SESSION)
    assert refused.value.public_details["reason"] == "session_changed_after_capture"
    assert "delete_session" not in provider.calls

    await proxy.harvest_session(SESSION)
    await proxy.delete_session(SESSION)
    assert provider.deletions == 1


async def test_bridge_keeps_session_whose_saved_copy_is_gone(db, tmp_path) -> None:
    store, _maker = db
    await _seed(store)
    provider = _Omnigent()
    proxy = _proxy(store, provider, _Gateway(tmp_path / "a"))
    await proxy.harvest_session(SESSION)
    for saved in (tmp_path / "a").rglob("output.omnigent.snapshot.final.json"):
        saved.unlink()

    with pytest.raises(OmnigentBridgeError) as refused:
        await proxy.delete_session(SESSION)
    assert refused.value.public_details["reason"] == "saved_copy_unreadable"
    assert "delete_session" not in provider.calls


async def test_bridge_saves_archived_children_before_deletion(db, tmp_path) -> None:
    """Agents archive the children they close, and deletion removes those too."""

    store, maker = db
    await _seed(store)
    provider = _Omnigent(
        children={"closed": [{"id": "c-1"}], "nested": [{"id": "n-1"}]},
        parents={"nested": "closed"},
        archived={"closed"},
    )
    proxy = _proxy(store, provider, _Gateway(tmp_path / "a"))
    assert (await proxy.harvest_session(SESSION))["status"] == "completed"

    gateway = LocalOmnigentArtifactGateway(root=tmp_path / "a")
    row = await _row(maker)
    manifest = json.loads(await gateway.read_text(row.capture_manifest_ref))
    assert {entry["childSessionId"] for entry in manifest["childSessionEvidence"]} == {
        "closed",
        "nested",
    }
    await proxy.delete_session(SESSION)
    assert provider.deletions == 1


@pytest.mark.parametrize("nested", [True, False])
async def test_bridge_saves_archived_native_sub_agents_before_deletion(
    nested, db, tmp_path
) -> None:
    """No listing names these once archived; only their parent's transcript does."""

    delegated = partial(delegated_item, nested=nested)
    store, maker = db
    await _seed(store)
    provider = _Omnigent(
        items=[{"id": "item-1", "type": "message"}, delegated("mirrored")],
        children={"mirrored": [delegated("nested")], "nested": [{"id": "n-1"}]},
        parents={"nested": "mirrored"},
        archived={"mirrored"},
        ungranted={"mirrored", "nested"},
    )
    proxy = _proxy(store, provider, _Gateway(tmp_path / "a"))
    assert (await proxy.harvest_session(SESSION))["status"] == "completed"

    gateway = LocalOmnigentArtifactGateway(root=tmp_path / "a")
    row = await _row(maker)
    manifest = json.loads(await gateway.read_text(row.capture_manifest_ref))
    assert manifest["childSessions"] == 2
    listed = await gateway.read_text(manifest["childSessionsRef"])
    assert [json.loads(line)["childSessionId"] for line in listed.splitlines()] == [
        "mirrored",
        "nested",
    ]
    assert all(entry["snapshotRef"] for entry in manifest["childSessionEvidence"])
    await proxy.delete_session(SESSION)
    assert provider.deletions == 1


@pytest.mark.parametrize("earlier_snapshot", [False, True])
async def test_bridge_deletes_shared_session_once_and_keeps_history(
    earlier_snapshot, db, monkeypatch, tmp_path
) -> None:
    """Continuation turns give one provider session several bridge rows.

    Chat reads whichever row is newest, not the one the harvest wrote to.
    """

    store, maker = db
    await _seed(store)
    await _seed(store, "idem-1:terminal-contract:1")
    gateway = _Gateway(tmp_path / "a")
    if earlier_snapshot:
        ref = await gateway.write_json(
            request=_request(),
            name="earlier.json",
            payload={"id": SESSION, "items": []},
            link_type="output.omnigent.snapshot.final",
        )
        async with maker() as session:
            for row in await session.scalars(select(OmnigentBridgeSession)):
                row.final_snapshot_ref = ref
            await session.commit()
    provider = _Omnigent(children={"child-1": []})
    proxy = _proxy(store, provider, gateway)

    assert (await proxy.harvest_session(SESSION))["status"] == "completed"
    assert await proxy.delete_session(SESSION) == {"ok": True}

    assert provider.deletions == 1
    for key in ("idem-1", "idem-1:terminal-contract:1"):
        row = await _row(maker, key)
        assert row.omnigent_session_id is None
        assert row.metadata_[PROVIDER_SESSION_DELETED_KEY]
        history = await _history(monkeypatch, row, tmp_path / "a")
        assert [item["id"] for item in history] == ["item-1"]
        agents = await bridge_router._saved_child_sessions_page(
            row, chat_binding_id="brs-1"
        )
        assert len(agents["data"]) == 1
        assert agents["has_more"] is False
    binding = await store.resolve_chat_binding(workflow_id="mm:w1")
    assert binding.state == CHAT_BINDING_STATE_ENDED


async def test_bridge_history_resolves_as_ended_after_deletion(db, tmp_path) -> None:
    store, _maker = db
    await _seed(store)
    proxy = _proxy(store, _Omnigent(), _Gateway(tmp_path / "a"))
    await proxy.harvest_session(SESSION)
    await proxy.delete_session(SESSION)

    binding = await store.resolve_chat_binding(workflow_id="mm:w1")
    assert binding.state == CHAT_BINDING_STATE_ENDED


async def test_bridge_retry_after_lost_acknowledgement_deletes_once(
    db, tmp_path
) -> None:
    store, maker = db
    await _seed(store)
    provider = _Omnigent(delete_error=_error(504, "acknowledgement lost"))
    proxy = _proxy(store, provider, _Gateway(tmp_path / "a"))
    await proxy.harvest_session(SESSION)

    # The check that would confirm the deletion is lost as well.
    delete_session = provider.delete_session

    async def drop_everything(session_id: str) -> dict[str, Any]:
        try:
            return await delete_session(session_id)
        finally:
            provider.exists = True
            provider.failures["get_session"] = _error(503)

    provider.delete_session = drop_everything
    with pytest.raises(OmnigentBridgeError):
        await proxy.delete_session(SESSION)
    assert (await _row(maker)).omnigent_session_id == SESSION

    provider.failures.clear()
    provider.exists = False
    assert await proxy.delete_session(SESSION) == {"ok": True}
    assert provider.calls.count("delete_session") == 1
    assert (await _row(maker)).metadata_[PROVIDER_SESSION_DELETED_KEY]


async def test_bridge_missing_session_is_not_reported_as_our_deletion(
    db, tmp_path
) -> None:
    """A 404 also means "no access", so it proves nothing before we delete."""

    store, maker = db
    await _seed(store)
    provider = _Omnigent()
    proxy = _proxy(store, provider, _Gateway(tmp_path / "a"))
    await proxy.harvest_session(SESSION)
    provider.exists = False

    with pytest.raises(OmnigentBridgeError) as missing:
        await proxy.delete_session(SESSION)
    assert missing.value.status_code == 404
    row = await _row(maker)
    assert row.omnigent_session_id == SESSION
    assert PROVIDER_SESSION_DELETED_KEY not in row.metadata_


async def test_harvest_publishes_artifacts_owned_by_the_session_workflow(
    db, tmp_path
) -> None:
    store, maker = db
    await _seed(store)
    owners: list[str] = []

    class _Owned(_Gateway):
        async def write_bytes(self, *, request, **kwargs: Any) -> str:
            owners.append(request.step_execution.workflow_id)
            return await super().write_bytes(request=request, **kwargs)

    harvested = await _proxy(
        store, _Omnigent(), _Owned(tmp_path / "a")
    ).harvest_session(SESSION)

    assert set(owners) == {"mm:w1"}
    row = await _row(maker)
    manifest = json.loads(
        await LocalOmnigentArtifactGateway(root=tmp_path / "a").read_text(
            row.capture_manifest_ref
        )
    )
    assert manifest["omnigentSessionId"] == SESSION
    groups = {group["groupKey"]: group for group in harvested["resources"]["groups"]}
    assert groups["session_files"]["resources"][0]["artifactRef"]


# --- the production artifact store -------------------------------------------


@pytest.fixture()
def durable_gateway(db, monkeypatch, tmp_path):
    _store, maker = db
    monkeypatch.setattr(settings.workflow, "temporal_artifact_backend", "local_fs")
    monkeypatch.setattr(
        settings.workflow, "temporal_artifact_root", str(tmp_path / "blobs")
    )
    monkeypatch.setattr(bridge_router, "async_session_maker", maker)
    return TemporalOmnigentArtifactGateway(maker)


@pytest.mark.parametrize("path", ["cancellation", "bridge"])
async def test_durable_history_is_readable_by_its_workflow_after_deletion(
    path, db, durable_gateway, monkeypatch
) -> None:
    store, maker = db
    provider = _Omnigent()
    if path == "bridge":
        await _seed(store)
        proxy = _proxy(store, provider, durable_gateway)
        await proxy.harvest_session(SESSION)
        await proxy.delete_session(SESSION)
    else:
        await _cancel_run(
            monkeypatch,
            provider,
            durable_gateway,
            store,
            step=AgentRuntimeStepExecutionLaunch(
                workflowId="mm:w1",
                runId="run-1",
                logicalStepId="implement",
                executionOrdinal=1,
                stepExecutionId="mm:w1:run-1:implement:execution:1",
                runtimeContextPolicy="fresh_agent_run",
            ),
        )

    assert provider.deletions == 1
    captured = await bridge_router._captured_terminal_snapshot(await _row(maker))
    assert [item["id"] for item in captured["items"]] == ["item-1"]


async def test_transcript_too_large_for_the_store_keeps_the_session(
    db, durable_gateway, monkeypatch
) -> None:
    """The latest items are still saved when the store refuses all of them."""

    store, maker = db
    monkeypatch.setattr(
        settings.workflow, "temporal_artifact_direct_upload_max_bytes", 300_000
    )
    items = [{"id": f"item-{i}", "type": "message"} for i in range(130)]
    for item in items[:30]:
        item["content"] = "long tool output " * 1000
    provider = _Omnigent(items=items)
    await _cancel_run(
        monkeypatch,
        provider,
        durable_gateway,
        store,
        step=AgentRuntimeStepExecutionLaunch(
            workflowId="mm:w1",
            runId="run-1",
            logicalStepId="implement",
            executionOrdinal=1,
            stepExecutionId="mm:w1:run-1:implement:execution:1",
            runtimeContextPolicy="fresh_agent_run",
        ),
    )

    row = await _row(maker)
    assert "delete_session" not in provider.calls
    assert row.omnigent_session_id == SESSION
    assert "transcript_too_large" in json.dumps(row.metadata_["capture_receipt"])
    captured = await bridge_router._captured_terminal_snapshot(row)
    notice, *saved = captured["items"]
    assert notice["code"] == "moonmind_transcript_incomplete"
    assert [item["id"] for item in saved] == [f"item-{i}" for i in range(30, 130)]


async def test_session_is_kept_when_its_workflow_cannot_read_the_saved_copy(
    db, durable_gateway, monkeypatch
) -> None:
    """Artifacts of a run without step identity have no execution link."""

    store, maker = db
    provider = _Omnigent()
    await _cancel_run(monkeypatch, provider, durable_gateway, store)

    assert "delete_session" not in provider.calls
    row = await _row(maker)
    assert row.omnigent_session_id == SESSION
    events = await store.list_events(row.bridge_session_id)
    assert "saved_copy_unreadable" in {event.metadata_.get("code") for event in events}


async def test_session_is_kept_when_another_owner_would_lose_its_history(
    db, durable_gateway
) -> None:
    """Every workflow sharing the session must be able to read the saved copy."""

    store, _maker = db
    await _seed(store)
    await _seed(store, "idem-2", workflow_id="mm:w2")
    provider = _Omnigent()
    proxy = _proxy(store, provider, durable_gateway)
    await proxy.harvest_session(SESSION)

    with pytest.raises(OmnigentBridgeError) as refused:
        await proxy.delete_session(SESSION)
    assert refused.value.public_details["reason"] == "saved_copy_unreadable"
    assert provider.deletions == 0


async def test_unconfirmed_deletion_query_runs_on_postgresql() -> None:
    from sqlalchemy.dialects import postgresql

    statements = []

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

        async def scalars(self, statement):
            statements.append(statement)
            return []

    await OmnigentBridgeSessionStore(_Session).list_unconfirmed_session_deletions(
        requested_after=datetime.now(UTC)
    )
    sql = str(
        statements[0].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "#>> '{capture_receipt, deletionRequestedAt}'" in sql
