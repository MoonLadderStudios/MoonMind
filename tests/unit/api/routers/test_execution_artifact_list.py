"""Route-to-database tests for one execution's artifact list.

The Evidence tab polls this list while a run is active. A page must cost a
fixed number of SQL statements however many artifacts it holds, decide each
artifact's read once per request, page without losing or repeating anything,
and return for every artifact exactly what reading that artifact alone does.
"""

from __future__ import annotations

import itertools
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.api.routers.temporal_artifacts import (
    _get_temporal_artifact_service,
    router,
)
from api_service.auth_providers import get_artifact_access
from api_service.db import base as db_base
from api_service.db import models as db_models
from moonmind.omnigent.bridge_store import SEALED_JOURNAL_CHUNKS_KEY
from moonmind.security import run_access
from moonmind.security.operator_admission import OperatorAdmission
from moonmind.utils.logging import EVIDENCE_TRANSFORMATION_VERSION
from moonmind.workflows.temporal.artifacts import (
    ArtifactAccessContext,
    LocalTemporalArtifactStore,
    TemporalArtifactRepository,
    TemporalArtifactService,
    TemporalArtifactUnavailableError,
)

pytestmark = [pytest.mark.asyncio]

ALICE = str(uuid4())
BOB = str(uuid4())
ADMIN = str(uuid4())
OPERATOR = "00000000-0000-0000-0000-000000000000"
RUN = "mm:alice-evidence"
BOB_RUN = "mm:bob-evidence"
NAMESPACE = "default"
RUN_ID = "run-1"
LIST = f"/api/executions/{NAMESPACE}/{RUN}/{RUN_ID}/artifacts"
NOW = datetime.now(UTC)
BASE = NOW - timedelta(days=2)
# One of each kind of evidence a running Omnigent step leaves, in a cycle.
KINDS = (
    "journal",
    "workspace",
    "restricted",
    "pinned",
    "expired",
    "quarantined",
    "deleted",
    "duplicate",
    "report",
    "workspace",
)
# Per-item repository reads the list must not make.
PER_ITEM_READS = (
    "list_links",
    "get_pin",
    "principal_owns_linked_execution",
    "has_saved_definition_reference",
    "has_active_journal_reference",
    "list_live_use_claims",
)


def person(owner_id: str, *, admin: bool = False) -> ArtifactAccessContext:
    return ArtifactAccessContext.for_operator(
        OperatorAdmission(via="loopback", owner_id=owner_id, is_admin=admin)
    )


@pytest.fixture
def evidence_database(tmp_path):
    """Opens a fresh database; the PostgreSQL run of these tests replaces it."""
    opened = itertools.count()

    @asynccontextmanager
    async def open_database():
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{tmp_path}/evidence-{next(opened)}.db"
        )
        async with engine.begin() as conn:
            await conn.run_sync(db_models.Base.metadata.create_all)
        try:
            yield sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        finally:
            await engine.dispose()

    return open_database


@asynccontextmanager
async def _instance(evidence_database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async with evidence_database() as maker:
        async with _serve(maker, tmp_path, monkeypatch) as instance:
            yield instance


@asynccontextmanager
async def _serve(maker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    statements: list[str] = []
    event.listen(
        maker.kw["bind"].sync_engine,
        "before_cursor_execute",
        lambda _conn, _cursor, statement, *_args: statements.append(statement),
    )
    # Run ownership and administrator reads use their own sessions.
    monkeypatch.setattr(db_base, "async_session_maker", maker)

    async def unknown_to_temporal(workflow_id):
        raise LookupError(workflow_id)

    monkeypatch.setattr(
        run_access,
        "_temporal",
        lambda: SimpleNamespace(describe_workflow=unknown_to_temporal),
    )
    caller = {"access": person(OPERATOR)}

    async def service():
        # A session per request, as the API's own dependency gives.
        async with maker() as session:
            yield TemporalArtifactService(
                TemporalArtifactRepository(session),
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[_get_temporal_artifact_service] = service
    app.dependency_overrides[get_artifact_access] = lambda: caller["access"]
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:

        async def get(path, access=None, **params):
            caller["access"] = access or person(OPERATOR)
            statements.clear()
            response = await client.get(path, params=params)
            return response, len(statements)

        yield SimpleNamespace(get=get, maker=maker)


def _artifact(artifact_id, index, **fields):
    return db_models.TemporalArtifact(
        artifact_id=artifact_id,
        created_at=BASE + timedelta(seconds=index),
        created_by_principal=fields.pop("creator", f"workflow:{RUN}"),
        content_type=fields.pop("content_type", "text/plain"),
        size_bytes=fields.pop("size_bytes", 128),
        sha256="0" * 64,
        storage_key=f"evidence/{artifact_id}",
        status=fields.pop("status", db_models.TemporalArtifactStatus.COMPLETE),
        **fields,
    )


def _link(artifact_id, index, link_type, *, run=RUN, offset=0, label=None):
    return db_models.TemporalArtifactLink(
        artifact_id=artifact_id,
        namespace=NAMESPACE,
        workflow_id=run,
        run_id=RUN_ID,
        link_type=link_type,
        label=label or link_type,
        created_at=BASE + timedelta(seconds=index, milliseconds=offset),
    )


async def _seed(maker, count: int, *, owner: str = OPERATOR, start: int = 0):
    """A running execution of ``owner`` with ``count`` linked artifacts."""

    expired = NOW - timedelta(hours=1)
    async with maker() as session:
        if start == 0:
            session.add(
                db_models.TemporalExecutionCanonicalRecord(
                    namespace=NAMESPACE,
                    workflow_id=RUN,
                    run_id=RUN_ID,
                    workflow_type=db_models.TemporalWorkflowType.USER_WORKFLOW,
                    state=db_models.MoonMindWorkflowState.EXECUTING,
                    owner_type=db_models.TemporalExecutionOwnerType.USER,
                    owner_id=owner,
                    entry="run",
                )
            )
        journal: list[str] = []
        for index in range(start, start + count):
            kind = KINDS[index % len(KINDS)]
            artifact_id = f"art_{index:05d}"
            if kind == "journal":
                # Expired chunks the live session's sealed journal still holds.
                journal.append(artifact_id)
                session.add(
                    _artifact(
                        artifact_id,
                        index,
                        content_type="application/x-ndjson",
                        retention_class=db_models.TemporalArtifactRetentionClass.EPHEMERAL,
                        expires_at=expired,
                        metadata_json={"name": f"runtime.omnigent.sse.{index}.jsonl"},
                    )
                )
                links = [("runtime.omnigent.sse.normalized", 0)]
            elif kind == "restricted":
                preview_id = f"art_{index:05d}_preview"
                session.add(
                    _artifact(
                        artifact_id,
                        index,
                        redaction_level=db_models.TemporalArtifactRedactionLevel.RESTRICTED,
                        metadata_json={"preview_artifact_id": preview_id},
                    )
                )
                session.add(
                    _artifact(
                        preview_id,
                        index,
                        redaction_level=db_models.TemporalArtifactRedactionLevel.PREVIEW_ONLY,
                        metadata_json={
                            "preview_of": artifact_id,
                            "transformation": EVIDENCE_TRANSFORMATION_VERSION,
                        },
                    )
                )
                links = [("output.omnigent.workspace_diff", 0)]
            else:
                fields = {}
                if kind in {"pinned", "expired"}:
                    fields["expires_at"] = expired
                if kind == "quarantined":
                    fields["metadata_json"] = {"quarantine": True}
                if kind == "deleted":
                    fields["status"] = db_models.TemporalArtifactStatus.DELETED
                    fields["deleted_at"] = NOW
                session.add(_artifact(artifact_id, index, **fields))
                links = {
                    "workspace": [("output.omnigent.workspace_file", 0)],
                    "duplicate": [("output.primary", 0), ("input.context", 5)],
                    "report": [("report.primary", 0)],
                }.get(kind, [("output.primary", 0)])
            await session.flush()
            for link_type, offset in links:
                session.add(_link(artifact_id, index, link_type, offset=offset))
            if kind == "pinned":
                session.add(
                    db_models.TemporalArtifactPin(
                        artifact_id=artifact_id, pinned_by_principal=owner
                    )
                )
        if journal:
            session.add(
                db_models.OmnigentBridgeSession(
                    bridge_session_id=f"live-{start}",
                    provider="codex",
                    compatibility_profile="default",
                    moonmind_workflow_id=RUN,
                    moonmind_agent_run_id="agent-run",
                    idempotency_key=f"journal-{start}",
                    omnigent_endpoint_ref="endpoint",
                    host_type="proxy",
                    status="active",
                    metadata_={
                        SEALED_JOURNAL_CHUNKS_KEY: [
                            {"raw": artifact_id, "normalized": artifact_id}
                            for artifact_id in journal
                        ]
                    },
                )
            )
        await session.commit()


def _ids(response):
    assert response.status_code == 200, response.text
    return [item["artifact_id"] for item in response.json()["artifacts"]]


@pytest.fixture
def per_item_reads(monkeypatch):
    """Count per-artifact repository reads made by any request."""

    calls: Counter = Counter()
    for name in PER_ITEM_READS:
        original = getattr(TemporalArtifactRepository, name)

        def counted(self, *args, __name=name, __original=original, **kwargs):
            calls[__name] += 1
            return __original(self, *args, **kwargs)

        monkeypatch.setattr(TemporalArtifactRepository, name, counted)
    return calls


@pytest.mark.parametrize("limit", [None, 200])
async def test_list_costs_fixed_statements_for_1_100_and_1000_items(
    evidence_database, tmp_path, monkeypatch, per_item_reads, limit
):
    costs = {}
    for count in (1, 100, 1000):
        directory = tmp_path / f"{count}"
        directory.mkdir()
        async with _instance(evidence_database, directory, monkeypatch) as instance:
            await _seed(instance.maker, count)
            params = {} if limit is None else {"limit": limit}
            per_item_reads.clear()
            response, costs[count] = await instance.get(LIST, **params)
            ids = _ids(response)
            assert len(ids) == min(count, limit or count)
            body = response.json()
            assert (body["next_cursor"] is not None) is (count > (limit or count))
            # The list path reads nothing per artifact.
            assert not per_item_reads, per_item_reads
    # One page query and one bulk read per kind of fact, at any size.
    assert costs[1000] == costs[100] <= 6, costs
    assert costs[1] <= costs[100], costs


async def test_pages_reach_every_item_once_in_list_order(
    evidence_database, tmp_path, monkeypatch
):
    async with _instance(evidence_database, tmp_path, monkeypatch) as instance:
        await _seed(instance.maker, 47)
        whole, _cost = await instance.get(LIST)
        expected = _ids(whole)
        assert len(expected) == 47
        # Newest link first; an artifact linked twice sorts by its newest link.
        assert expected == [f"art_{index:05d}" for index in reversed(range(47))]

        walked: list[str] = []
        cursor = None
        while True:
            params = {"limit": 10} | ({"cursor": cursor} if cursor else {})
            response, _cost = await instance.get(LIST, **params)
            page = _ids(response)
            walked.extend(page)
            cursor = response.json()["next_cursor"]
            if cursor is None:
                break
            assert len(page) == 10 and cursor == page[-1]
            if len(walked) == 20:
                # Newer evidence arriving mid-walk does not shift older pages.
                await _seed(instance.maker, 3, start=900)
        assert walked == expected

        filtered, _cost = await instance.get(LIST, link_type="output.primary", limit=2)
        cursor = filtered.json()["next_cursor"]
        rest, _cost = await instance.get(
            LIST, link_type="output.primary", cursor=cursor
        )
        everything, _cost = await instance.get(LIST, link_type="output.primary")
        assert _ids(filtered) + _ids(rest) == _ids(everything)

        async with instance.maker() as session:
            await session.execute(
                delete(db_models.TemporalArtifactLink).where(
                    db_models.TemporalArtifactLink.artifact_id == "art_00000"
                )
            )
            await session.commit()
        stale, _cost = await instance.get(LIST, cursor="art_00000")
        assert stale.status_code == 422
        assert "start again" in stale.json()["detail"]["message"]


async def _mixed_owner_run(maker):
    """Alice's running execution, with one artifact Bob made and one he links."""

    await _seed(maker, 30, owner=ALICE)
    async with maker() as session:
        session.add(
            db_models.TemporalExecutionCanonicalRecord(
                namespace=NAMESPACE,
                workflow_id=BOB_RUN,
                run_id=RUN_ID,
                workflow_type=db_models.TemporalWorkflowType.USER_WORKFLOW,
                state=db_models.MoonMindWorkflowState.COMPLETED,
                owner_type=db_models.TemporalExecutionOwnerType.USER,
                owner_id=BOB,
                entry="run",
            )
        )
        session.add(_artifact("art_bob_made", 40, creator=BOB))
        session.add(_artifact("art_bob_shared", 41, creator="service:uploads"))
        await session.flush()
        session.add(_link("art_bob_made", 40, "input.attachment"))
        session.add(_link("art_bob_shared", 41, "input.attachment"))
        session.add(_link("art_bob_shared", 41, "output.primary", run=BOB_RUN))
        # A preview linked to the run reads through its restricted source.
        session.add(_link("art_00002_preview", 42, "output.preview"))
        await session.commit()


async def test_listing_matches_reading_each_artifact_alone(
    evidence_database, tmp_path, monkeypatch, per_item_reads
):
    callers = {
        "operator": person(OPERATOR),
        "alice": person(ALICE),
        "bob": person(BOB),
        "admin": person(ADMIN, admin=True),
    }

    async def listed_like_alone(instance, everything):
        listed = {}
        for name, access in callers.items():
            per_item_reads.clear()
            response, _cost = await instance.get(LIST, access=access)
            assert not per_item_reads, (name, per_item_reads)
            items = {item["artifact_id"]: item for item in response.json()["artifacts"]}
            listed[name] = items
            for artifact_id in everything:
                alone, _cost = await instance.get(
                    f"/api/artifacts/{artifact_id}", access=access
                )
                if artifact_id in items:
                    # Same links, pin, preview, raw decision and default read.
                    assert alone.status_code == 200, (name, artifact_id)
                    assert items[artifact_id] == alone.json(), (name, artifact_id)
                else:
                    # Denied items answer as missing ones, here as there.
                    assert alone.status_code == 404, (name, artifact_id)
        return listed

    async with _instance(evidence_database, tmp_path, monkeypatch) as instance:
        await _mixed_owner_run(instance.maker)
        async with instance.maker() as session:
            everything = list(
                await session.scalars(
                    select(db_models.TemporalArtifactLink.artifact_id)
                    .where(db_models.TemporalArtifactLink.workflow_id == RUN)
                    .distinct()
                )
            )
        listed = await listed_like_alone(instance, everything)

        assert len(listed["alice"]) == len(listed["admin"]) == len(everything)
        assert listed["operator"].keys() == listed["alice"].keys()
        # Bob sees what he made and what he linked to his own run, nothing else.
        assert set(listed["bob"]) == {"art_bob_made", "art_bob_shared"}
        bob_page, _cost = await instance.get(LIST, access=callers["bob"], limit=2)
        assert bob_page.json()["next_cursor"] is None

        alice = listed["alice"]
        restricted = "art_00002"
        assert alice[restricted]["raw_access_allowed"] is True
        assert listed["admin"][restricted]["raw_access_allowed"] is False
        assert (
            listed["admin"][restricted]["default_read_ref"]["artifact_id"]
            == f"{restricted}_preview"
        )
        assert listed["admin"][f"{restricted}_preview"]["raw_access_allowed"] is True
        assert alice["art_00005"]["raw_access_allowed"] is False  # quarantined
        assert alice["art_00006"]["raw_access_allowed"] is False  # deleted
        assert alice["art_00003"]["pinned"] is True
        # While the run is active it holds even its expired evidence.
        for expired in ("art_00000", "art_00003", "art_00004"):
            assert alice[expired]["raw_access_allowed"] is True, expired
        duplicate = alice["art_00007"]
        assert sorted(link["link_type"] for link in duplicate["links"]) == [
            "input.context",
            "output.primary",
        ]

        async with instance.maker() as session:
            record = await session.get(db_models.TemporalExecutionCanonicalRecord, RUN)
            record.state = db_models.MoonMindWorkflowState.COMPLETED
            record.close_status = db_models.TemporalExecutionCloseStatus.COMPLETED
            await session.commit()
        alice = (await listed_like_alone(instance, everything))["alice"]
        # Once it ends, only a pin or the live journal still holds them.
        assert alice["art_00004"]["raw_access_allowed"] is False
        assert alice["art_00003"]["raw_access_allowed"] is True
        assert alice["art_00000"]["raw_access_allowed"] is True


async def test_a_cursor_the_caller_cannot_read_answers_like_a_missing_run(
    evidence_database, tmp_path, monkeypatch
):
    async with _instance(evidence_database, tmp_path, monkeypatch) as instance:
        await _mixed_owner_run(instance.maker)
        bob = person(BOB)
        missing = LIST.replace(RUN, "mm:nobody-evidence")
        # Alice's artifacts, one with older ones after it, and one that never was.
        for cursor in ("art_00010", "art_00000", "art_nobody"):
            for limit in (5, None):
                params = {"cursor": cursor} | ({"limit": limit} if limit else {})
                hers, _cost = await instance.get(LIST, access=bob, **params)
                nobodys, _cost = await instance.get(missing, access=bob, **params)
                assert hers.status_code == nobodys.status_code == 422, cursor
                assert hers.json() == nobodys.json(), cursor

        # A cursor from his own page still continues it.
        first, _cost = await instance.get(LIST, access=bob, limit=1)
        assert _ids(first) == ["art_bob_shared"]
        rest, _cost = await instance.get(
            LIST, access=bob, limit=1, cursor=first.json()["next_cursor"]
        )
        assert _ids(rest) == ["art_bob_made"]
        assert rest.json()["next_cursor"] is None


async def test_each_read_is_decided_once_per_request_and_caller(
    evidence_database, tmp_path, monkeypatch
):
    decisions: Counter = Counter()
    recorded: Counter = Counter()
    decide = TemporalArtifactService._admitted_caller_reads
    record = run_access.record_administrator_read

    async def counted_decision(self, artifact, admission, *args, **kwargs):
        decisions[(admission.owner_id, artifact.artifact_id)] += 1
        return await decide(self, artifact, admission, *args, **kwargs)

    async def counted_record(admission, run, *, owner_id, what):
        recorded[what] += 1
        return await record(admission, run, owner_id=owner_id, what=what)

    monkeypatch.setattr(
        TemporalArtifactService, "_admitted_caller_reads", counted_decision
    )
    monkeypatch.setattr(run_access, "record_administrator_read", counted_record)
    async with _instance(evidence_database, tmp_path, monkeypatch) as instance:
        await _seed(instance.maker, 20, owner=ALICE)
        admin = person(ADMIN, admin=True)
        ids = _ids((await instance.get(LIST, access=admin))[0])
        assert len(ids) == 20
        assert decisions == Counter({(ADMIN, artifact_id): 1 for artifact_id in ids})
        assert recorded == Counter(
            {f"artifact {artifact_id}": 1 for artifact_id in ids}
        )

        # Nothing carries over to the next request or another caller.
        await instance.get(LIST, access=admin)
        await instance.get(LIST, access=person(ALICE))
        for artifact_id in ids:
            assert decisions[(ADMIN, artifact_id)] == 2
            assert decisions[(ALICE, artifact_id)] == 1
            assert recorded[f"artifact {artifact_id}"] == 2

        # Each administrator read is kept for the run's owner, once per window.
        async with instance.maker() as session:
            events = list(
                await session.scalars(
                    select(db_models.SettingsAuditEvent).where(
                        db_models.SettingsAuditEvent.event_type
                        == run_access.ADMINISTRATOR_READ_EVENT
                    )
                )
            )
        assert sorted(event.reason for event in events) == sorted(
            f"artifact {artifact_id}" for artifact_id in ids
        )
        assert {str(event.user_id) for event in events} == {ALICE}


async def test_latest_report_is_the_newest_report_link(
    evidence_database, tmp_path, monkeypatch
):
    async with _instance(evidence_database, tmp_path, monkeypatch) as instance:
        await _seed(instance.maker, 30, owner=ALICE)
        reports = ["art_00008", "art_00018", "art_00028"]

        async def latest(access):
            response, _cost = await instance.get(
                LIST, access=access, link_type="report.primary", latest_only="true"
            )
            assert response.json()["next_cursor"] is None
            return _ids(response)

        assert await latest(person(ALICE)) == ["art_00028"]
        # Linking an older report again makes it the latest one.
        async with instance.maker() as session:
            session.add(_link("art_00008", 60, "report.primary"))
            await session.commit()
        assert await latest(person(ALICE)) == ["art_00008"]
        everything, _cost = await instance.get(
            LIST, access=person(ALICE), link_type="report.primary"
        )
        assert _ids(everything) == ["art_00008", "art_00028", "art_00018"]
        assert set(_ids(everything)) == set(reports)
        # Someone who may not read the latest report gets none, not an older one.
        assert await latest(person(BOB)) == []


async def test_an_outage_while_checking_an_expired_artifact_names_it():
    class Unreachable:
        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

        async def execute(self, *args, **kwargs):
            raise OperationalError("select", {}, ConnectionError("database gone"))

    service = TemporalArtifactService(
        TemporalArtifactRepository(Unreachable()), store=object()
    )
    expired = SimpleNamespace(
        artifact_id="art_expired",
        status=db_models.TemporalArtifactStatus.COMPLETE,
        deleted_at=None,
        hard_deleted_at=None,
        expires_at=datetime.now(UTC) - timedelta(days=1),
        retention_class=db_models.TemporalArtifactRetentionClass.STANDARD,
    )

    with pytest.raises(TemporalArtifactUnavailableError) as raised:
        await service._validate_retained_availability(expired)

    assert raised.value.artifact_id == "art_expired"
    assert raised.value.code == "artifact_authority_unavailable"
