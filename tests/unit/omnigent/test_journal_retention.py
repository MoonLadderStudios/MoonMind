"""Journal rotation preserves the durable replacement before reclaiming copies."""

import json
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, exists, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.db.models import (
    Base,
    OmnigentBridgeSession,
    OmnigentObservation,
    OmnigentSession,
    TemporalArtifact,
    TemporalArtifactLink,
    TemporalArtifactRedactionLevel,
    TemporalArtifactRetentionClass,
    TemporalArtifactStatus,
)
from moonmind.omnigent import bridge_store
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from moonmind.workflows.temporal.artifacts import (
    LocalTemporalArtifactStore,
    TemporalArtifactAuthorizationError,
    TemporalArtifactRepository,
    TemporalArtifactService,
    TemporalArtifactStateError,
)
from tests.artifact_access import access_for_test


@pytest_asyncio.fixture
async def journal_sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/journal.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def journals(tmp_path, monkeypatch, journal_sessions):
    sessions = journal_sessions
    blobs = LocalTemporalArtifactStore(tmp_path / "blobs")

    def service(session):
        return TemporalArtifactService(TemporalArtifactRepository(session), store=blobs)

    monkeypatch.setattr(
        bridge_store, "_journal_artifact_service", service, raising=False
    )
    store = bridge_store.OmnigentBridgeSessionStore(sessions)
    row = await store.get_or_create(
        request=AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="journal-test",
            idempotencyKey="journal-test",
        ),
        endpoint_ref="test-endpoint",
        agent_id=None,
        agent_name=None,
        target_metadata={},
    )

    async def publish(count, *, complete=True, embedded=False, chunk=None, events=None):
        refs = []
        async with sessions() as session:
            artifacts = service(session)
            for kind in ("raw", "normalized"):
                if embedded:
                    name = f"runtime.omnigent.embedded.sse.{kind}/{count}.jsonl"
                elif chunk is None:
                    name = f"runtime.omnigent.sse.{kind}.{count:08d}.jsonl"
                else:
                    name = f"runtime.omnigent.sse.{kind}.{chunk:08d}.{count:08d}.jsonl"
                artifact, _ = await artifacts.create(
                    principal="service:omnigent-generic-host",
                    link={
                        "namespace": "default",
                        "workflow_id": "workflow-test",
                        "run_id": "run-test",
                        "link_type": f"runtime.omnigent.sse.{kind}",
                    },
                    metadata_json={
                        "name": name,
                        "correlation_id": "journal-test",
                    },
                )
                if complete:
                    await artifacts.write_complete(
                        artifact_id=artifact.artifact_id,
                        principal="service:omnigent-generic-host",
                        payload=(
                            "".join(
                                json.dumps(event) + "\n" for event in events
                            ).encode()
                            if events is not None
                            else b"event\n" * count
                        ),
                        content_type="application/x-ndjson",
                    )
                refs.append(f"artifact:{artifact.artifact_id}")
        return tuple(refs)

    yield store, row.bridge_session_id, sessions, service, blobs, publish


@pytest.mark.asyncio
@pytest.mark.parametrize("embedded", [False, True])
async def test_committed_journal_replacement_reclaims_superseded_prefix(
    journals, embedded
):
    store, session_id, sessions, service, blobs, publish = journals
    previous = await publish(1, embedded=embedded)
    replacement = await publish(2, embedded=embedded)
    await store.attach_active_journal_refs(
        session_id, raw_ref=previous[0], normalized_ref=previous[1]
    )
    await store.attach_active_journal_refs(
        session_id, raw_ref=replacement[0], normalized_ref=replacement[1]
    )
    row = await store.get_bridge_session(session_id)
    assert (row.raw_events_ref, row.normalized_events_ref) == replacement
    async with sessions() as session:
        artifacts = service(session)
        for ref in previous:
            artifact = await artifacts._repository.get_artifact(
                ref.removeprefix("artifact:")
            )
            assert artifact.hard_deleted_at is not None
            assert blobs.resolve_storage_key(artifact.storage_key).exists() is False
        for ref in replacement:
            artifact = await artifacts._repository.get_artifact(
                ref.removeprefix("artifact:")
            )
            assert artifact.status is TemporalArtifactStatus.COMPLETE
            assert blobs.read_bytes(artifact.storage_key) == b"event\nevent\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("embedded", [False, True])
async def test_event_payload_refs_follow_complete_journal_replacement(
    journals, embedded
):
    store, session_id, sessions, service, blobs, publish = journals
    previous = await publish(1, embedded=embedded)
    replacement = await publish(2, embedded=embedded)
    await store.attach_active_journal_refs(
        session_id, raw_ref=previous[0], normalized_ref=previous[1]
    )
    await store.append_events(
        session_id,
        [
            {
                "eventType": "response.delta",
                "artifactRef": previous[1],
                "textPreview": "first",
                "deduplicationKey": "first-event",
            }
        ],
    )
    await store.attach_active_journal_refs(
        session_id, raw_ref=replacement[0], normalized_ref=replacement[1]
    )
    event = (await store.list_event_page(session_id)).rows[0]
    assert event.artifact_ref == replacement[1]
    assert event.text_preview == "first"
    async with sessions() as session:
        artifacts = service(session)
        payload = await artifacts._repository.get_artifact(
            event.artifact_ref.removeprefix("artifact:")
        )
        assert blobs.read_bytes(payload.storage_key) == b"event\nevent\n"
        old = await artifacts._repository.get_artifact(
            previous[1].removeprefix("artifact:")
        )
        assert old.hard_deleted_at is not None


@pytest.mark.asyncio
async def test_delayed_event_append_uses_current_complete_journal(journals):
    store, session_id, _sessions, _service, _blobs, publish = journals
    previous = await publish(1)
    replacement = await publish(2)
    await store.attach_active_journal_refs(
        session_id, raw_ref=previous[0], normalized_ref=previous[1]
    )
    await store.attach_active_journal_refs(
        session_id, raw_ref=replacement[0], normalized_ref=replacement[1]
    )
    appended = await store.append_events(
        session_id,
        [
            {
                "eventType": "response.delta",
                "artifactRef": previous[1],
                "deduplicationKey": "delayed-event",
            }
        ],
    )
    assert appended[0].artifact_ref == replacement[1]


@pytest.mark.asyncio
async def test_backfilled_observation_keeps_original_payload_artifact(journals):
    store, session_id, sessions, service, blobs, publish = journals
    previous = await publish(1)
    replacement = await publish(2)
    await store.attach_active_journal_refs(
        session_id, raw_ref=previous[0], normalized_ref=previous[1]
    )
    async with sessions() as session:
        session.add(
            OmnigentSession(
                session_id="canonical-session",
                moonmind_workflow_id="workflow-test",
                provider="omnigent",
            )
        )
        await session.flush()
        session.add(
            OmnigentObservation(
                observation_id="backfilled-event",
                session_id="canonical-session",
                observation_type="bridge_event",
                source="legacy-backfill",
                observed_at=datetime.now(UTC),
                deduplication_key="backfilled-event",
                payload_ref=previous[1],
                source_digest="original-event-digest",
                bounded_index_={"artifact_ref": previous[1]},
            )
        )
        await session.commit()
    await store.attach_active_journal_refs(
        session_id, raw_ref=replacement[0], normalized_ref=replacement[1]
    )
    async with sessions() as session:
        observation = await session.get(OmnigentObservation, "backfilled-event")
        assert observation.payload_ref == previous[1]
        assert observation.source_digest == "original-event-digest"
        artifact = await service(session)._repository.get_artifact(
            observation.payload_ref.removeprefix("artifact:")
        )
        assert artifact.hard_deleted_at is None
        assert blobs.read_bytes(artifact.storage_key) == b"event\n"


@pytest.mark.asyncio
async def test_pending_replacement_preserves_committed_journal(journals):
    store, session_id, sessions, service, blobs, publish = journals
    previous = await publish(1)
    replacement = await publish(2, complete=False)
    await store.attach_active_journal_refs(
        session_id, raw_ref=previous[0], normalized_ref=previous[1]
    )
    with pytest.raises(RuntimeError, match="complete"):
        await store.attach_active_journal_refs(
            session_id, raw_ref=replacement[0], normalized_ref=replacement[1]
        )
    row = await store.get_bridge_session(session_id)
    assert (row.raw_events_ref, row.normalized_events_ref) == previous
    async with sessions() as session:
        for ref in previous:
            artifact = await service(session)._repository.get_artifact(
                ref.removeprefix("artifact:")
            )
            assert blobs.resolve_storage_key(artifact.storage_key).exists()


@pytest.mark.asyncio
async def test_shorter_journal_cannot_replace_verified_progress(journals):
    store, session_id, _sessions, _service, _blobs, publish = journals
    previous = await publish(2)
    replacement = await publish(1)
    await store.attach_active_journal_refs(
        session_id, raw_ref=previous[0], normalized_ref=previous[1]
    )
    with pytest.raises(RuntimeError, match="progress"):
        await store.attach_active_journal_refs(
            session_id, raw_ref=replacement[0], normalized_ref=replacement[1]
        )
    row = await store.get_bridge_session(session_id)
    assert (row.raw_events_ref, row.normalized_events_ref) == previous


@pytest.mark.asyncio
async def test_pinned_and_in_use_prefixes_remain_protected(journals):
    store, session_id, sessions, service, blobs, publish = journals
    previous = await publish(1)
    replacement = await publish(2)
    async with sessions() as session:
        artifacts = service(session)
        await artifacts.pin(
            artifact_id=previous[0].removeprefix("artifact:"),
            principal="service:operator",
            reason="keep",
        )
        await artifacts._repository.acquire_use_claim(
            artifact_id=previous[1].removeprefix("artifact:"),
            owner_principal="service:restore",
            request_id="restore-test",
            operation_kind="restore",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
        await artifacts._repository.commit()
    await store.attach_active_journal_refs(
        session_id, raw_ref=previous[0], normalized_ref=previous[1]
    )
    await store.append_events(
        session_id,
        [
            {
                "eventType": "response.delta",
                "artifactRef": previous[1],
                "deduplicationKey": "protected-event",
            }
        ],
    )
    await store.attach_active_journal_refs(
        session_id, raw_ref=replacement[0], normalized_ref=replacement[1]
    )
    assert (await store.list_events(session_id))[0].artifact_ref == replacement[1]
    async with sessions() as session:
        for ref in previous:
            artifact = await service(session)._repository.get_artifact(
                ref.removeprefix("artifact:")
            )
            assert artifact.hard_deleted_at is None
            assert blobs.resolve_storage_key(artifact.storage_key).exists()


@pytest.mark.asyncio
async def test_reclamation_failure_keeps_new_journal_and_recoverable_intent(
    journals, monkeypatch
):
    store, session_id, sessions, service, blobs, publish = journals
    previous = await publish(1)
    replacement = await publish(2)
    await store.attach_active_journal_refs(
        session_id, raw_ref=previous[0], normalized_ref=previous[1]
    )
    delete = blobs.delete

    def unavailable(_key):
        raise OSError("object store unavailable")

    monkeypatch.setattr(blobs, "delete", unavailable)
    await store.attach_active_journal_refs(
        session_id, raw_ref=replacement[0], normalized_ref=replacement[1]
    )
    row = await store.get_bridge_session(session_id)
    assert (row.raw_events_ref, row.normalized_events_ref) == replacement
    async with sessions() as session:
        assert (
            len(
                await service(session)._repository.list_pending_deletion_intents(
                    limit=10
                )
            )
            == 2
        )
    monkeypatch.setattr(blobs, "delete", delete)
    async with sessions() as session:
        assert (
            await service(session).reconcile_deletion_intents(
                principal="service:storage-maintenance"
            )
            == 2
        )


@pytest.mark.asyncio
async def test_event_journals_use_seven_day_troubleshooting_retention(journals):
    _store, _session_id, sessions, service, _blobs, publish = journals
    refs = await publish(1)
    async with sessions() as session:
        for ref in refs:
            artifact = await service(session)._repository.get_artifact(
                ref.removeprefix("artifact:")
            )
            assert artifact.retention_class is TemporalArtifactRetentionClass.EPHEMERAL
            expiry = artifact.expires_at.replace(tzinfo=UTC)
            created = artifact.created_at.replace(tzinfo=UTC)
            assert timedelta(days=6) < expiry - created < timedelta(days=8)


@pytest.mark.asyncio
async def test_active_recovery_journals_survive_troubleshooting_expiry(journals):
    store, session_id, sessions, service, blobs, publish = journals
    refs = await publish(1)
    await store.attach_active_journal_refs(
        session_id, raw_ref=refs[0], normalized_ref=refs[1]
    )
    async with sessions() as session:
        artifacts = service(session)
        for ref in refs:
            artifact = await artifacts._repository.get_artifact(
                ref.removeprefix("artifact:")
            )
            artifact.expires_at = datetime.now(UTC) - timedelta(days=1)
        await artifacts._repository.commit()
        result = await artifacts.sweep_lifecycle(
            principal="service:storage-maintenance"
        )
        assert result.soft_deleted_count == 0
        for ref in refs:
            artifact = await artifacts._repository.get_artifact(
                ref.removeprefix("artifact:")
            )
            assert artifact.status is TemporalArtifactStatus.COMPLETE
            assert blobs.resolve_storage_key(artifact.storage_key).exists()

        row = await session.get(OmnigentBridgeSession, session_id)
        row.status = "completed"
        await session.commit()
        result = await artifacts.sweep_lifecycle(
            principal="service:storage-maintenance"
        )
        assert result.soft_deleted_count == 2


@pytest.mark.asyncio
async def test_ordinary_deletion_cannot_remove_current_recovery_journal(journals):
    store, session_id, sessions, service, blobs, publish = journals
    refs = await publish(1)
    await store.attach_active_journal_refs(
        session_id, raw_ref=refs[0], normalized_ref=refs[1]
    )
    async with sessions() as session:
        artifacts = service(session)
        with pytest.raises(TemporalArtifactStateError, match="active recovery journal"):
            await artifacts.soft_delete(
                artifact_id=refs[0].removeprefix("artifact:"),
                principal="service:storage-maintenance",
            )
        artifact = await artifacts._repository.get_artifact(
            refs[0].removeprefix("artifact:")
        )
        assert artifact.status is TemporalArtifactStatus.COMPLETE
        assert blobs.resolve_storage_key(artifact.storage_key).exists()


async def _artifact(sessions, service, ref):
    async with sessions() as session:
        return await service(session)._repository.get_artifact(
            ref.removeprefix("artifact:")
        )


@pytest.mark.asyncio
async def test_next_chunk_retains_completed_chunk_in_journal_history(journals):
    store, session_id, sessions, service, blobs, publish = journals
    first = await publish(1, chunk=0)
    completed = await publish(2, chunk=0)
    following = await publish(1, chunk=2)
    await store.attach_active_journal_refs(
        session_id, raw_ref=first[0], normalized_ref=first[1], new_chunk=True
    )
    await store.append_events(
        session_id,
        [
            {
                "eventType": "response.delta",
                "artifactRef": first[1],
                "deduplicationKey": "chunk-zero-event",
            }
        ],
    )
    await store.attach_active_journal_refs(
        session_id, raw_ref=completed[0], normalized_ref=completed[1]
    )
    await store.attach_active_journal_refs(
        session_id,
        raw_ref=following[0],
        normalized_ref=following[1],
        new_chunk=True,
    )

    row = await store.get_bridge_session(session_id)
    assert (row.raw_events_ref, row.normalized_events_ref) == following
    assert row.metadata_[bridge_store.SEALED_JOURNAL_CHUNKS_KEY] == [
        {"raw": completed[0], "normalized": completed[1]}
    ]
    # Within a chunk the longer version supersedes the shorter one; starting
    # the next chunk neither re-points nor reclaims the completed chunk.
    assert (await store.list_events(session_id))[0].artifact_ref == completed[1]
    for ref in first:
        assert (await _artifact(sessions, service, ref)).hard_deleted_at is not None
    for ref in completed:
        artifact = await _artifact(sessions, service, ref)
        assert artifact.status is TemporalArtifactStatus.COMPLETE
        assert blobs.read_bytes(artifact.storage_key) == b"event\nevent\n"


@pytest.mark.asyncio
async def test_retrying_committed_chunk_range_does_not_seal_duplicate(journals):
    store, session_id, _sessions, _service, _blobs, publish = journals
    committed = await publish(2, chunk=4)
    retried = await publish(2, chunk=4)
    await store.attach_active_journal_refs(
        session_id,
        raw_ref=committed[0],
        normalized_ref=committed[1],
        new_chunk=True,
    )

    await store.attach_active_journal_refs(
        session_id,
        raw_ref=retried[0],
        normalized_ref=retried[1],
        new_chunk=True,
    )

    row = await store.get_bridge_session(session_id)
    assert (row.raw_events_ref, row.normalized_events_ref) == retried
    assert bridge_store.SEALED_JOURNAL_CHUNKS_KEY not in (row.metadata_ or {})


@pytest.mark.asyncio
async def test_replacing_a_different_chunk_requires_retaining_it(journals):
    store, session_id, _sessions, _service, _blobs, publish = journals
    current = await publish(4, chunk=0)
    unrelated = await publish(5, chunk=4)
    await store.attach_active_journal_refs(
        session_id, raw_ref=current[0], normalized_ref=current[1], new_chunk=True
    )
    with pytest.raises(RuntimeError, match="progress"):
        await store.attach_active_journal_refs(
            session_id, raw_ref=unrelated[0], normalized_ref=unrelated[1]
        )
    row = await store.get_bridge_session(session_id)
    assert (row.raw_events_ref, row.normalized_events_ref) == current
    assert bridge_store.SEALED_JOURNAL_CHUNKS_KEY not in (row.metadata_ or {})


@pytest.mark.asyncio
async def test_completed_chunks_of_live_journal_survive_troubleshooting_expiry(
    journals,
):
    store, session_id, sessions, service, _blobs, publish = journals
    completed = await publish(2, chunk=0)
    current = await publish(1, chunk=2)
    for refs in (completed, current):
        await store.attach_active_journal_refs(
            session_id, raw_ref=refs[0], normalized_ref=refs[1], new_chunk=True
        )
    async with sessions() as session:
        artifacts = service(session)
        for ref in (*completed, *current):
            artifact = await artifacts._repository.get_artifact(
                ref.removeprefix("artifact:")
            )
            artifact.expires_at = datetime.now(UTC) - timedelta(days=1)
        await artifacts._repository.commit()
        result = await artifacts.sweep_lifecycle(
            principal="service:storage-maintenance"
        )
        assert result.soft_deleted_count == 0
        with pytest.raises(TemporalArtifactStateError, match="active recovery journal"):
            await artifacts.soft_delete(
                artifact_id=completed[0].removeprefix("artifact:"),
                principal="service:storage-maintenance",
            )

        row = await session.get(OmnigentBridgeSession, session_id)
        row.status = "completed"
        await session.commit()
        result = await artifacts.sweep_lifecycle(
            principal="service:storage-maintenance"
        )
        # A status alone is not a durable replacement for the only history.
        assert result.soft_deleted_count == 0

    final = await publish(3)
    await store.mark_terminal(
        "journal-test",
        status="completed",
        terminal_refs={
            "metadataRefs": {
                "rawSseStreamRef": final[0],
                "normalizedEventStreamRef": final[1],
            }
        },
    )
    async with sessions() as session:
        result = await service(session).sweep_lifecycle(
            principal="service:storage-maintenance"
        )
        assert result.soft_deleted_count == 4


@pytest.mark.asyncio
async def test_complete_terminal_journals_replace_chunk_history(journals):
    store, session_id, _sessions, _service, _blobs, publish = journals
    completed = await publish(2, chunk=0)
    current = await publish(1, chunk=2)
    for refs in (completed, current):
        await store.attach_active_journal_refs(
            session_id, raw_ref=refs[0], normalized_ref=refs[1], new_chunk=True
        )
    final = await publish(3)
    await store.mark_terminal(
        "journal-test",
        status="completed",
        terminal_refs={
            "metadataRefs": {
                "rawSseStreamRef": final[0],
                "normalizedEventStreamRef": final[1],
            }
        },
    )
    row = await store.get_bridge_session(session_id)
    assert (row.raw_events_ref, row.normalized_events_ref) == final
    assert bridge_store.SEALED_JOURNAL_CHUNKS_KEY not in (row.metadata_ or {})


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt_commit", [False, True])
@pytest.mark.parametrize("rebuild_events", [False, True])
async def test_terminal_event_payloads_survive_expired_chunk_cleanup(
    journals, monkeypatch, interrupt_commit, rebuild_events
):
    store, session_id, sessions, service, blobs, publish = journals
    events = [
        {
            "sequence": index + 1,
            "eventType": "response.delta",
            "textPreview": f"token-{index}",
            "deduplicationKey": f"event-{index}",
        }
        for index in range(3)
    ]
    chunks = []
    for start, chunk_events in ((0, events[:2]), (2, events[2:])):
        refs = await publish(len(chunk_events), chunk=start, events=chunk_events)
        chunks.extend(refs)
        await store.attach_active_journal_refs(
            session_id, raw_ref=refs[0], normalized_ref=refs[1], new_chunk=True
        )
        for event in chunk_events:
            event["artifactRef"] = refs[1]
        await store.append_events(session_id, chunk_events)

    # An old session can outlive the troubleshooting retention of every chunk.
    async with sessions() as session:
        artifacts = service(session)
        for ref in chunks:
            artifact = await artifacts._repository.get_artifact(
                ref.removeprefix("artifact:")
            )
            artifact.expires_at = datetime.now(UTC) - timedelta(days=1)
        await session.commit()

    final = await publish(len(events), events=events)
    terminal_refs = {
        "metadataRefs": {
            "rawSseStreamRef": final[0],
            "normalizedEventStreamRef": final[1],
        }
    }
    if interrupt_commit:

        async def fail_commit(_session):
            raise RuntimeError("worker lost before terminal commit")

        with monkeypatch.context() as patch:
            patch.setattr(AsyncSession, "commit", fail_commit)
            with pytest.raises(RuntimeError, match="before terminal commit"):
                await store.mark_terminal(
                    "journal-test",
                    status="completed",
                    terminal_refs=terminal_refs,
                    events=events if rebuild_events else None,
                )
        # Reattachment sees the previous durable index and protected chunks.
        store = bridge_store.OmnigentBridgeSessionStore(sessions)
        row = await store.get_bridge_session(session_id)
        assert row.first_message_state != bridge_store.FIRST_MESSAGE_TERMINAL
        assert bridge_store.SEALED_JOURNAL_CHUNKS_KEY in row.metadata_
        assert [
            event.artifact_ref for event in await store.list_events(session_id)
        ] == [event["artifactRef"] for event in events]

    async with sessions() as session:
        result = await service(session).sweep_lifecycle(
            principal="service:storage-maintenance"
        )
        assert result.soft_deleted_count == 0

    await store.mark_terminal(
        "journal-test",
        status="completed",
        terminal_refs=terminal_refs,
        events=events if rebuild_events else None,
    )
    async with sessions() as session:
        result = await service(session).sweep_lifecycle(
            principal="service:storage-maintenance"
        )
        assert result.soft_deleted_count == len(chunks)
        for ref in chunks:
            await service(session).hard_delete(
                artifact_id=ref.removeprefix("artifact:"),
                principal="service:storage-maintenance",
            )

    # Reopen the store after cleanup and read each payload via its index locator.
    store = bridge_store.OmnigentBridgeSessionStore(sessions)
    indexed = (await store.list_event_page(session_id)).rows
    assert [event.sequence for event in indexed] == [1, 2, 3]
    assert [event.deduplication_key for event in indexed] == [
        event["deduplicationKey"] for event in events
    ]
    for event in indexed:
        artifact = await _artifact(sessions, service, event.artifact_ref)
        assert artifact.status is TemporalArtifactStatus.COMPLETE
        payload = [
            json.loads(line)
            for line in blobs.read_bytes(artifact.storage_key).splitlines()
        ]
        assert payload[event.sequence - 1]["textPreview"] == event.text_preview
        assert event.artifact_ref == final[1]


@pytest.mark.asyncio
async def test_deferred_terminal_keeps_prior_attempt_payload_locator(journals):
    store, session_id, sessions, service, blobs, publish = journals
    prior_event = {
        "eventType": "session.created",
        "textPreview": "prior attempt before dispatch",
        "deduplicationKey": "prior-attempt",
    }
    prior = await publish(1, events=[prior_event])
    await store.attach_active_journal_refs(
        session_id, raw_ref=prior[0], normalized_ref=prior[1]
    )
    await store.append_events(session_id, [{**prior_event, "artifactRef": prior[1]}])
    await store.mark_terminal("journal-test", status="failed")
    # A failed pre-dispatch attempt reopens the same row while retaining its
    # historical evidence. The new capture contains only the new attempt.
    await store.get_or_create(
        request=AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="journal-test",
            idempotencyKey="journal-test",
        ),
        endpoint_ref="test-endpoint",
        agent_id=None,
        agent_name=None,
        target_metadata={},
    )
    current_event = {
        "eventType": "response.delta",
        "textPreview": "current attempt",
        "deduplicationKey": "current-attempt",
    }
    current = await publish(1, chunk=0, events=[current_event])
    await store.attach_active_journal_refs(
        session_id, raw_ref=current[0], normalized_ref=current[1], new_chunk=True
    )
    await store.append_events(
        session_id, [{**current_event, "artifactRef": current[1]}]
    )
    final = await publish(1, events=[current_event])
    await store.mark_terminal(
        "journal-test",
        status="completed",
        terminal_refs={
            "metadataRefs": {
                "rawSseStreamRef": final[0],
                "normalizedEventStreamRef": final[1],
            }
        },
    )
    indexed = (await store.list_event_page(session_id)).rows
    assert [event.sequence for event in indexed] == [1, 2]
    assert [event.artifact_ref for event in indexed] == [prior[1], final[1]]
    for event in indexed:
        artifact = await _artifact(sessions, service, event.artifact_ref)
        payload = json.loads(blobs.read_bytes(artifact.storage_key))
        assert payload["textPreview"] == event.text_preview


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_failure", [False, True])
async def test_compaction_preserves_live_history_for_legacy_readers_and_sweepers(
    journals, monkeypatch, terminal_failure
):
    store, session_id, sessions, service, blobs, publish = journals
    events = [
        {
            "sequence": i + 1,
            "eventType": "response.delta",
            "textPreview": f"token-{i}",
            "deduplicationKey": f"event-{i}",
            "metadata": {"reconciliation": {"postDispatchRawEventIndex": i}},
        }
        for i in range(3)
    ]
    source_refs = []
    for start, chunk_events in ((0, events[:2]), (2, events[2:])):
        refs = await publish(len(chunk_events), chunk=start, events=chunk_events)
        source_refs.extend(refs)
        await store.attach_active_journal_refs(
            session_id, raw_ref=refs[0], normalized_ref=refs[1], new_chunk=True
        )
        await store.append_events(
            session_id, [{**event, "artifactRef": refs[1]} for event in chunk_events]
        )
    if terminal_failure:
        # Required artifact persistence can fail before a complete terminal
        # capture exists. The retained chunk history is still the only copy.
        await store.mark_terminal("journal-test", status="failed")
    before = await store.get_bridge_session(session_id)
    async with sessions() as session:
        for artifact in await session.scalars(select(TemporalArtifact)):
            if (
                not terminal_failure
                or f"artifact:{artifact.artifact_id}" in source_refs
            ):
                artifact.expires_at = datetime.now(UTC) - timedelta(days=1)
        await session.commit()
    result = await store.compact_active_journals()
    assert result == {"scanned": 1, "compacted": 1, "events": 3}
    row = await store.get_bridge_session(session_id)
    assert row.status == before.status
    assert row.first_message_state == before.first_message_state
    assert row.idempotency_key == before.idempotency_key
    assert bridge_store.SEALED_JOURNAL_CHUNKS_KEY not in row.metadata_

    # The pre-chunk reader reads precisely the two first-class refs, ignoring
    # metadata. Exercise that serialized contract against the real bytes.
    for ref in (row.raw_events_ref, row.normalized_events_ref):
        artifact = await _artifact(sessions, service, ref)
        restored = [
            json.loads(line)
            for line in blobs.read_bytes(artifact.storage_key).splitlines()
        ]
        assert [item["textPreview"] for item in restored] == [
            "token-0",
            "token-1",
            "token-2",
        ]
        assert [item["metadata"] for item in restored] == [
            item["metadata"] for item in events
        ]
    async with sessions() as session:
        artifacts = service(session)
        for ref in source_refs:
            artifact_id = ref.removeprefix("artifact:")
            assert not await artifacts._repository.has_active_journal_reference(
                artifact_id
            )
            with pytest.raises(TemporalArtifactStateError, match="expired"):
                await artifacts.read(
                    artifact_id=artifact_id,
                    access=access_for_test("workflow:workflow-test"),
                )
    indexed = await store.list_events(session_id)
    assert [event.sequence for event in indexed] == [1, 2, 3]
    assert [event.artifact_ref for event in indexed] == [row.normalized_events_ref] * 3

    # This is the pre-chunk protection predicate: the old retention worker
    # knows only raw_events_ref/normalized_events_ref, never chunk metadata.
    def legacy_active_reference(artifact_id):
        bridge = OmnigentBridgeSession
        return exists().where(
            bridge.status.not_in(bridge_store._TERMINAL_STATUSES),
            or_(
                bridge.raw_events_ref == artifact_id,
                bridge.raw_events_ref == "artifact:" + artifact_id,
                bridge.normalized_events_ref == artifact_id,
                bridge.normalized_events_ref == "artifact:" + artifact_id,
            ),
        )

    monkeypatch.setattr(
        TemporalArtifactRepository,
        "_active_journal_reference_exists",
        staticmethod(legacy_active_reference),
    )
    async with sessions() as session:
        for artifact in await session.scalars(select(TemporalArtifact)):
            if (
                not terminal_failure
                or f"artifact:{artifact.artifact_id}" in source_refs
            ):
                artifact.expires_at = datetime.now(UTC) - timedelta(days=1)
        await session.commit()
        swept = await service(session).sweep_lifecycle(
            principal="service:storage-maintenance"
        )
        assert swept.soft_deleted_count == len(source_refs)
    for ref in (row.raw_events_ref, row.normalized_events_ref):
        assert (
            await _artifact(sessions, service, ref)
        ).status is TemporalArtifactStatus.COMPLETE
    # Lost command acknowledgments are a no-op after the durable ref swap.
    assert await store.compact_active_journals() == {
        "scanned": 0 if terminal_failure else 1,
        "compacted": 0,
        "events": 0,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "crash", ["after_uploads", "before_ref_commit", "after_ref_commit"]
)
async def test_compaction_reconciles_interrupted_publication(
    journals, monkeypatch, crash
):
    store, session_id, sessions, service, blobs, publish = journals
    chunks = []
    for start in range(2):
        event = {
            "eventType": "response.delta",
            "textPreview": str(start),
            "deduplicationKey": str(start),
        }
        refs = await publish(1, chunk=start, events=[event])
        chunks.append(refs)
        await store.attach_active_journal_refs(
            session_id, raw_ref=refs[0], normalized_ref=refs[1], new_chunk=True
        )
        await store.append_events(session_id, [{**event, "artifactRef": refs[1]}])
    publish_prefix = store._publish_compacted_journal
    commit = AsyncSession.commit

    async def crash_after_uploads(**kwargs):
        ref = await publish_prefix(**kwargs)
        if kwargs["kind"] == "normalized":
            raise RuntimeError("lost compaction worker")
        return ref

    async def crash_at_ref_commit(session):
        attaching = any(isinstance(row, OmnigentBridgeSession) for row in session.dirty)
        if attaching and crash == "before_ref_commit":
            raise RuntimeError("lost compaction worker")
        await commit(session)
        if attaching:
            raise RuntimeError("lost compaction worker")

    with monkeypatch.context() as patch:
        if crash == "after_uploads":
            patch.setattr(store, "_publish_compacted_journal", crash_after_uploads)
        else:
            patch.setattr(AsyncSession, "commit", crash_at_ref_commit)
        with pytest.raises(RuntimeError, match="lost compaction worker"):
            await store.compact_active_journals()
    row = await store.get_bridge_session(session_id)
    if crash != "after_ref_commit":
        assert (row.raw_events_ref, row.normalized_events_ref) == chunks[-1]
        assert bridge_store.SEALED_JOURNAL_CHUNKS_KEY in row.metadata_
    for ref in (ref for pair in chunks for ref in pair):
        artifact = await _artifact(sessions, service, ref)
        assert artifact.status is TemporalArtifactStatus.COMPLETE
        assert blobs.resolve_storage_key(artifact.storage_key).exists()
    restarted = bridge_store.OmnigentBridgeSessionStore(sessions)
    receipt = await restarted.compact_active_journals()
    assert receipt["compacted"] == (0 if crash == "after_ref_commit" else 1)
    row = await restarted.get_bridge_session(session_id)
    assert row.first_message_state != bridge_store.FIRST_MESSAGE_TERMINAL
    async with sessions() as session:
        # Both published artifacts are reused after uncertain effects; no
        # second complete prefix is created during recovery.
        copies = list(
            await session.scalars(
                select(TemporalArtifact).where(
                    TemporalArtifact.metadata_json["journalCompactionKey"]
                    .as_string()
                    .is_not(None)
                )
            )
        )
        assert len(copies) == 2
    assert [
        event.artifact_ref for event in await restarted.list_events(session_id)
    ] == [row.normalized_events_ref] * 2


@pytest.mark.asyncio
async def test_compaction_rejects_concurrent_writer_progress(journals, monkeypatch):
    store, session_id, _sessions, _service, _blobs, publish = journals
    first = await publish(1, chunk=0, events=[{"eventType": "response.delta"}])
    current = await publish(1, chunk=1, events=[{"eventType": "response.delta"}])
    advanced = await publish(2, chunk=1, events=[{"eventType": "response.delta"}] * 2)
    await store.attach_active_journal_refs(
        session_id, raw_ref=first[0], normalized_ref=first[1], new_chunk=True
    )
    await store.attach_active_journal_refs(
        session_id, raw_ref=current[0], normalized_ref=current[1], new_chunk=True
    )
    publish_prefix = store._publish_compacted_journal

    async def concurrent_writer(**kwargs):
        ref = await publish_prefix(**kwargs)
        if kwargs["kind"] == "normalized":
            await store.attach_active_journal_refs(
                session_id, raw_ref=advanced[0], normalized_ref=advanced[1]
            )
        return ref

    monkeypatch.setattr(store, "_publish_compacted_journal", concurrent_writer)
    with pytest.raises(RuntimeError, match="Journal changed"):
        await store.compact_active_journals()
    row = await store.get_bridge_session(session_id)
    assert (row.raw_events_ref, row.normalized_events_ref) == advanced


@pytest.mark.asyncio
async def test_pre_bridge_database_has_no_journal_transition(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/old.db")
    sessions = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        store = bridge_store.OmnigentBridgeSessionStore(sessions)
        assert await store.compact_active_journals() == {
            "scanned": 0,
            "compacted": 0,
            "events": 0,
        }
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pre_chunk_schema_keeps_legacy_prefixes_without_new_columns(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/legacy.db")
    sessions = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("""
                CREATE TABLE omnigent_bridge_sessions (
                    bridge_session_id TEXT PRIMARY KEY, status TEXT,
                    moonmind_workflow_id TEXT, raw_events_ref TEXT,
                    normalized_events_ref TEXT, metadata JSON
                )
            """))
            await connection.execute(text("""
                INSERT INTO omnigent_bridge_sessions VALUES
                ('legacy-session', 'active', 'legacy-workflow', 'artifact:art_raw',
                 'artifact:art_normalized', '{}')
            """))
            await connection.execute(text("""
                CREATE TABLE temporal_artifacts (artifact_id TEXT PRIMARY KEY, metadata JSON)
            """))
            await connection.execute(text("""
                INSERT INTO temporal_artifacts VALUES ('art_normalized',
                '{"name":"runtime.omnigent.sse.normalized.00000001.jsonl", "correlation_id":"legacy-workflow"}')
            """))
        store = bridge_store.OmnigentBridgeSessionStore(sessions)
        assert await store.compact_active_journals() == {
            "scanned": 1,
            "compacted": 0,
            "events": 0,
        }
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk_size", [1, 2])
async def test_compaction_restores_provider_refs_for_legacy_event_decoder(
    journals, chunk_size
):
    store, session_id, sessions, service, blobs, publish = journals
    events = [
        {
            "eventType": "response.delta",
            "textPreview": "first",
            "artifactRefs": {},
            "artifactRef": "artifact:art_reclaimed_prefix",
        },
        {
            "eventType": "response.delta",
            "textPreview": "second",
            "artifactRefs": {"outputRef": "artifact:art_provider_output"},
            "artifactRef": "artifact:art_reclaimed_other_prefix",
        },
    ]
    for index in range(0, len(events), chunk_size):
        chunk = events[index : index + chunk_size]
        refs = await publish(len(chunk), chunk=index, events=chunk)
        await store.attach_active_journal_refs(
            session_id, raw_ref=refs[0], normalized_ref=refs[1], new_chunk=True
        )
        await store.append_events(
            session_id, [{**event, "artifactRef": refs[1]} for event in chunk]
        )
    await store.compact_active_journals()
    row = await store.get_bridge_session(session_id)
    artifact = await _artifact(sessions, service, row.normalized_events_ref)
    # The old decoder does not overwrite JSONL artifactRef fields. It must
    # receive the original provider refs, never transient chunk locators.
    decoded = [
        json.loads(line) for line in blobs.read_bytes(artifact.storage_key).splitlines()
    ]
    assert "artifactRef" not in decoded[0]
    assert decoded[1]["artifactRef"] == "artifact:art_provider_output"
    assert [event["artifactRefs"] for event in decoded] == [
        event["artifactRefs"] for event in events
    ]
    assert [event.text_preview for event in await store.list_events(session_id)] == [
        "first",
        "second",
    ]
    assert [event.artifact_ref for event in await store.list_events(session_id)] == [
        row.normalized_events_ref
    ] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage", ["gap", "invalid_json", "missing_payload", "different_owner"]
)
async def test_compaction_never_publishes_incomplete_or_cross_owner_history(
    journals, damage
):
    store, session_id, sessions, service, blobs, publish = journals
    first = await publish(1, chunk=0, events=[{"eventType": "response.delta"}])
    current = await publish(
        1, chunk=2 if damage == "gap" else 1, events=[{"eventType": "response.delta"}]
    )
    for refs in (first, current):
        await store.attach_active_journal_refs(
            session_id, raw_ref=refs[0], normalized_ref=refs[1], new_chunk=True
        )
    async with sessions() as session:
        artifact = await service(session)._repository.get_artifact(
            first[1].removeprefix("artifact:")
        )
        if damage == "invalid_json":
            blobs.resolve_storage_key(artifact.storage_key).write_bytes(b"{not-json}\n")
        elif damage == "missing_payload":
            blobs.resolve_storage_key(artifact.storage_key).unlink()
        elif damage == "different_owner":
            artifact.created_by_principal = "service:different-owner"
            await session.commit()
    with pytest.raises((RuntimeError, TemporalArtifactStateError)):
        await store.compact_active_journals()
    row = await store.get_bridge_session(session_id)
    assert (row.raw_events_ref, row.normalized_events_ref) == current
    assert bridge_store.SEALED_JOURNAL_CHUNKS_KEY in row.metadata_
    assert row.first_message_state != bridge_store.FIRST_MESSAGE_TERMINAL


@pytest.mark.asyncio
async def test_terminal_pending_chunks_retain_exact_bytes_without_new_raw_rights(
    journals,
):
    store, session_id, sessions, service, _blobs, publish = journals
    first = await publish(1, chunk=0, events=[{"eventType": "response.delta"}])
    current = await publish(1, chunk=1, events=[{"eventType": "response.delta"}])
    unrelated = await publish(1, chunk=9)
    for refs in (first, current):
        await store.attach_active_journal_refs(
            session_id, raw_ref=refs[0], normalized_ref=refs[1], new_chunk=True
        )
    await store.mark_terminal("journal-test", status="failed")
    owner = access_for_test("service:omnigent-generic-host")
    reader = access_for_test("workflow:workflow-test")
    async with sessions() as session:
        artifacts = service(session)
        for artifact in await session.scalars(select(TemporalArtifact)):
            artifact.expires_at = datetime.now(UTC) - timedelta(days=1)
            artifact.redaction_level = TemporalArtifactRedactionLevel.RESTRICTED
        await session.commit()
        retained_ids = {ref.removeprefix("artifact:") for ref in (*first, *current)}
        for artifact_id in retained_ids:
            assert await artifacts._repository.has_active_journal_reference(artifact_id)
            assert (await artifacts.read(artifact_id=artifact_id, access=owner))[1]
            with pytest.raises(TemporalArtifactAuthorizationError):
                await artifacts.read(artifact_id=artifact_id, access=reader)
            with pytest.raises(TemporalArtifactAuthorizationError):
                await artifacts.read(
                    artifact_id=artifact_id, access=access_for_test("workflow:foreign")
                )
        expired = await artifacts._repository.list_expired_artifacts(
            now=datetime.now(UTC)
        )
        expired_ids = {item.artifact_id for item in expired}
        assert not retained_ids.intersection(expired_ids)
        assert {ref.removeprefix("artifact:") for ref in unrelated} <= expired_ids
        for ref in unrelated:
            assert not await artifacts._repository.has_active_journal_reference(
                ref.removeprefix("artifact:")
            )
            with pytest.raises(TemporalArtifactStateError, match="expired"):
                await artifacts.read(
                    artifact_id=ref.removeprefix("artifact:"), access=owner
                )
        selected = first[0].removeprefix("artifact:")
        await artifacts.delegate_read_access(
            artifact_ids=[selected], workflow_id="workflow-test", access=owner
        )
        assert (await artifacts.read(artifact_id=selected, access=reader))[1]
        await session.execute(
            delete(TemporalArtifactLink).where(
                TemporalArtifactLink.artifact_id == selected,
                TemporalArtifactLink.link_type == "input.artifact.raw",
            )
        )
        await session.commit()
        with pytest.raises(TemporalArtifactAuthorizationError):
            await artifacts.read(artifact_id=selected, access=reader)
        artifact = await artifacts._repository.get_artifact(selected)
        artifact.metadata_json = {**artifact.metadata_json, "quarantine": True}
        await session.commit()
        with pytest.raises(TemporalArtifactStateError, match="QUARANTINED"):
            await artifacts.read(artifact_id=selected, access=owner)
        artifact.metadata_json = {
            key: value
            for key, value in artifact.metadata_json.items()
            if key != "quarantine"
        }
        artifact.deleted_at = datetime.now(UTC)
        await session.commit()
        with pytest.raises(TemporalArtifactStateError, match="not available"):
            await artifacts.read(artifact_id=selected, access=owner)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "shape",
    [
        "absent",
        "empty",
        "object",
        "string",
        "scalar-entry",
        "wrong-key",
        "incomplete-pair",
        "suffix",
    ],
)
async def test_terminal_journal_metadata_cannot_keep_expired_unrelated_bytes(
    journals, shape
):
    store, session_id, sessions, service, _blobs, publish = journals
    refs = await publish(1, chunk=0)
    await store.attach_active_journal_refs(
        session_id, raw_ref=refs[0], normalized_ref=refs[1]
    )
    await store.mark_terminal("journal-test", status="completed")
    raw, normalized = refs
    malformed = {
        "absent": None,
        "empty": [],
        "object": {"raw": raw, "normalized": normalized},
        "string": raw,
        "scalar-entry": [raw, normalized],
        "wrong-key": [{"raw": normalized, "normalized": normalized, "note": raw}],
        "incomplete-pair": [{"raw": raw}],
        "suffix": [{"raw": "unrelated:" + raw, "normalized": normalized}],
    }[shape]
    async with sessions() as session:
        bridge = await session.get(OmnigentBridgeSession, session_id)
        # Empty/malformed history cannot retain even a terminal current ref;
        # valid pairs also cannot retain unrelated refs in other fields.
        if shape in {"wrong-key", "suffix"}:
            bridge.raw_events_ref = None
            bridge.normalized_events_ref = None
        bridge.metadata_ = (
            {}
            if malformed is None
            else {bridge_store.SEALED_JOURNAL_CHUNKS_KEY: malformed}
        )
        artifacts = service(session)
        artifact_id = raw.removeprefix("artifact:")
        artifact = await artifacts._repository.get_artifact(artifact_id)
        artifact.expires_at = datetime.now(UTC) - timedelta(days=1)
        await session.commit()
        assert not await artifacts._repository.has_active_journal_reference(artifact_id)
        with pytest.raises(TemporalArtifactStateError, match="expired"):
            await artifacts.read(
                artifact_id=artifact_id,
                access=access_for_test("workflow:workflow-test"),
            )
        expired = await artifacts._repository.list_expired_artifacts(
            now=datetime.now(UTC)
        )
        assert artifact_id in {item.artifact_id for item in expired}
@pytest.mark.asyncio
@pytest.mark.parametrize("first_chunk", [False, True])
async def test_compaction_includes_unsealed_batches_and_reclaims_them(
    journals, first_chunk
):
    store, session_id, sessions, service, blobs, publish = journals
    events = [
        {
            "sequence": i + 1,
            "eventType": "response.delta",
            "deduplicationKey": f"event-{i}",
            "textPreview": f"token-{i}",
        }
        for i in range(3)
    ]
    previous = None
    if first_chunk:
        first = await publish(1, chunk=0, events=events[:1])
        await store.attach_active_journal_refs(
            session_id, raw_ref=first[0], normalized_ref=first[1], new_chunk=True
        )
        previous = first[1]
        await store.append_events(session_id, [dict(events[0], artifactRef=previous)])

    for i in range(int(first_chunk), len(events)):
        line = json.dumps(events[i]) + "\n"
        await store.stage_journal_batch(
            session_id, bridge_store.JournalBatch(i, line, line), previous_ref=previous
        )
        await store.append_events(session_id, [events[i]])
    before = await store.list_events(session_id)
    assert before[-1].artifact_ref is None
    await store.mark_terminal("journal-test", status="failed")
    if first_chunk:
        async with sessions() as session:
            artifacts = service(session)
            for ref in first:
                artifact = await artifacts._repository.get_artifact(
                    ref.removeprefix("artifact:")
                )
                artifact.expires_at = datetime.now(UTC) - timedelta(days=1)
            await session.commit()
            sweep = await artifacts.sweep_lifecycle(
                principal="service:storage-maintenance"
            )
            assert sweep.soft_deleted_count == 0

    receipt = await store.compact_active_journals()
    assert receipt == {"scanned": 1, "compacted": 1, "events": len(events)}
    assert await store.read_journal_batches(session_id) == []
    row = await store.get_bridge_session(session_id)
    assert bridge_store.JOURNAL_TAIL_KEY not in row.metadata_
    after = await store.list_events(session_id)
    assert [e.event_id for e in after] == [e.event_id for e in before]
    assert {e.artifact_ref for e in after} == {row.normalized_events_ref}
    for ref in (row.raw_events_ref, row.normalized_events_ref):
        artifact = await _artifact(sessions, service, ref)
        assert [
            json.loads(line)
            for line in blobs.read_bytes(artifact.storage_key).splitlines()
        ] == events


@pytest.mark.asyncio
async def test_batch_retired_only_by_its_complete_immutable_pair(journals):
    store, session_id, sessions, service, blobs, publish = journals
    event = {
        "deduplicationKey": "only",
        "eventType": "response.delta",
        "textPreview": "body",
    }
    line = json.dumps(event) + "\n"
    batch = bridge_store.JournalBatch(0, line, line)
    await store.stage_journal_batch(session_id, batch, previous_ref=None)
    await store.append_events(session_id, [event])
    before = (await store.list_events(session_id))[0]
    unrelated = await publish(1, chunk=0, events=[{"textPreview": "different"}])
    with pytest.raises(bridge_store.OmnigentIdempotencyError):
        await store.attach_active_journal_refs(
            session_id,
            raw_ref=unrelated[0],
            normalized_ref=unrelated[1],
            new_chunk=True,
            batches=[batch],
        )
    assert await store.read_journal_batches(session_id) == [batch]
    pair = await publish(1, chunk=0, events=[event])
    await store.attach_active_journal_refs(
        session_id,
        raw_ref=pair[0],
        normalized_ref=pair[1],
        new_chunk=True,
        batches=[batch],
    )
    assert await store.read_journal_batches(session_id) == []
    after = (await store.list_events(session_id))[0]
    assert (after.event_id, after.artifact_ref) == (before.event_id, pair[1])
    artifact = await _artifact(sessions, service, after.artifact_ref)
    assert json.loads(blobs.read_bytes(artifact.storage_key)) == event


async def _stale_generic_session(sessions, session_id, *, run_id="run-test"):
    async with sessions() as session:
        row = await session.get(OmnigentBridgeSession, session_id)
        row.status = "active"
        row.moonmind_workflow_id = "workflow-test"
        row.moonmind_run_id = run_id
        row.host_lease_ref = "omnigent-host-lease:sha256:" + "a" * 64
        row.updated_at = datetime.now(UTC) - timedelta(hours=1)
        await session.commit()


@pytest.mark.asyncio
async def test_owner_closure_reconciles_stale_status_but_keeps_uncommitted_chunks(
    journals,
):
    """MoonLadderStudios/MoonMind#5663: closed owners' rows stop pinning journals.

    Reconciliation only ends the stale status. Uncommitted chunk pairs stay
    protected, and expiry of the rest is left to the ordinary lifecycle.
    """

    store, session_id, sessions, service, blobs, publish = journals
    committed = await publish(1)
    await store.attach_active_journal_refs(
        session_id, raw_ref=committed[0], normalized_ref=committed[1]
    )
    pending = await publish(2, chunk=1)
    async with sessions() as session:
        row = await session.get(OmnigentBridgeSession, session_id)
        row.metadata_ = {
            **(row.metadata_ or {}),
            bridge_store.SEALED_JOURNAL_CHUNKS_KEY: [
                {"raw": pending[0], "normalized": pending[1]}
            ],
        }
        await session.commit()
    await _stale_generic_session(sessions, session_id)

    stale = await store.list_stale_open_generic_sessions(
        updated_before=datetime.now(UTC) - timedelta(minutes=5)
    )
    assert [row.bridge_session_id for row in stale] == [session_id]
    closure = {"workflowId": "workflow-test", "runId": "run-test", "status": "canceled"}
    assert await store.reconcile_closed_owner(
        session_id, status="canceled", owner_closure=closure
    )
    # A second reconciliation of a terminal row writes nothing.
    assert not await store.reconcile_closed_owner(
        session_id, status="failed", owner_closure=closure
    )
    assert await store.list_stale_open_generic_sessions(
        updated_before=datetime.now(UTC)
    ) == []

    async with sessions() as session:
        row = await session.get(OmnigentBridgeSession, session_id)
        assert row.status == "canceled"
        assert row.terminal_refs["ownerClosure"] == closure
        assert row.metadata_[bridge_store.SEALED_JOURNAL_CHUNKS_KEY]
        artifacts = service(session)
        for ref in committed + pending:
            artifact = await artifacts._repository.get_artifact(
                ref.removeprefix("artifact:")
            )
            artifact.expires_at = datetime.now(UTC) - timedelta(days=1)
        await artifacts._repository.commit()
        result = await artifacts.sweep_lifecycle(
            principal="service:storage-maintenance"
        )
        # Uncommitted chunk pairs keep the whole history for their compactor.
        assert result.soft_deleted_count == 0
        for ref in committed + pending:
            artifact = await artifacts._repository.get_artifact(
                ref.removeprefix("artifact:")
            )
            assert artifact.status is TemporalArtifactStatus.COMPLETE

        # Once the compactor's ref swap retires the pairs, expiry is ordinary.
        row.metadata_ = {
            key: value
            for key, value in row.metadata_.items()
            if key != bridge_store.SEALED_JOURNAL_CHUNKS_KEY
        }
        await session.commit()
        result = await artifacts.sweep_lifecycle(
            principal="service:storage-maintenance"
        )
        assert result.soft_deleted_count == 4


@pytest.mark.asyncio
async def test_rows_without_exact_owner_run_are_never_listed_for_closure(journals):
    store, session_id, sessions, _service, _blobs, _publish = journals
    await _stale_generic_session(sessions, session_id, run_id=None)

    assert await store.list_stale_open_generic_sessions(
        updated_before=datetime.now(UTC)
    ) == []
