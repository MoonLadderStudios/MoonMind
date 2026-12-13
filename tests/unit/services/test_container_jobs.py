import asyncio
import json
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api_service.db.models import Base
from api_service.services.container_jobs import (
    ContainerJobAuthorizationError,
    ContainerJobEvidenceUnavailableError,
    ContainerJobIdempotencyConflictError,
    ContainerJobNotFoundError,
    ContainerJobService,
    owner_artifact_principal,
)
from api_service.services.registry_authorization import (
    PrivateImageAuthorizationPolicy,
    PrivateImageAuthorizationService,
)
from moonmind.schemas.container_job_models import (
    AuxiliaryOutcome,
    ContainerJobCancelRequest,
    ContainerJobFailureClass,
    ContainerJobLogQuery,
    ContainerJobState,
    ContainerJobSubmitRequest,
    ImageObservation,
    OwnerIdentity,
    TerminalOutcome,
)
from moonmind.workflows.temporal.artifacts import ArtifactAccessContext


class _FakeArtifact:
    def __init__(self, *, sha256=None, size_bytes=None, metadata_json=None):
        self.sha256 = sha256
        self.size_bytes = size_bytes
        self.metadata_json = metadata_json or {}


class _FakeArtifactReader:
    """Minimal stand-in for TemporalArtifactService reads."""

    def __init__(self, *, blobs=None, artifacts=None):
        self._blobs = blobs or {}
        self._artifacts = artifacts or {}
        self.read_principals: list[str] = []

    async def read(self, *, artifact_id, access):
        (principal,) = access.candidates
        self.read_principals.append(principal)
        if artifact_id not in self._blobs:
            raise KeyError(artifact_id)
        return self._artifacts.get(artifact_id, _FakeArtifact()), self._blobs[artifact_id]

    async def get_metadata(self, *, artifact_id, access):
        (principal,) = access.candidates
        self.read_principals.append(principal)
        if artifact_id not in self._artifacts:
            raise KeyError(artifact_id)
        return self._artifacts[artifact_id], [], False, None


@pytest_asyncio.fixture
async def session_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/jobs.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def temporal():
    adapter = AsyncMock()
    adapter.start_container_job.return_value = None
    adapter.signal_container_job_cancel.return_value = None
    return adapter


def submission(
    *, key: str = "key", image: str = "alpine", credential_ref: str | None = None
) -> ContainerJobSubmitRequest:
    return ContainerJobSubmitRequest(
        idempotencyKey=key,
        source={"source": "mcp", "callerRequestId": "r"},
        spec={
            "image": image,
            "workspaceRef": {"kind": "sandbox", "workspaceId": "run"},
            "registryCredentialRef": credential_ref,
            "resources": {"cpuMillis": 100, "memoryMiB": 64},
        },
    )


def source_submission(
    *, source_ref: str = "moonmind-python-tests"
) -> ContainerJobSubmitRequest:
    return ContainerJobSubmitRequest(
        idempotencyKey="source-key",
        source={"source": "mcp", "callerRequestId": "source-request"},
        spec={
            "imageSourceRef": source_ref,
            "workspaceRef": {"kind": "sandbox", "workspaceId": "run"},
            "resources": {"cpuMillis": 100, "memoryMiB": 64},
        },
    )


def private_authorizer() -> PrivateImageAuthorizationService:
    policy = PrivateImageAuthorizationPolicy.model_validate(
        {
            "grants": [
                {
                    "credentialRef": "db://ghcr",
                    "registry": "ghcr.io",
                    "repositories": ["org/*"],
                    "principals": ["user:user-a"],
                }
            ]
        }
    )
    return PrivateImageAuthorizationService(policy)


@pytest.mark.asyncio
async def test_create_or_replay_conflict_and_owner_scoped_reads(session_factory, temporal) -> None:
    async with session_factory() as session:
        service = ContainerJobService(session, temporal=temporal)
        owner = OwnerIdentity(principalId="user-1", principalType="user")
        first = await service.submit(owner=owner, request=submission())
        second = await service.submit(owner=owner, request=submission())
        assert first.job_id == second.job_id and second.replayed
        assert temporal.start_container_job.await_count == 2
        started = temporal.start_container_job.await_args_list[0].args[0]
        assert started.job_id == first.job_id
        assert started.owner == owner
        with pytest.raises(ContainerJobIdempotencyConflictError):
            await service.submit(owner=owner, request=submission(image="busybox"))
        assert (await service.status(owner=owner, job_id=first.job_id)).state == "queued"
        with pytest.raises(ContainerJobNotFoundError):
            await service.status(owner=OwnerIdentity(principalId="user-2", principalType="user"), job_id=first.job_id)


@pytest.mark.asyncio
async def test_submit_commits_identity_before_temporal_handoff(
    session_factory,
) -> None:
    owner = OwnerIdentity(principalId="durable-owner", principalType="user")
    observed_job_ids: list[str] = []
    temporal = AsyncMock()

    async def start_after_observing_committed_identity(workflow_input):
        async with session_factory() as observer_session:
            status = await ContainerJobService(
                observer_session,
                temporal=AsyncMock(),
            ).status(owner=owner, job_id=workflow_input.job_id)
        observed_job_ids.append(status.job_id)

    temporal.start_container_job.side_effect = (
        start_after_observing_committed_identity
    )

    async with session_factory() as session:
        accepted = await ContainerJobService(
            session,
            temporal=temporal,
        ).submit(owner=owner, request=submission())

    assert observed_job_ids == [accepted.job_id]

    async with session_factory() as status_session:
        persisted = await ContainerJobService(
            status_session,
            temporal=AsyncMock(),
        ).status(owner=owner, job_id=accepted.job_id)
    assert persisted.state == "queued"


@pytest.mark.asyncio
async def test_exact_replay_recovers_temporal_start_failure(
    session_factory,
) -> None:
    owner = OwnerIdentity(principalId="retry-owner", principalType="user")
    temporal = AsyncMock()
    temporal.start_container_job.side_effect = [
        RuntimeError("temporal unavailable"),
        None,
    ]

    with pytest.raises(RuntimeError, match="temporal unavailable"):
        async with session_factory() as first_session:
            await ContainerJobService(
                first_session,
                temporal=temporal,
            ).submit(owner=owner, request=submission())

    async with session_factory() as failed_session:
        failed_service = ContainerJobService(
            failed_session,
            temporal=AsyncMock(),
        )
        failed_record = await failed_service.repository.find_exact_replay(
            owner=owner,
            request=submission(),
        )
        assert failed_record is not None
        failed = await failed_service.status(owner=owner, job_id=failed_record.job_id)
    assert failed.state == "failed"
    assert failed.terminal is not None
    assert failed.terminal.failure_class == ContainerJobFailureClass.TEMPORAL_START

    async with session_factory() as retry_session:
        accepted = await ContainerJobService(
            retry_session,
            temporal=temporal,
        ).submit(owner=owner, request=submission())

    assert accepted.replayed is True
    assert temporal.start_container_job.await_count == 2

    async with session_factory() as status_session:
        persisted = await ContainerJobService(
            status_session,
            temporal=AsyncMock(),
        ).status(owner=owner, job_id=accepted.job_id)
    assert persisted.state == "queued"
    assert persisted.terminal is None


@pytest.mark.asyncio
async def test_terminal_replay_preserves_result_without_repeating_start(
    session_factory,
    temporal,
) -> None:
    owner = OwnerIdentity(principalId="terminal-owner", principalType="user")
    async with session_factory() as session:
        service = ContainerJobService(session, temporal=temporal)
        accepted = await service.submit(owner=owner, request=submission())
        await service.repository.record_observation(
            owner=owner,
            job_id=accepted.job_id,
            state=ContainerJobState.SUCCEEDED,
            terminal=TerminalOutcome(exitCode=0),
        )
        await session.commit()
        temporal.start_container_job.side_effect = RuntimeError("temporal unavailable")
        temporal.start_container_job.reset_mock()

        replay = await service.submit(owner=owner, request=submission())
        assert replay.job_id == accepted.job_id
        assert replay.replayed is True
        temporal.start_container_job.assert_not_awaited()

        preserved = await service.status(owner=owner, job_id=accepted.job_id)

    assert preserved.state == "succeeded"
    assert preserved.terminal is not None
    assert preserved.terminal.exit_code == 0


@pytest.mark.asyncio
async def test_owner_type_is_part_of_identity_and_idempotency_scope(session_factory, temporal) -> None:
    async with session_factory() as session:
        service = ContainerJobService(session, temporal=temporal)
        user = OwnerIdentity(principalId="shared", principalType="user")
        system = OwnerIdentity(principalId="shared", principalType="system")
        user_job = await service.submit(owner=user, request=submission())
        system_job = await service.submit(owner=system, request=submission())
        assert user_job.job_id != system_job.job_id
        with pytest.raises(ContainerJobNotFoundError):
            await service.status(owner=system, job_id=user_job.job_id)


@pytest.mark.asyncio
async def test_deployment_image_source_bypasses_caller_registry_authorization(
    session_factory, temporal
) -> None:
    async with session_factory() as session:
        service = ContainerJobService(session, temporal=temporal)
        owner = OwnerIdentity(principalId="user-1", principalType="user")

        accepted = await service.submit(owner=owner, request=source_submission())

        started = temporal.start_container_job.await_args.args[0]
        assert started.job_id == accepted.job_id
        assert started.request.spec.image_source_ref == "moonmind-python-tests"
        assert started.registry_authorization is None


@pytest.mark.asyncio
async def test_unknown_deployment_image_source_fails_before_durable_submission(
    session_factory, temporal
) -> None:
    async with session_factory() as session:
        service = ContainerJobService(session, temporal=temporal)

        with pytest.raises(ValueError, match="not configured"):
            await service.submit(
                owner=OwnerIdentity(principalId="user-1", principalType="user"),
                request=source_submission(source_ref="unknown-source"),
            )

        temporal.start_container_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_duplicate_submission_has_one_durable_identity(session_factory, temporal) -> None:
    owner = OwnerIdentity(principalId="concurrent-owner", principalType="service")

    async def submit_once():
        async with session_factory() as session:
            result = await ContainerJobService(session, temporal=temporal).submit(owner=owner, request=submission())
            await session.commit()
            return result

    first, second = await asyncio.gather(submit_once(), submit_once())
    assert first.job_id == second.job_id
    assert sorted([first.replayed, second.replayed]) == [False, True]


@pytest.mark.asyncio
async def test_terminal_observations_and_auxiliary_failures_project_independently(session_factory, temporal) -> None:
    async with session_factory() as session:
        service = ContainerJobService(session, temporal=temporal)
        accepted = await service.submit(
            owner=OwnerIdentity(principalId="u", principalType="user"), request=submission()
        )
        await service.repository.record_observation(
            owner=OwnerIdentity(principalId="u", principalType="user"), job_id=accepted.job_id, state=ContainerJobState.FAILED,
            backend_kind="docker", backend_ref="configured-backend",
            image=ImageObservation(requestedReference="alpine", cachePresent=True),
            terminal=TerminalOutcome(exitCode=2, failureClass="execution", message="failed"),
            publication=AuxiliaryOutcome(state="failed", diagnosticsRef="artifact://publication"),
            cleanup=AuxiliaryOutcome(state="succeeded"),
            logs_ref="artifact://logs", artifacts_ref="artifact://outputs",
        )
        status = await service.status(owner=OwnerIdentity(principalId="u", principalType="user"), job_id=accepted.job_id)
        assert status.terminal.exit_code == 2
        assert status.publication.state == "failed"
        assert status.cleanup.state == "succeeded"
        assert status.logs_ref == "artifact://logs"
        await service.repository.record_observation(
            owner=OwnerIdentity(principalId="u", principalType="user"),
            job_id=accepted.job_id,
            state=ContainerJobState.FAILED,
        )
        preserved = await service.status(owner=OwnerIdentity(principalId="u", principalType="user"), job_id=accepted.job_id)
        assert preserved.backend_kind == "docker"
        assert preserved.backend_ref == "configured-backend"


@pytest.mark.asyncio
async def test_authorized_private_image_flows_authorization_into_workflow(
    session_factory, temporal
) -> None:
    async with session_factory() as session:
        service = ContainerJobService(
            session, temporal=temporal, authorizer=private_authorizer()
        )
        owner = OwnerIdentity(principalId="user-a", principalType="user")
        accepted = await service.submit(
            owner=owner,
            request=submission(image="ghcr.io/org/app:1", credential_ref="db://ghcr"),
        )
        started = temporal.start_container_job.await_args_list[-1].args[0]
        assert started.registry_authorization is not None
        assert started.registry_authorization.authorized
        assert started.registry_authorization.scope == "org/*"
        status = await service.status(owner=owner, job_id=accepted.job_id)
        assert status.authorization is not None
        assert status.authorization.credential_ref == "db://ghcr"
        # The durable authorization observation carries no credential material.
        record = await service.repository.get_for_owner(
            owner=owner, job_id=accepted.job_id
        )
        assert "password" not in str(record.authorization_observation_json)
        assert "token" not in str(record.authorization_observation_json)


@pytest.mark.asyncio
async def test_denied_private_image_fails_closed_without_workflow_or_record(
    session_factory, temporal
) -> None:
    async with session_factory() as session:
        service = ContainerJobService(
            session, temporal=temporal, authorizer=private_authorizer()
        )
        # User B is not granted the credential -> denied at submission.
        with pytest.raises(ContainerJobAuthorizationError) as excinfo:
            await service.submit(
                owner=OwnerIdentity(principalId="user-b", principalType="user"),
                request=submission(
                    image="ghcr.io/org/app:1", credential_ref="db://ghcr"
                ),
            )
        assert (
            excinfo.value.authorization.failure_class
            == ContainerJobFailureClass.IMAGE_USE_DENIED
        )
        # Fail-closed: no workflow started and no durable queued record.
        temporal.start_container_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_cached_image_still_authorized_per_principal(
    session_factory, temporal
) -> None:
    # Cache presence must not become authorization: even after user A's job for a
    # private image is accepted, user B's independent request for the same image
    # is denied because authorization runs per submission, not per cached layer.
    async with session_factory() as session:
        service = ContainerJobService(
            session, temporal=temporal, authorizer=private_authorizer()
        )
        await service.submit(
            owner=OwnerIdentity(principalId="user-a", principalType="user"),
            request=submission(
                image="ghcr.io/org/app:1", credential_ref="db://ghcr", key="a"
            ),
        )
        with pytest.raises(ContainerJobAuthorizationError):
            await service.submit(
                owner=OwnerIdentity(principalId="user-b", principalType="user"),
                request=submission(
                    image="ghcr.io/org/app:1", credential_ref="db://ghcr", key="b"
                ),
            )


@pytest.mark.asyncio
async def test_owner_scoped_idempotent_and_terminal_cancel(session_factory, temporal) -> None:
    async with session_factory() as session:
        service = ContainerJobService(session, temporal=temporal)
        accepted = await service.submit(
            owner=OwnerIdentity(principalId="u", principalType="user"), request=submission()
        )
        request = ContainerJobCancelRequest(idempotencyKey="cancel-1")
        owner = OwnerIdentity(principalId="u", principalType="user")
        first = await service.cancel(owner=owner, job_id=accepted.job_id, request=request)
        second = await service.cancel(owner=owner, job_id=accepted.job_id, request=request)
        assert first.accepted and second.replayed and second.state == "canceling"
        # Redelivery is safe and required after a prior uncertain signal.
        assert temporal.signal_container_job_cancel.await_count == 2
        temporal.signal_container_job_cancel.assert_awaited_with(accepted.job_id)
        await service.repository.record_observation(
            owner=owner, job_id=accepted.job_id, state=ContainerJobState.SUCCEEDED
        )
        terminal = await service.cancel(
            owner=owner, job_id=accepted.job_id,
            request=ContainerJobCancelRequest(idempotencyKey="cancel-2"),
        )
        assert not terminal.accepted and terminal.state == "succeeded"
        with pytest.raises(ContainerJobNotFoundError):
            await service.cancel(owner=OwnerIdentity(principalId="other", principalType="user"), job_id=accepted.job_id, request=request)


def _host_job(key: str, *, lease: str, source: str = "omnigent") -> ContainerJobSubmitRequest:
    correlation = {
        "source": source,
        "workflowId": "workflow-1",
        "agentRunId": "step-1",
    }
    if source == "omnigent":
        correlation["omnigentConversationId"] = lease
    elif source == "managed_session":
        correlation["managedSessionId"] = lease
    return ContainerJobSubmitRequest(
        idempotencyKey=key,
        source=correlation,
        spec={
            "imageSourceRef": "moonmind-python-tests",
            "workspaceRef": {"kind": "sandbox", "workspaceId": "run"},
            "resources": {"cpuMillis": 2000, "memoryMiB": 2048, "pids": 512},
        },
    )


@pytest.mark.asyncio
async def test_host_cleanup_stops_only_unfinished_jobs_from_that_host(
    session_factory, temporal
) -> None:
    owner = OwnerIdentity(principalId="step-1", principalType="service")
    async with session_factory() as session:
        service = ContainerJobService(session, temporal=temporal)
        jobs = {}
        for key, lease, source in (
            ("queued", "lease-1", "omnigent"),
            ("running", "lease-1", "omnigent"),
            ("finished", "lease-1", "omnigent"),
            ("stopping", "lease-1", "omnigent"),
            ("next-attempt", "lease-2", "omnigent"),
            ("other-runtime", "lease-1", "managed_session"),
        ):
            record, _ = await service.repository.create_or_replay(
                owner=owner, request=_host_job(key, lease=lease, source=source)
            )
            jobs[key] = record.job_id
        await service.repository.record_observation(
            owner=owner, job_id=jobs["running"], state=ContainerJobState.RUNNING
        )
        await service.repository.record_observation(
            owner=owner, job_id=jobs["finished"], state=ContainerJobState.SUCCEEDED
        )
        await service.cancel(
            owner=owner,
            job_id=jobs["stopping"],
            request=ContainerJobCancelRequest(idempotencyKey="operator-stop"),
        )
        await session.commit()
        temporal.signal_container_job_cancel.reset_mock()

        results = await service.cancel_host_jobs(
            source_kind="omnigent", session_id="lease-1"
        )

        assert {item.job_id for item in results} == {jobs["queued"], jobs["running"]}
        assert all(item.accepted and item.state == "canceling" for item in results)
        assert sorted(
            call.args[0] for call in temporal.signal_container_job_cancel.await_args_list
        ) == sorted([jobs["queued"], jobs["running"]])
        states = {
            key: (await service.repository.get_for_owner(owner=owner, job_id=job_id))
            for key, job_id in jobs.items()
        }
        assert states["finished"].state == "succeeded"
        assert states["next-attempt"].state == "queued"
        assert states["other-runtime"].state == "queued"
        # A stop already requested keeps its own idempotency key.
        assert states["stopping"].cancel_idempotency_key == "operator-stop"

        # Repeated cleanup finds nothing left to stop.
        temporal.signal_container_job_cancel.reset_mock()
        assert await service.cancel_host_jobs(
            source_kind="omnigent", session_id="lease-1"
        ) == ()
        temporal.signal_container_job_cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_host_cleanup_keeps_a_job_that_finishes_during_cleanup(
    session_factory, temporal
) -> None:
    owner = OwnerIdentity(principalId="step-1", principalType="service")
    async with session_factory() as session:
        service = ContainerJobService(session, temporal=temporal)
        job_ids = []
        for key in ("first", "second"):
            record, _ = await service.repository.create_or_replay(
                owner=owner, request=_host_job(key, lease="lease-1")
            )
            job_ids.append(record.job_id)
        await session.commit()

    finished: list[str] = []

    async def other_job_finishes(job_id: str) -> None:
        # While cleanup stops one job, the other one finishes on its own.
        if finished:
            return
        other = next(item for item in job_ids if item != job_id)
        async with session_factory() as worker_session:
            await ContainerJobService(worker_session).repository.record_observation(
                owner=owner, job_id=other, state=ContainerJobState.SUCCEEDED
            )
            await worker_session.commit()
        finished.append(other)

    temporal.signal_container_job_cancel.side_effect = other_job_finishes
    async with session_factory() as session:
        results = await ContainerJobService(
            session, temporal=temporal
        ).cancel_host_jobs(source_kind="omnigent", session_id="lease-1")
        await session.commit()

    assert [item.job_id for item in results if item.accepted] == [
        job_id for job_id in job_ids if job_id not in finished
    ]
    temporal.signal_container_job_cancel.assert_awaited_once()
    async with session_factory() as session:
        record = await ContainerJobService(session).repository.get_for_owner(
            owner=owner, job_id=finished[0]
        )
        assert record.state == "succeeded"


@pytest.mark.asyncio
async def test_logs_return_bounded_owner_scoped_pages(session_factory, temporal) -> None:
    owner = OwnerIdentity(principalId="log-owner", principalType="user")
    payload = b"line-0\nline-1\nline-2\n[stderr]\nerr-0\n"
    reader = _FakeArtifactReader(blobs={"artifact://logs": payload})
    async with session_factory() as session:
        service = ContainerJobService(
            session,
            temporal=temporal,
            artifacts=reader,
            artifact_access=ArtifactAccessContext.for_service(
                owner_artifact_principal(owner)
            ),
        )
        accepted = await service.submit(owner=owner, request=submission())

        empty = await service.logs(owner=owner, job_id=accepted.job_id)
        assert empty.entries == [] and empty.next_cursor is None

        await service.repository.record_observation(
            owner=owner, job_id=accepted.job_id, state=ContainerJobState.SUCCEEDED,
            logs_ref="artifact://logs",
        )
        first = await service.logs(
            owner=owner, job_id=accepted.job_id, query=ContainerJobLogQuery(limit=2)
        )
        assert [e.text for e in first.entries] == ["line-0", "line-1"]
        assert first.entries[0].stream == "stdout"
        assert first.next_cursor == "2"

        rest = await service.logs(
            owner=owner, job_id=accepted.job_id,
            query=ContainerJobLogQuery(cursor=first.next_cursor, limit=100),
        )
        assert [e.text for e in rest.entries] == ["line-2", "[stderr]", "err-0"]
        assert rest.entries[-1].stream == "stderr"
        assert rest.next_cursor is None
        # Reads use the same artifact principal the workflow published under.
        assert reader.read_principals == [owner_artifact_principal(owner)] * 2

        with pytest.raises(ValueError, match="valid offset"):
            await service.logs(
                owner=owner,
                job_id=accepted.job_id,
                query=ContainerJobLogQuery(cursor="abc"),
            )
        with pytest.raises(ValueError, match="non-negative"):
            await service.logs(
                owner=owner,
                job_id=accepted.job_id,
                query=ContainerJobLogQuery(cursor="-1"),
            )

        with pytest.raises(ContainerJobNotFoundError):
            await service.logs(
                owner=OwnerIdentity(principalId="intruder", principalType="user"),
                job_id=accepted.job_id,
            )


@pytest.mark.asyncio
async def test_artifacts_return_references_and_publication(session_factory, temporal) -> None:
    owner = OwnerIdentity(principalId="art-owner", principalType="user")
    sha = "a" * 64
    reader = _FakeArtifactReader(
        blobs={
            "artifact://manifest": json.dumps(
                {
                    "jobId": "container-job:" + "0" * 32,
                    "artifacts": [
                        {
                            "name": "outputs.tar.gz",
                            "artifactRef": "artifact://outputs",
                            "sizeBytes": 42,
                            "sha256": sha,
                            "collectionStatus": "collected",
                        }
                    ],
                    "publication": {"state": "succeeded"},
                }
            ).encode()
        },
    )
    async with session_factory() as session:
        service = ContainerJobService(
            session,
            temporal=temporal,
            artifacts=reader,
            artifact_access=ArtifactAccessContext.for_service(
                owner_artifact_principal(owner)
            ),
        )
        accepted = await service.submit(owner=owner, request=submission())

        none_yet = await service.artifacts(owner=owner, job_id=accepted.job_id)
        assert none_yet.artifacts == [] and none_yet.publication.state == "not_attempted"

        await service.repository.record_observation(
            owner=owner, job_id=accepted.job_id, state=ContainerJobState.SUCCEEDED,
            publication=AuxiliaryOutcome(state="succeeded"),
            artifacts_ref="artifact://manifest",
        )
        page = await service.artifacts(owner=owner, job_id=accepted.job_id)
        assert page.publication.state == "succeeded"
        assert len(page.artifacts) == 1
        entry = page.artifacts[0]
        assert entry.artifact_ref == "artifact://outputs"
        assert entry.size_bytes == 42 and entry.sha256 == sha
        assert entry.name == "outputs.tar.gz"
        assert reader.read_principals == [owner_artifact_principal(owner)]


@pytest.mark.asyncio
async def test_incomplete_or_missing_evidence_raises_stable_error(session_factory, temporal) -> None:
    owner = OwnerIdentity(principalId="ev-owner", principalType="user")
    reader = _FakeArtifactReader(
        artifacts={"artifact://outputs": _FakeArtifact(sha256=None, size_bytes=None)}
    )
    async with session_factory() as session:
        service = ContainerJobService(
            session,
            temporal=temporal,
            artifacts=reader,
            artifact_access=ArtifactAccessContext.for_service(
                owner_artifact_principal(owner)
            ),
        )
        accepted = await service.submit(owner=owner, request=submission())
        await service.repository.record_observation(
            owner=owner, job_id=accepted.job_id, state=ContainerJobState.SUCCEEDED,
            logs_ref="artifact://missing", artifacts_ref="artifact://outputs",
        )
        with pytest.raises(ContainerJobEvidenceUnavailableError):
            await service.logs(owner=owner, job_id=accepted.job_id)
        with pytest.raises(ContainerJobEvidenceUnavailableError):
            await service.artifacts(owner=owner, job_id=accepted.job_id)


def legacy_submission(*, key: str = "legacy-key") -> ContainerJobSubmitRequest:
    """An already-admitted pre-upgrade request: shared-pool CPU, adaptive memory."""

    return ContainerJobSubmitRequest(
        idempotencyKey=key,
        source={"source": "mcp", "callerRequestId": "legacy"},
        spec={
            "image": "alpine",
            "workspaceRef": {"kind": "sandbox", "workspaceId": "run"},
            "resources": {
                "cpuMillis": 0,
                "memoryMiB": 4096,
                "minimumMemoryMiB": 2048,
            },
        },
    )


@pytest.mark.asyncio
async def test_exact_retry_of_legacy_job_preserves_original_and_restarts_temporal(
    session_factory,
) -> None:
    """MoonLadderStudios/MoonMind#4456: a legacy retry keeps a continuation.

    The persisted legacy row is seeded directly through the repository layer,
    simulating a pre-upgrade admitted job (historical zero-valued CPU and
    memory range intact) with a prior Temporal-start terminal outcome. An
    exact replay is then accepted, keeps the original serialized request,
    and resubmits that original request to Temporal so the
    workflow/backend composition can resolve the fixed-resource successor.
    A duplicate retry converges on the same job.
    """

    from unittest.mock import AsyncMock

    owner = OwnerIdentity(principalId="legacy-owner", principalType="user")
    temporal = AsyncMock()
    temporal.start_container_job.side_effect = RuntimeError("temporal unavailable")

    # Seed the pre-upgrade admitted row without going through submit, which
    # must (and does) reject new legacy-shaped identities.
    async with session_factory() as seed_session:
        seed_service = ContainerJobService(seed_session, temporal=AsyncMock())
        seeded, created = await seed_service.repository.create_or_replay(
            owner=owner, request=legacy_submission()
        )
        assert created is False or seeded is not None
        seeded.state = ContainerJobState.FAILED.value
        seeded.terminal_outcome_json = TerminalOutcome(
            failureClass=ContainerJobFailureClass.TEMPORAL_START,
            message="Temporal workflow start failed before the durable handoff completed.",
        ).model_dump(mode="json", by_alias=True, exclude_none=True)
        await seed_session.commit()
        seeded_job_id = seeded.job_id

    temporal.start_container_job.side_effect = None
    temporal.start_container_job.return_value = None

    async with session_factory() as retry_session:
        accepted = await ContainerJobService(
            retry_session,
            temporal=temporal,
        ).submit(owner=owner, request=legacy_submission())
    assert accepted.job_id == seeded_job_id
    assert accepted.replayed is True

    restarted = temporal.start_container_job.await_args_list[-1].args[0]
    assert restarted.request.spec.resources.cpu_millis == 0
    assert restarted.request.spec.resources.minimum_memory_mib == 2048

    async with session_factory() as status_session:
        service = ContainerJobService(status_session, temporal=AsyncMock())
        persisted = await service.status(owner=owner, job_id=accepted.job_id)
        record = await service.repository.find_exact_replay(
            owner=owner, request=legacy_submission()
        )
    assert persisted.state == "queued"
    assert persisted.terminal is None
    assert record is not None
    assert record.request_json["spec"]["resources"]["cpuMillis"] == 0
    assert record.request_json["spec"]["resources"]["minimumMemoryMiB"] == 2048

    # A lost acknowledgment retried exactly converges on the same job identity.
    async with session_factory() as duplicate_session:
        duplicate = await ContainerJobService(
            duplicate_session,
            temporal=temporal,
        ).submit(owner=owner, request=legacy_submission())
    assert duplicate.job_id == accepted.job_id
    assert duplicate.replayed is True


@pytest.mark.asyncio
async def test_new_legacy_shaped_submissions_require_explicit_resources(
    session_factory, temporal
) -> None:
    """New jobs never inherit the legacy successor path at submission.

    The fixed-resource successor is reserved for exact replays of
    already-admitted jobs; a new identity carrying retired semantics is
    rejected before any durable record or Temporal handoff exists.
    """

    owner = OwnerIdentity(principalId="new-job-owner", principalType="user")
    async with session_factory() as session:
        service = ContainerJobService(session, temporal=temporal)
        with pytest.raises(ValueError, match="must be explicit"):
            await service.submit(owner=owner, request=legacy_submission(key="new-key"))
        assert await service.repository.find_exact_replay(
            owner=owner, request=legacy_submission(key="new-key")
        ) is None
    assert temporal.start_container_job.await_count == 0


def legacy_scanner_submission(*, key: str = "legacy-scan") -> ContainerJobSubmitRequest:
    """A scanner job admitted before it read a captured input attachment."""

    from moonmind.security.repository_scanners import RepositoryScan, build_scanner_job

    workload = build_scanner_job(
        RepositoryScan(scanner="gitleaks", outputDirectory="artifacts/scan")
    )
    workload.pop("inputAttachments")
    workload.pop("imageSourceRef")
    workload["command"] = workload["command"][:-2]
    return ContainerJobSubmitRequest(
        idempotencyKey=key,
        source={"source": "mcp", "callerRequestId": "legacy-scan"},
        spec={
            **workload,
            "image": "alpine",
            "workspaceRef": {"kind": "sandbox", "workspaceId": "run"},
        },
    )


@pytest.mark.asyncio
async def test_exact_replay_of_admitted_legacy_scanner_job_keeps_its_identity(
    session_factory, temporal
) -> None:
    owner = OwnerIdentity(principalId="legacy-scan-owner", principalType="user")
    async with session_factory() as seed_session:
        seeded, _ = await ContainerJobService(
            seed_session, temporal=AsyncMock()
        ).repository.create_or_replay(owner=owner, request=legacy_scanner_submission())
        await seed_session.commit()
        seeded_job_id = seeded.job_id

    async with session_factory() as session:
        service = ContainerJobService(session, temporal=temporal)
        # A retry after a lost acknowledgment converges on the admitted job.
        accepted = await service.submit(
            owner=owner, request=legacy_scanner_submission()
        )
        assert accepted.job_id == seeded_job_id and accepted.replayed is True
        # A new identity carrying the retired shape is still refused.
        with pytest.raises(ValueError, match="captured input"):
            await service.submit(
                owner=owner, request=legacy_scanner_submission(key="new-scan")
            )
        assert (
            await service.repository.find_exact_replay(
                owner=owner, request=legacy_scanner_submission(key="new-scan")
            )
            is None
        )
    assert temporal.start_container_job.await_count == 1


@pytest.mark.asyncio
async def test_cancellation_intent_survives_signal_failure(session_factory, temporal):
    from api_service.db.models import ContainerJobRecord

    owner = OwnerIdentity(principalId="operator", principalType="user")
    async with session_factory() as session:
        accepted = await ContainerJobService(session, temporal=temporal).submit(
            owner=owner, request=submission()
        )
    temporal.signal_container_job_cancel.side_effect = RuntimeError(
        "Temporal unavailable"
    )
    async with session_factory() as session:
        with pytest.raises(RuntimeError, match="Temporal unavailable"):
            await ContainerJobService(session, temporal=temporal).cancel(
                owner=owner,
                job_id=accepted.job_id,
                request=ContainerJobCancelRequest(idempotencyKey="stop-once"),
            )
    async with session_factory() as session:
        record = await session.get(ContainerJobRecord, accepted.job_id)
        assert record.cancel_idempotency_key == "stop-once"
        assert record.state == "canceling"
    temporal.signal_container_job_cancel.side_effect = None
    async with session_factory() as session:
        await ContainerJobService(session, temporal=temporal).cancel(
            owner=owner,
            job_id=accepted.job_id,
            request=ContainerJobCancelRequest(idempotencyKey="stop-once"),
        )
    assert temporal.signal_container_job_cancel.await_count == 2
