"""Unit tests for local-dev Temporal artifact service behavior."""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.db.models import (
    Base,
    MoonMindWorkflowState,
    TemporalArtifact,
    TemporalArtifactRedactionLevel,
    TemporalArtifactRetentionClass,
    TemporalArtifactStatus,
    TemporalArtifactStorageBackend,
    TemporalExecutionCanonicalRecord,
    TemporalExecutionOwnerType,
    TemporalWorkflowType,
)
from moonmind.workflows.temporal import artifacts as artifact_module
from moonmind.workflows.temporal.artifacts import (
    ExecutionRef,
    LocalTemporalArtifactStore,
    S3TemporalArtifactStore,
    TemporalArtifactAuthorizationError,
    TemporalArtifactError,
    TemporalArtifactRepository,
    TemporalArtifactService,
    TemporalArtifactStateError,
    TemporalArtifactStore,
    TemporalArtifactValidationError,
    build_artifact_ref,
    generate_artifact_id,
)
from moonmind.workflows.temporal.report_artifacts import (
    REPORT_ARTIFACT_LINK_TYPES,
    build_report_bundle_result,
    validate_report_artifact_contract,
    validate_report_bundle_result,
)
from tests.artifact_access import access_for_test

pytestmark = [pytest.mark.asyncio]


@pytest.mark.parametrize("surface", ["read", "read_path", "read_chunks", "compute_preview"])
@pytest.mark.parametrize(("fault", "code", "retryable"), [
    (TimeoutError("synthetic timeout"), "artifact_storage_unavailable", True),
    (EndpointConnectionError(endpoint_url="http://synthetic.invalid"), "artifact_storage_unavailable", True),
    (ClientError({"Error": {"Code": "SlowDown"}}, "GetObject"), "artifact_storage_unavailable", True),
    (ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject"), "artifact_storage_forbidden", False),
    (PermissionError("synthetic permission"), "artifact_storage_forbidden", False),
    (ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject"), "artifact_bytes_missing", False),
    (FileNotFoundError("synthetic missing file"), "artifact_bytes_missing", False),
])
async def test_read_faults_keep_storage_meaning_and_preserve_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface: str,
    fault: Exception, code: str, retryable: bool,
) -> None:
    async with temporal_db(tmp_path) as maker:
        async with maker() as session:
            repository = TemporalArtifactRepository(session)
            store = LocalTemporalArtifactStore(tmp_path / "artifacts")
            service = TemporalArtifactService(repository, store=store)
            artifact, _ = await service.create(principal="owner", content_type="text/plain")
            await service.write_complete(artifact_id=artifact.artifact_id, principal="owner", payload=b"retained")

            def fail(*args, **kwargs):
                raise fault

            def fail_stream(*args, **kwargs):
                yield fail()

            target = "read_bytes" if surface == "compute_preview" else {"read": "read_bytes", "read_path": "read_path", "read_chunks": "read_chunks"}[surface]
            original = getattr(store, target)
            monkeypatch.setattr(store, target, fail_stream if target == "read_chunks" else fail)
            with pytest.raises(TemporalArtifactError) as raised:
                await getattr(service, surface)(
                    artifact_id=artifact.artifact_id, access=access_for_test("owner")
                )
            assert raised.value.code == code
            assert raised.value.retryable is retryable
            assert type(raised.value.__cause__) is type(fault)
            assert raised.value.__cause__.args == fault.args
            assert "synthetic" not in str(raised.value)
            assert artifact.status is TemporalArtifactStatus.COMPLETE
            monkeypatch.setattr(store, target, original)
            _, data = await service.read(
                artifact_id=artifact.artifact_id, access=access_for_test("owner")
            )
            assert data == b"retained"

@asynccontextmanager
async def temporal_db(tmp_path: Path):
    """Provide isolated async sqlite DB for Temporal artifact tests."""

    db_url = f"sqlite+aiosqlite:///{tmp_path}/temporal_artifacts.db"
    engine = create_async_engine(db_url, future=True)
    session_maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        yield session_maker
    finally:
        await engine.dispose()


@pytest.mark.parametrize("cancel", [False, True])
async def test_serving_failure_survives_consumer_cleanup_failure(tmp_path, monkeypatch, cancel):
    async with temporal_db(tmp_path) as maker:
        async with maker() as session:
            store = LocalTemporalArtifactStore(tmp_path / "artifacts")
            service = TemporalArtifactService(TemporalArtifactRepository(session), store=store)
            artifact, _ = await service.create(principal="owner", content_type="text/plain")
            await service.write_complete(artifact_id=artifact.artifact_id, principal="owner", payload=b"retained")
            primary = asyncio.CancelledError() if cancel else TimeoutError("synthetic storage outage")

            def fail(*args, **kwargs):
                raise primary

            async def cleanup(**kwargs):
                raise ConnectionError("synthetic cleanup outage")

            monkeypatch.setattr(store, "read_bytes", fail)
            monkeypatch.setattr(service, "_release_observed_use", cleanup)
            expected = asyncio.CancelledError if cancel else artifact_module.TemporalArtifactUnavailableError
            with pytest.raises(expected) as raised:
                await service.read(
                    artifact_id=artifact.artifact_id, access=access_for_test("owner")
                )
            if cancel:
                assert raised.value is primary
            else:
                assert type(raised.value.__cause__) is type(primary)
                assert raised.value.__cause__.args == primary.args
            assert any("ConnectionError" in note for note in raised.value.__notes__)


@pytest.mark.parametrize(
    "fault",
    [
        ClientError(
            {
                "Error": {
                    "Code": "XMinioStorageFull",
                    "Message": "Storage backend has reached its minimum free drive threshold.",
                },
                "ResponseMetadata": {"HTTPStatusCode": 507},
            },
            "PutObject",
        ),
        ClientError(
            {
                "Error": {"Code": "InsufficientStorage"},
                "ResponseMetadata": {"HTTPStatusCode": 507},
            },
            "PutObject",
        ),
    ],
)
async def test_full_storage_is_reported_as_disk_full_and_stays_retryable(
    tmp_path, monkeypatch, fault
):
    """A full disk is its own diagnosis, still waited out like any outage."""

    async with temporal_db(tmp_path) as maker:
        async with maker() as session:
            repository = TemporalArtifactRepository(session)
            store = LocalTemporalArtifactStore(tmp_path / "artifacts")
            service = TemporalArtifactService(repository, store=store)
            artifact, _ = await service.create(
                principal="owner", content_type="text/plain"
            )

            def fail(*args, **kwargs):
                raise fault

            monkeypatch.setattr(store, "write_bytes", fail)
            with pytest.raises(
                artifact_module.TemporalArtifactUnavailableError
            ) as raised:
                await service.write_complete(
                    artifact_id=artifact.artifact_id,
                    principal="owner",
                    payload=b"journal",
                )
    assert raised.value.code == "artifact_storage_full"
    assert raised.value.dependency == "storage"
    assert raised.value.retryable is True
    assert "disk full" in str(raised.value)
    assert raised.value.__cause__ is fault


async def test_interrupted_upload_is_retryable_storage_outage(tmp_path, monkeypatch):
    """MinIO's IncompleteBody means the PUT was cut short; the same bytes can be sent again.

    Unclassified, it escaped the live journal's outage back-off and ended a
    running agent turn as a contact-administrator dispatch failure.
    """

    fault = ClientError(
        {
            "Error": {
                "Code": "IncompleteBody",
                "Message": "You did not provide the number of bytes specified by the Content-Length HTTP header.",
            },
            "ResponseMetadata": {"HTTPStatusCode": 400},
        },
        "PutObject",
    )
    async with temporal_db(tmp_path) as maker:
        async with maker() as session:
            store = LocalTemporalArtifactStore(tmp_path / "artifacts")
            service = TemporalArtifactService(TemporalArtifactRepository(session), store=store)
            artifact, _ = await service.create(principal="owner", content_type="text/plain")

            def fail(*args, **kwargs):
                raise fault

            with monkeypatch.context() as injected:
                injected.setattr(store, "write_bytes", fail)
                with pytest.raises(artifact_module.TemporalArtifactUnavailableError) as raised:
                    await service.write_complete(
                        artifact_id=artifact.artifact_id, principal="owner", payload=b"journal"
                    )
            assert raised.value.code == "artifact_storage_unavailable"
            assert raised.value.dependency == "storage"
            assert raised.value.retryable is True
            assert raised.value.__cause__ is fault

            completed = await service.write_complete(
                artifact_id=artifact.artifact_id, principal="owner", payload=b"journal"
            )
            assert completed.status is TemporalArtifactStatus.COMPLETE


@pytest.mark.parametrize(("fault", "code", "retryable"), [
    (TimeoutError("synthetic preview write outage"), "artifact_storage_unavailable", True),
    (PermissionError("synthetic preview write denial"), "artifact_storage_forbidden", False),
])
async def test_preview_write_failure_is_storage_failure(tmp_path, monkeypatch, fault, code, retryable):
    async with temporal_db(tmp_path) as maker:
        async with maker() as session:
            repository = TemporalArtifactRepository(session)
            store = LocalTemporalArtifactStore(tmp_path / "artifacts")
            service = TemporalArtifactService(repository, store=store)
            artifact, _ = await service.create(principal="owner", content_type="text/plain")
            await service.write_complete(artifact_id=artifact.artifact_id, principal="owner", payload=b"retained")
            artifact.redaction_level = TemporalArtifactRedactionLevel.RESTRICTED
            await repository.commit()

            def fail(*args, **kwargs):
                raise fault

            with monkeypatch.context() as injected:
                injected.setattr(store, "write_bytes", fail)
                with pytest.raises(TemporalArtifactError) as raised:
                    await service.compute_preview(
                        artifact_id=artifact.artifact_id,
                        access=access_for_test("owner"),
                    )
                assert raised.value.code == code
                assert raised.value.retryable is retryable
            assert artifact.status is TemporalArtifactStatus.COMPLETE
            assert not (artifact.metadata_json or {}).get("preview_artifact_id")
            preview = await service.compute_preview(
                artifact_id=artifact.artifact_id, access=access_for_test("owner")
            )
            assert preview.artifact_id != artifact.artifact_id
            _, payload = await service.read(
                artifact_id=artifact.artifact_id, access=access_for_test("owner")
            )
            assert payload == b"retained"


@pytest.mark.parametrize("streaming", [False, True])
async def test_s3_serving_error_survives_stream_close_error(monkeypatch, streaming):
    primary = TimeoutError("synthetic serving failure")

    class Body:
        def read(self):
            raise primary
        def iter_chunks(self, size):
            yield self.read()
        def close(self):
            raise RuntimeError("synthetic cleanup failure")

    class Client:
        def head_bucket(self, **kwargs):
            pass
        def get_object(self, **kwargs):
            return {"Body": Body()}

    monkeypatch.setattr(artifact_module.boto3, "client", lambda **kwargs: Client())
    store = S3TemporalArtifactStore(endpoint_url="http://synthetic.invalid", bucket="fixture", access_key_id="fixture", secret_access_key="fixture", region_name="us-east-1", use_ssl=False)
    with pytest.raises(TimeoutError) as raised:
        list(store.read_chunks("key")) if streaming else store.read_bytes("key")
    assert raised.value is primary
    assert "RuntimeError" in raised.value.__notes__[0]

class _MultipartMemoryStore(TemporalArtifactStore):
    """In-memory multipart-capable store used for service unit tests."""

    def __init__(self) -> None:
        self._objects: dict[str, bytes] = {}
        self._uploads: dict[str, dict[int, bytes]] = {}

    @property
    def backend(self):
        return TemporalArtifactStorageBackend.S3

    @property
    def supports_multipart(self) -> bool:
        return True

    def build_storage_key(self, *, namespace: str, artifact_id: str, now):
        _ = now
        return f"{namespace}/artifacts/{artifact_id}"

    def write_bytes(
        self, storage_key: str, payload: bytes, *, content_type=None
    ) -> None:
        _ = content_type
        self._objects[storage_key] = payload

    def read_bytes(self, storage_key: str) -> bytes:
        return self._objects[storage_key]

    def read_chunks(self, storage_key: str, *, chunk_size: int = 64 * 1024):
        data = self._objects[storage_key]
        for idx in range(0, len(data), chunk_size):
            yield data[idx : idx + chunk_size]

    def read_path(self, storage_key: str):
        raise TemporalArtifactValidationError("memory store has no path reads")

    def delete(self, storage_key: str) -> None:
        self._objects.pop(storage_key, None)

    def create_multipart_upload(self, *, storage_key: str, content_type=None) -> str:
        _ = content_type
        upload_id = f"upload-{storage_key}"
        self._uploads[upload_id] = {}
        return upload_id

    def upload_multipart_part(
        self,
        *,
        storage_key: str,
        upload_id: str,
        part_number: int,
        payload: bytes,
    ) -> str:
        _ = storage_key
        return self.put_part(upload_id, part_number, payload)

    def complete_multipart_upload(
        self, *, storage_key: str, upload_id: str, parts: list[dict]
    ):
        assembled = b""
        for part in sorted(parts, key=lambda row: row["part_number"]):
            etag = part["etag"]
            assembled += self._uploads[upload_id][int(etag)]
        self._objects[storage_key] = assembled

    def abort_multipart_upload(self, *, storage_key: str, upload_id: str):
        _ = storage_key
        self._uploads.pop(upload_id, None)

    def presign_download(
        self,
        *,
        storage_key: str,
        expires_in_seconds: int,
        download_filename: str | None = None,
    ):
        _ = expires_in_seconds, download_filename
        return f"https://example.test/download/{storage_key}"

    def put_part(self, upload_id: str, part_number: int, payload: bytes) -> str:
        self._uploads[upload_id][part_number] = payload
        return str(part_number)

class _EventuallyVisibleMemoryStore(_MultipartMemoryStore):
    """Store that hides uploaded bytes for a bounded number of initial reads."""

    def __init__(self, missing_read_count: int) -> None:
        super().__init__()
        self._missing_read_count = missing_read_count
        self.read_attempts = 0

    def read_bytes(self, storage_key: str) -> bytes:
        self.read_attempts += 1
        if self.read_attempts <= self._missing_read_count:
            raise KeyError(storage_key)
        return super().read_bytes(storage_key)

async def test_generate_artifact_id_uses_art_prefix_and_ulid_shape() -> None:
    """Generated artifact IDs should follow ``art_<ULID>`` shape."""

    artifact_id = generate_artifact_id()
    assert artifact_id.startswith("art_")
    suffix = artifact_id[len("art_") :]
    assert len(suffix) == 26
    allowed = set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")
    assert set(suffix).issubset(allowed)

async def test_local_store_rejects_traversal_storage_key(tmp_path: Path) -> None:
    """Storage key traversal attempts should be rejected."""

    store = LocalTemporalArtifactStore(tmp_path)
    with pytest.raises(TemporalArtifactValidationError):
        store.resolve_storage_key("../escape.txt")

async def test_s3_store_uses_thread_local_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S3 store should allocate one boto3 client per thread."""

    created_clients: list[object] = []

    class _DummyS3Client:
        def __init__(self, index: int) -> None:
            self.index = index

        def head_bucket(self, *, Bucket: str) -> None:
            _ = Bucket

    def _fake_boto3_client(service_name: str, **kwargs: object) -> _DummyS3Client:
        assert service_name == "s3"
        assert kwargs["endpoint_url"] == "http://example.test:9000"
        client = _DummyS3Client(len(created_clients))
        created_clients.append(client)
        return client

    monkeypatch.setattr(
        "moonmind.workflows.temporal.artifacts.boto3.client",
        _fake_boto3_client,
    )

    store = S3TemporalArtifactStore(
        endpoint_url="http://example.test:9000",
        bucket="bucket-1",
        access_key_id="access",
        secret_access_key="secret",
        region_name="us-east-1",
        use_ssl=False,
    )

    main_thread_client = store._client
    assert store._client is main_thread_client

    other_thread_client = await asyncio.get_running_loop().run_in_executor(
        None,
        lambda: store._client,
    )

    assert other_thread_client is not main_thread_client
    assert len(created_clients) == 2

@pytest.mark.parametrize("code", ["BucketAlreadyOwnedByYou", "BucketAlreadyExists"])
async def test_s3_store_accepts_bucket_created_concurrently(
    monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    """A fresh install's services race to create the bucket; losing is not an error."""

    class _RacingS3Client:
        created_elsewhere = False

        def head_bucket(self, *, Bucket: str) -> None:
            if not self.created_elsewhere:
                raise ClientError({"Error": {"Code": "404"}}, "HeadBucket")

        def create_bucket(self, *, Bucket: str) -> None:
            # Another service created the bucket between our check and create.
            type(self).created_elsewhere = True
            raise ClientError({"Error": {"Code": code}}, "CreateBucket")

    monkeypatch.setattr(
        "moonmind.workflows.temporal.artifacts.boto3.client",
        lambda service_name, **kwargs: _RacingS3Client(),
    )

    store = S3TemporalArtifactStore(
        endpoint_url="http://example.test:9000",
        bucket="bucket-1",
        access_key_id="access",
        secret_access_key="secret",
        region_name="us-east-1",
        use_ssl=False,
    )

    assert store._bucket == "bucket-1"


async def test_s3_store_raises_when_bucket_stays_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bucket owned elsewhere or a denied create still fails loudly."""

    class _DeniedS3Client:
        def head_bucket(self, *, Bucket: str) -> None:
            raise ClientError({"Error": {"Code": "404"}}, "HeadBucket")

        def create_bucket(self, *, Bucket: str) -> None:
            raise ClientError(
                {"Error": {"Code": "BucketAlreadyExists"}}, "CreateBucket"
            )

    monkeypatch.setattr(
        "moonmind.workflows.temporal.artifacts.boto3.client",
        lambda service_name, **kwargs: _DeniedS3Client(),
    )

    with pytest.raises(ClientError):
        S3TemporalArtifactStore(
            endpoint_url="http://example.test:9000",
            bucket="bucket-1",
            access_key_id="access",
            secret_access_key="secret",
            region_name="us-east-1",
            use_ssl=False,
        )


@pytest.mark.parametrize(
    ("head_error", "expected"),
    [
        (None, True),
        (ClientError({"Error": {"Code": "404"}}, "HeadObject"), False),
        (ClientError({"Error": {"Code": "NoSuchKey"}}, "HeadObject"), False),
        (ClientError({"Error": {"Code": "NotFound"}}, "HeadObject"), False),
        (ClientError({"Error": {"Code": "403"}}, "HeadObject"), ClientError),
        (ClientError({"Error": {"Code": "AccessDenied"}}, "HeadObject"), ClientError),
        (ClientError({"Error": {"Code": "InternalError"}}, "HeadObject"), ClientError),
        (ClientError({"Error": {"Code": "SlowDown"}}, "HeadObject"), ClientError),
        (
            EndpointConnectionError(endpoint_url="http://example.test:9000"),
            EndpointConnectionError,
        ),
    ],
)
async def test_s3_store_object_exists_reports_absence_only_for_missing_keys(
    monkeypatch: pytest.MonkeyPatch, head_error: Exception | None, expected: object
) -> None:
    """Purge treats False as confirmed deletion, so unknown state must raise."""

    class _HeadS3Client:
        def head_bucket(self, *, Bucket: str) -> None:
            _ = Bucket

        def head_object(self, *, Bucket: str, Key: str) -> dict[str, int]:
            assert (Bucket, Key) == ("bucket-1", "artifacts/key-1")
            if head_error is not None:
                raise head_error
            return {"ContentLength": 3}

    monkeypatch.setattr(
        "moonmind.workflows.temporal.artifacts.boto3.client",
        lambda service_name, **kwargs: _HeadS3Client(),
    )
    store = S3TemporalArtifactStore(
        endpoint_url="http://example.test:9000",
        bucket="bucket-1",
        access_key_id="access",
        secret_access_key="secret",
        region_name="us-east-1",
        use_ssl=False,
    )

    if isinstance(expected, bool):
        assert store.object_exists("artifacts/key-1") is expected
    else:
        with pytest.raises(expected):
            store.object_exists("artifacts/key-1")


async def test_create_write_read_and_list_for_execution(tmp_path: Path) -> None:
    """Service should create, upload, read, and list artifacts by execution linkage."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )

            artifact, upload = await service.create(
                principal="user-1",
                content_type="text/plain",
                link={
                    "namespace": "moonmind",
                    "workflow_id": "wf-1",
                    "run_id": "run-1",
                    "link_type": "output.primary",
                    "label": "Final output",
                },
            )
            assert upload.upload_url.endswith(f"/{artifact.artifact_id}/content")

            completed = await service.write_complete(
                artifact_id=artifact.artifact_id,
                principal="user-1",
                payload=b"artifact-bytes",
                content_type="text/plain",
            )
            assert completed.status is TemporalArtifactStatus.COMPLETE
            ref = build_artifact_ref(completed)
            assert ref.artifact_id == artifact.artifact_id
            assert ref.size_bytes == len(b"artifact-bytes")

            _artifact, payload = await service.read(
                artifact_id=artifact.artifact_id, access=access_for_test("user-1")
            )
            assert payload == b"artifact-bytes"

            listed = await service.list_for_execution(
                namespace="moonmind",
                workflow_id="wf-1",
                run_id="run-1",
                access=access_for_test("user-1"),
            )
            assert [item.artifact_id for item in listed] == [artifact.artifact_id]

async def test_create_rejects_model_provenance_metadata(tmp_path: Path) -> None:
    """MM-790: Artifacts must not carry model/provider provenance in metadata."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )

            with pytest.raises(
                TemporalArtifactValidationError,
                match="model/provider provenance",
            ):
                await service.create(
                    principal="user-1",
                    content_type="text/plain",
                    metadata_json={
                        "provenance": {
                            "workflowId": "wf-1",
                            "providerId": "openai",
                        }
                    },
                )

async def test_report_artifact_contract_accepts_supported_link_types() -> None:
    """MM-492: Report artifact link types should be explicit and stable."""

    assert REPORT_ARTIFACT_LINK_TYPES == frozenset(
        {
            "report.primary",
            "report.summary",
            "report.structured",
            "report.evidence",
            "report.appendix",
            "report.findings_index",
            "report.export",
        }
    )

    for link_type in REPORT_ARTIFACT_LINK_TYPES:
        validate_report_artifact_contract(
            link_type=link_type,
            metadata={
                "artifact_type": "unit_test_report",
                "report_type": "unit_test",
                "report_scope": "final",
                "title": "Unit test report",
                "producer": "pytest",
                "subject": "tests/unit",
                "render_hint": "json",
                "counts": {"total": 3, "failed": 0},
                "step_id": "test",
                "attempt": 1,
            },
        )

async def test_report_artifact_contract_rejects_unsupported_report_link_type() -> None:
    """MM-460: Unknown report link types must not create implicit semantics."""

    with pytest.raises(
        TemporalArtifactValidationError,
        match="unsupported report artifact link_type",
    ):
        validate_report_artifact_contract(
            link_type="report.raw_dump",
            metadata={"title": "Raw dump"},
        )

@pytest.mark.parametrize(
    ("metadata", "message"),
    [
        ({"title": "Report", "unexpected": "value"}, "unsupported report metadata key"),
        ({"title": "x" * 2049}, "report metadata value is too large"),
        ({"token": "abc123"}, "unsafe report metadata key"),
        ({"title": "token=abc123"}, "unsafe report metadata value"),
        ({"counts": {"raw_payload": "x" * 2049}}, "report metadata value is too large"),
    ],
)
async def test_report_artifact_contract_rejects_unsafe_metadata(
    metadata: dict[str, object],
    message: str,
) -> None:
    """MM-460: Report metadata should stay bounded and safe for display."""

    with pytest.raises(TemporalArtifactValidationError, match=message):
        validate_report_artifact_contract(
            link_type="report.primary",
            metadata=metadata,
        )

async def test_create_accepts_report_primary_with_bounded_metadata(
    tmp_path: Path,
) -> None:
    """MM-460: Report artifacts should use the existing artifact store."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )

            artifact, _upload = await service.create(
                principal="workflow-producer",
                content_type="text/markdown",
                link={
                    "namespace": "moonmind",
                    "workflow_id": "wf-report",
                    "run_id": "run-report",
                    "link_type": "report.primary",
                    "label": "Final report",
                },
                metadata_json={
                    "artifact_type": "unit_test_report",
                    "report_type": "unit_test",
                    "report_scope": "final",
                    "title": "Final unit test report",
                    "producer": "pytest",
                    "subject": "tests/unit",
                    "render_hint": "text",
                    "is_final_report": True,
                },
            )

            links = await repo.list_links(artifact.artifact_id)
            assert artifact.metadata_json["report_type"] == "unit_test"
            assert links[0].link_type == "report.primary"

async def test_report_primary_and_summary_default_to_long_retention(
    tmp_path: Path,
) -> None:
    """MM-463: Canonical report and summary artifacts should be retained long."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )

            for link_type in ("report.primary", "report.summary", "report.appendix", "report.findings_index", "report.export"):
                artifact, _upload = await service.create(
                    principal="workflow-producer",
                    content_type="text/markdown",
                    link={
                        "namespace": "moonmind",
                        "workflow_id": "wf-report",
                        "run_id": "run-report",
                        "link_type": link_type,
                    },
                    metadata_json={"title": f"{link_type} artifact"},
                )

                assert artifact.retention_class is TemporalArtifactRetentionClass.LONG

async def test_report_structured_and_evidence_retention_policy_defaults(
    tmp_path: Path,
) -> None:
    """MM-463: Structured/evidence reports default to standard unless overridden."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )

            for link_type in ("report.structured", "report.evidence"):
                artifact, _upload = await service.create(
                    principal="workflow-producer",
                    content_type="application/json",
                    link={
                        "namespace": "moonmind",
                        "workflow_id": "wf-report",
                        "run_id": "run-report",
                        "link_type": link_type,
                    },
                    metadata_json={"title": f"{link_type} artifact"},
                )
                assert (
                    artifact.retention_class is TemporalArtifactRetentionClass.STANDARD
                )

            evidence, _upload = await service.create(
                principal="workflow-producer",
                content_type="application/json",
                retention_class=TemporalArtifactRetentionClass.LONG,
                link={
                    "namespace": "moonmind",
                    "workflow_id": "wf-report",
                    "run_id": "run-report",
                    "link_type": "report.evidence",
                },
                metadata_json={"title": "Long evidence"},
            )
            assert evidence.retention_class is TemporalArtifactRetentionClass.LONG

async def test_unpin_report_primary_restores_report_retention(tmp_path: Path) -> None:
    """MM-463: Unpinning a final report should restore report-derived retention."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )

            artifact, _upload = await service.create(
                principal="workflow-producer",
                content_type="text/markdown",
                link={
                    "namespace": "moonmind",
                    "workflow_id": "wf-report",
                    "run_id": "run-report",
                    "link_type": "report.primary",
                },
                metadata_json={
                    "title": "Final report",
                    "report_scope": "final",
                    "is_final_report": True,
                },
            )
            assert artifact.retention_class is TemporalArtifactRetentionClass.LONG

            await service.pin(
                artifact_id=artifact.artifact_id,
                principal="workflow-producer",
                reason="retain final report",
            )
            pinned = await repo.get_artifact(artifact.artifact_id)
            assert pinned.retention_class is TemporalArtifactRetentionClass.PINNED

            await service.unpin(
                artifact_id=artifact.artifact_id,
                principal="workflow-producer",
            )
            unpinned = await repo.get_artifact(artifact.artifact_id)
            assert unpinned.retention_class is TemporalArtifactRetentionClass.LONG

async def test_unpin_ephemeral_artifact_restores_ephemeral_retention(
    tmp_path: Path,
) -> None:
    """MM-463: Unpinning trace artifacts should not upgrade retention."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )

            artifact, _upload = await service.create(
                principal="workflow-producer",
                content_type="application/json",
                link={
                    "namespace": "moonmind",
                    "workflow_id": "wf-trace",
                    "run_id": "run-trace",
                    "link_type": "debug.trace",
                },
                metadata_json={"artifact_kind": "integration_event"},
            )
            assert artifact.retention_class is TemporalArtifactRetentionClass.EPHEMERAL

            await service.pin(
                artifact_id=artifact.artifact_id,
                principal="workflow-producer",
                reason="temporary inspection",
            )
            pinned = await repo.get_artifact(artifact.artifact_id)
            assert pinned.retention_class is TemporalArtifactRetentionClass.PINNED

            await service.unpin(
                artifact_id=artifact.artifact_id,
                principal="workflow-producer",
            )
            unpinned = await repo.get_artifact(artifact.artifact_id)
            assert (
                unpinned.retention_class is TemporalArtifactRetentionClass.EPHEMERAL
            )

async def test_create_rejects_bad_report_link_and_metadata(tmp_path: Path) -> None:
    """MM-460: Report publication should fail before unsafe data is stored."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )

            with pytest.raises(
                TemporalArtifactValidationError,
                match="unsupported report artifact link_type",
            ):
                await service.create(
                    principal="workflow-producer",
                    content_type="application/json",
                    link={
                        "namespace": "moonmind",
                        "workflow_id": "wf-report",
                        "run_id": "run-report",
                        "link_type": "report.raw_dump",
                    },
                    metadata_json={"title": "Raw dump"},
                )

            with pytest.raises(
                TemporalArtifactValidationError,
                match="unsafe report metadata",
            ):
                await service.create(
                    principal="workflow-producer",
                    content_type="application/json",
                    link={
                        "namespace": "moonmind",
                        "workflow_id": "wf-report",
                        "run_id": "run-report",
                        "link_type": "report.primary",
                    },
                    metadata_json={"title": "token=abc123"},
                )

async def test_link_artifact_rejects_unsafe_report_metadata(tmp_path: Path) -> None:
    """MM-460: Existing artifacts must satisfy report metadata before report linking."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )
            artifact, _upload = await service.create(
                principal="workflow-producer",
                content_type="application/json",
                metadata_json={"title": "token=abc123"},
            )

            with pytest.raises(
                TemporalArtifactValidationError,
                match="unsafe report metadata",
            ):
                await service.link_artifact(
                    artifact_id=artifact.artifact_id,
                    principal="workflow-producer",
                    execution_ref={
                        "namespace": "moonmind",
                        "workflow_id": "wf-report",
                        "run_id": "run-report",
                        "link_type": "report.primary",
                    },
                )

async def test_link_artifact_allows_internal_preview_metadata_for_reports(
    tmp_path: Path,
) -> None:
    """MM-460: System-added preview metadata must not block report linking."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )
            artifact, _upload = await service.create(
                principal="workflow-producer",
                content_type="text/markdown",
                metadata_json={"title": "Restricted report"},
                redaction_level=TemporalArtifactRedactionLevel.RESTRICTED,
            )
            completed = await service.write_complete(
                artifact_id=artifact.artifact_id,
                principal="workflow-producer",
                payload=b"# Report\nsafe display content",
                content_type="text/markdown",
            )

            assert completed.metadata_json["preview_artifact_id"].startswith("art_")

            link = await service.link_artifact(
                artifact_id=artifact.artifact_id,
                principal="workflow-producer",
                execution_ref={
                    "namespace": "moonmind",
                    "workflow_id": "wf-report",
                    "run_id": "run-report",
                    "link_type": "report.primary",
                },
            )

            assert link.link_type == "report.primary"

async def test_generic_output_links_remain_accepted_with_generic_metadata(
    tmp_path: Path,
) -> None:
    """MM-460: Generic output flows must not require report metadata."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )

            for link_type in ("output.primary", "output.summary", "output.agent_result"):
                artifact, _upload = await service.create(
                    principal="workflow-producer",
                    content_type="application/json",
                    link={
                        "namespace": "moonmind",
                        "workflow_id": "wf-output",
                        "run_id": "run-output",
                        "link_type": link_type,
                    },
                    metadata_json={
                        "integration_name": "openclaw",
                        "raw_result_shape": {"status": "completed"},
                    },
                )
                links = await repo.list_links(artifact.artifact_id)
                assert links[0].link_type == link_type

async def test_latest_report_primary_uses_existing_execution_linkage(
    tmp_path: Path,
) -> None:
    """MM-460: Latest report lookup should use existing execution link filters."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )

            first, _upload = await service.create(
                principal="workflow-producer",
                content_type="text/markdown",
                link={
                    "namespace": "moonmind",
                    "workflow_id": "wf-report",
                    "run_id": "run-report",
                    "link_type": "report.primary",
                },
                metadata_json={"title": "First report"},
            )
            second, _upload = await service.create(
                principal="workflow-producer",
                content_type="text/markdown",
                link={
                    "namespace": "moonmind",
                    "workflow_id": "wf-report",
                    "run_id": "run-report",
                    "link_type": "report.primary",
                },
                metadata_json={"title": "Second report"},
            )

            latest = await service.list_for_execution(
                namespace="moonmind",
                workflow_id="wf-report",
                run_id="run-report",
                link_type="report.primary",
                latest_only=True,
                access=access_for_test("workflow-producer"),
            )

            assert [artifact.artifact_id for artifact in latest] == [
                second.artifact_id
            ]
            assert first.artifact_id != second.artifact_id

async def test_latest_report_primary_coexists_with_intermediate_report_without_mutation(
    tmp_path: Path,
) -> None:
    """MM-493: Later intermediate reports must not mutate prior final report artifacts."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )

            final_bundle = await service.publish_report_bundle(
                principal="workflow-producer",
                namespace="moonmind",
                workflow_id="wf-report",
                run_id="run-report",
                report_type="unit_test_report",
                report_scope="final",
                primary={
                    "payload": "# Final report",
                    "content_type": "text/markdown",
                    "label": "Final report",
                },
            )

            intermediate_bundle = await service.publish_report_bundle(
                principal="workflow-producer",
                namespace="moonmind",
                workflow_id="wf-report",
                run_id="run-report",
                report_type="unit_test_report",
                report_scope="intermediate",
                primary={
                    "payload": "# Intermediate report",
                    "content_type": "text/markdown",
                    "label": "Intermediate report",
                },
            )

            assert (
                final_bundle["primary_report_ref"]["artifact_id"]
                != intermediate_bundle["primary_report_ref"]["artifact_id"]
            )

            final_artifact = await repo.get_artifact(
                final_bundle["primary_report_ref"]["artifact_id"]
            )
            intermediate_artifact = await repo.get_artifact(
                intermediate_bundle["primary_report_ref"]["artifact_id"]
            )
            assert final_artifact.metadata_json["is_final_report"] is True
            assert final_artifact.metadata_json["report_scope"] == "final"
            assert intermediate_artifact.metadata_json["report_scope"] == "intermediate"
            assert (
                intermediate_artifact.metadata_json.get("is_final_report") is None
                or intermediate_artifact.metadata_json.get("is_final_report") is False
            )

            latest = await service.list_for_execution(
                namespace="moonmind",
                workflow_id="wf-report",
                run_id="run-report",
                link_type="report.primary",
                latest_only=True,
                access=access_for_test("workflow-producer"),
            )

            assert [artifact.artifact_id for artifact in latest] == [
                intermediate_bundle["primary_report_ref"]["artifact_id"]
            ]

            final_payload_artifact, final_payload = await service.read(
                artifact_id=final_bundle["primary_report_ref"]["artifact_id"],
                access=access_for_test("workflow-producer"),
            )
            assert final_payload_artifact.artifact_id == final_bundle["primary_report_ref"]["artifact_id"]
            assert final_payload == b"# Final report"

async def test_report_bundle_result_is_compact_and_rejects_inline_payloads() -> None:
    """MM-461: Report bundle results must be refs and bounded metadata only."""

    bundle = build_report_bundle_result(
        primary_report_ref={"artifact_ref_v": 1, "artifact_id": "art_primary"},
        summary_ref={"artifact_ref_v": 1, "artifact_id": "art_summary"},
        structured_ref={"artifact_ref_v": 1, "artifact_id": "art_structured"},
        evidence_refs=({"artifact_ref_v": 1, "artifact_id": "art_evidence"},),
        report_type="unit_test_report",
        report_scope="final",
        sensitivity="restricted",
        counts={"total": 3},
    )

    assert bundle == {
        "report_bundle_v": 1,
        "primary_report_ref": {"artifact_ref_v": 1, "artifact_id": "art_primary"},
        "summary_ref": {"artifact_ref_v": 1, "artifact_id": "art_summary"},
        "structured_ref": {"artifact_ref_v": 1, "artifact_id": "art_structured"},
        "evidence_refs": [{"artifact_ref_v": 1, "artifact_id": "art_evidence"}],
        "report_type": "unit_test_report",
        "report_scope": "final",
        "sensitivity": "restricted",
        "counts": {"total": 3},
    }

    with pytest.raises(TemporalArtifactValidationError, match="unsafe report bundle"):
        validate_report_bundle_result(
            {
                "report_bundle_v": 1,
                "primary_report_ref": {
                    "artifact_ref_v": 1,
                    "artifact_id": "art_primary",
                },
                "report_body": "# inline body",
            }
        )

    with pytest.raises(TemporalArtifactValidationError, match="unsafe report bundle"):
        validate_report_bundle_result(
            {
                "report_bundle_v": 1,
                "primary_report_ref": {
                    "artifact_ref_v": 1,
                    "artifact_id": "art_primary",
                },
                "raw_download_url": "https://example.invalid/report",
            }
        )

@pytest.mark.parametrize(
    "unsafe_key",
    (
        "raw_log",
        "finding_details",
        "presigned_url",
        "evidence_body",
        "raw_stdout",
        "raw_stderr",
        "raw_diagnostics",
    ),
)
async def test_report_bundle_rejects_pentest_unsafe_custom_keys(
    unsafe_key: str,
) -> None:
    with pytest.raises(TemporalArtifactValidationError, match="unsafe report bundle"):
        validate_report_bundle_result(
            {
                "report_bundle_v": 1,
                "primary_report_ref": {
                    "artifact_ref_v": 1,
                    "artifact_id": "art_primary",
                },
                unsafe_key: "inline pentest output body",
            }
        )

async def test_publish_report_bundle_writes_links_final_marker_and_step_metadata(
    tmp_path: Path,
) -> None:
    """MM-461: Activities should publish artifact-backed report bundles."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )

            bundle = await service.publish_report_bundle(
                principal="workflow-producer",
                namespace="moonmind",
                workflow_id="wf-report",
                run_id="run-report",
                report_type="unit_test_report",
                report_scope="final",
                sensitivity="restricted",
                counts={"total": 3},
                step_id="step-1",
                attempt=2,
                scope="step",
                primary={
                    "payload": "# Final report",
                    "content_type": "text/markdown",
                    "label": "Final report",
                    "metadata": {"title": "Final report"},
                },
                summary={
                    "payload": "Summary",
                    "content_type": "text/plain",
                    "label": "Summary",
                },
                structured={
                    "payload": {"findings": [], "status": "complete"},
                    "content_type": "application/json",
                    "label": "Findings JSON",
                },
                evidence=[
                    {
                        "payload": "command output",
                        "content_type": "text/plain",
                        "label": "Command output",
                    }
                ],
            )

            assert bundle["report_bundle_v"] == 1
            assert bundle["report_scope"] == "final"
            assert bundle["primary_report_ref"]["artifact_ref_v"] == 1
            assert bundle["structured_ref"]["artifact_ref_v"] == 1
            assert len(bundle["evidence_refs"]) == 1

            primary = await repo.get_artifact(bundle["primary_report_ref"]["artifact_id"])
            primary_links = await repo.list_links(primary.artifact_id)
            assert primary_links[0].namespace == "moonmind"
            assert primary_links[0].workflow_id == "wf-report"
            assert primary_links[0].run_id == "run-report"
            assert primary_links[0].link_type == "report.primary"
            assert primary_links[0].label == "Final report"
            assert primary.metadata_json["is_final_report"] is True
            assert primary.metadata_json["report_scope"] == "final"
            assert primary.metadata_json["step_id"] == "step-1"
            assert primary.metadata_json["attempt"] == 2
            assert primary.metadata_json["scope"] == "step"

            evidence = await repo.get_artifact(bundle["evidence_refs"][0]["artifact_id"])
            evidence_links = await repo.list_links(evidence.artifact_id)
            assert evidence_links[0].link_type == "report.evidence"

            _structured, structured_payload = await service.read(
                artifact_id=bundle["structured_ref"]["artifact_id"],
                access=access_for_test("workflow-producer"),
            )
            assert structured_payload == b'{"findings": [], "status": "complete"}'


async def test_optional_report_bundle_reconciles_saved_parts_after_interruption(
    tmp_path, monkeypatch
):
    async with temporal_db(tmp_path) as maker:
        async with maker() as session:
            service = TemporalArtifactService(
                TemporalArtifactRepository(session),
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )
            request = dict(
                principal="workflow-producer",
                namespace="moonmind",
                workflow_id="review",
                run_id="review-run",
                report_type="optional_quality_review",
                report_scope="final",
                primary={"payload": "Advisory report", "content_type": "text/markdown"},
                summary={
                    "payload": "Partial observations",
                    "content_type": "text/plain",
                },
            )
            publish = service._publish_report_bundle_component
            primary_refs = []

            async def interrupted(**kwargs):
                if kwargs["link_type"] == "report.summary":
                    raise RuntimeError("response lost after primary save")
                ref = await publish(**kwargs)
                primary_refs.append(ref)
                return ref

            monkeypatch.setattr(
                service, "_publish_report_bundle_component", interrupted
            )
            with pytest.raises(RuntimeError, match="response lost"):
                await service.publish_report_bundle(**request)
            monkeypatch.setattr(service, "_publish_report_bundle_component", publish)
            recovered = await service.publish_report_bundle(**request)
            repeated = await service.publish_report_bundle(**request)
            assert recovered["primary_report_ref"] == primary_refs[0]
            assert repeated == recovered
            changed = await service.publish_report_bundle(
                **{**request, "primary": {"payload": "Different observations"}}
            )
            assert changed["primary_report_ref"] != recovered["primary_report_ref"]


async def test_publish_report_bundle_rejects_missing_and_duplicate_final_marker(
    tmp_path: Path,
) -> None:
    """MM-461: Final bundles must have exactly one canonical final report."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )

            with pytest.raises(TemporalArtifactValidationError, match="primary report"):
                await service.publish_report_bundle(
                    principal="workflow-producer",
                    namespace="moonmind",
                    workflow_id="wf-report",
                    run_id="run-report",
                    report_type="unit_test_report",
                    report_scope="Final",
                    primary=None,
                    evidence=[
                        {
                            "payload": "evidence",
                            "metadata": {"is_final_report": True},
                        }
                    ],
                )

            with pytest.raises(TemporalArtifactValidationError, match="exactly one"):
                await service.publish_report_bundle(
                    principal="workflow-producer",
                    namespace="moonmind",
                    workflow_id="wf-report",
                    run_id="run-report",
                    report_type="unit_test_report",
                    report_scope="final",
                    primary={
                        "payload": "# Final report",
                        "metadata": {"is_final_report": True},
                    },
                    evidence=[
                        {
                            "payload": "evidence",
                            "metadata": {"is_final_report": True},
                        }
                    ],
                )


@pytest.mark.parametrize(
    ("content_type", "payload", "error"),
    [
        ("text/markdown", "# Policy\n\nAccess must use MFA.\n".encode(), None),
        ("text/plain", "Contrôle d'accès.\n".encode(), None),
        ("text/plain", b"\xff\xfe\x00binary", "UTF-8"),
        ("text/markdown", b"# Policy\x00\n", "UTF-8"),
    ],
)
async def test_default_policy_admits_utf8_text_attachments_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content_type: str,
    payload: bytes,
    error: str | None,
) -> None:
    """Text documents are default attachments; their bytes must be text."""

    field = type(artifact_module.settings.workflow).model_fields[
        "agent_job_attachment_allowed_content_types"
    ]
    monkeypatch.setattr(
        artifact_module.settings.workflow,
        "agent_job_attachment_allowed_content_types",
        field.default,
    )

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            service = TemporalArtifactService(
                TemporalArtifactRepository(session),
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )
            artifact, _upload = await service.create(
                principal="user-1",
                content_type=content_type,
                metadata_json={"source": "workflow-start-step-attachment"},
            )
            write = service.write_complete(
                artifact_id=artifact.artifact_id,
                principal="user-1",
                payload=payload,
                content_type=content_type,
            )
            if error is None:
                completed = await write
                assert completed.status is TemporalArtifactStatus.COMPLETE
            else:
                with pytest.raises(TemporalArtifactValidationError, match=error):
                    await write


async def test_write_complete_rejects_invalid_task_image_signature(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task image attachments should be sniffed server-side at completion."""

    monkeypatch.setattr(
        artifact_module.settings.workflow,
        "agent_job_attachment_allowed_content_types",
        ("image/png", "image/jpeg", "image/webp"),
    )

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )
            artifact, _upload = await service.create(
                principal="user-1",
                content_type="image/png",
                metadata_json={"source": "workflow-console-step-attachment"},
            )

            with pytest.raises(
                TemporalArtifactValidationError,
                match="image/png signature",
            ):
                await service.write_complete(
                    artifact_id=artifact.artifact_id,
                    principal="user-1",
                    payload=b"not-a-png",
                    content_type="image/png",
                )

async def test_write_complete_rejects_invalid_image_signature_without_task_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All image uploads should be sniffed, even when metadata is only diagnostic."""

    monkeypatch.setattr(
        artifact_module.settings.workflow,
        "agent_job_attachment_allowed_content_types",
        ("image/png", "image/jpeg", "image/webp"),
    )

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )
            artifact, _upload = await service.create(
                principal="user-1",
                content_type="image/png",
            )

            with pytest.raises(
                TemporalArtifactValidationError,
                match="image/png signature",
            ):
                await service.write_complete(
                    artifact_id=artifact.artifact_id,
                    principal="user-1",
                    payload=b"not-a-png",
                    content_type="image/png",
                )

async def test_create_rejects_reserved_input_attachment_storage_key(
    tmp_path: Path,
) -> None:
    """Worker artifact uploads must not impersonate input attachment namespaces."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )

            with pytest.raises(
                TemporalArtifactValidationError,
                match="reserved input attachment namespace",
            ):
                await service.create(
                    principal="worker-1",
                    content_type="text/plain",
                    metadata_json={
                        "source": "agent-runtime",
                        "artifact_path": "inputs/objective/screenshot.png",
                    },
                )

@pytest.mark.parametrize(
    "reserved_path",
    [
        "./inputs/objective/screenshot.png",
        "/inputs/objective/screenshot.png",
        ".moonmind/inputs/objective/screenshot.png",
        "/.moonmind/inputs/objective/screenshot.png",
    ],
)
async def test_create_rejects_normalized_reserved_input_attachment_storage_keys(
    tmp_path: Path,
    reserved_path: str,
) -> None:
    """Reserved path checks should normalize candidates and prefixes consistently."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )

            with pytest.raises(
                TemporalArtifactValidationError,
                match="reserved input attachment namespace",
            ):
                await service.create(
                    principal="worker-1",
                    content_type="text/plain",
                    metadata_json={
                        "source": "agent-runtime",
                        "artifact_path": reserved_path,
                    },
                )

async def test_create_uses_same_origin_content_endpoint_for_small_s3_uploads(
    tmp_path: Path,
) -> None:
    """Small S3-backed uploads should stay on the API content route."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=_MultipartMemoryStore(),
                direct_upload_max_bytes=1024,
            )

            artifact, upload = await service.create(
                principal="user-1",
                content_type="text/plain",
                size_bytes=11,
            )

            assert upload.mode == "single_put"
            assert upload.upload_url == f"/api/artifacts/{artifact.artifact_id}/content"

async def test_compute_preview_redacts_token_like_pairs(tmp_path: Path) -> None:
    """Preview activity should redact token/password assignments."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )
            artifact, _upload = await service.create(
                principal="user-1",
                content_type="text/plain",
                redaction_level=TemporalArtifactRedactionLevel.RESTRICTED,
            )
            await service.write_complete(
                artifact_id=artifact.artifact_id,
                principal="user-1",
                payload=b"token=abc123\npassword: letmein\nok=true",
                content_type="text/plain",
            )

            preview_ref = await service.compute_preview(
                artifact_id=artifact.artifact_id, access=access_for_test("user-1")
            )
            _preview, preview_bytes = await service.read(
                artifact_id=preview_ref.artifact_id, access=access_for_test("user-1")
            )
            preview_text = preview_bytes.decode("utf-8")
            assert "abc123" not in preview_text
            assert "letmein" not in preview_text
            assert "[REDACTED]" in preview_text

async def test_create_rejects_declared_size_over_local_limit(tmp_path: Path) -> None:
    """Service should fail fast when declared bytes exceed direct-upload max."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
                direct_upload_max_bytes=4,
            )
            with pytest.raises(TemporalArtifactValidationError, match="max bytes"):
                await service.create(
                    principal="user-1",
                    content_type="text/plain",
                    size_bytes=5,
                )

async def test_create_rejects_negative_declared_size(tmp_path: Path) -> None:
    """Service should reject invalid negative declared sizes."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )
            with pytest.raises(
                TemporalArtifactValidationError,
                match="size_bytes must be non-negative",
            ):
                await service.create(
                    principal="user-1",
                    content_type="text/plain",
                    size_bytes=-1,
                )

async def test_create_switches_to_multipart_for_large_declared_size(
    tmp_path: Path,
) -> None:
    """Large declared sizes should return multipart upload instructions."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            store = _MultipartMemoryStore()
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=store,
                direct_upload_max_bytes=4,
            )
            artifact, upload = await service.create(
                principal="user-1",
                content_type="application/octet-stream",
                size_bytes=8,
            )

            assert artifact.upload_mode.value == "multipart"
            assert upload.mode == "multipart"
            assert upload.upload_id is not None

async def test_complete_rejects_undeclared_single_put_over_size_limit(
    tmp_path: Path,
) -> None:
    """Completion must reject oversized single-put uploads without declared size."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            store = _MultipartMemoryStore()
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=store,
                direct_upload_max_bytes=4,
            )
            artifact, _upload = await service.create(
                principal="user-1",
                content_type="application/octet-stream",
            )

            store.write_bytes(
                artifact.storage_key,
                b"oversized",
                content_type="application/octet-stream",
            )

            with pytest.raises(TemporalArtifactValidationError, match="max bytes"):
                await service.complete(
                    artifact_id=artifact.artifact_id,
                    principal="user-1",
                )

async def test_complete_retries_single_put_reads_until_uploaded_bytes_are_visible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-put completion should tolerate short storage visibility delays."""

    monkeypatch.setattr(
        artifact_module,
        "_SINGLE_PUT_READ_RETRY_DELAYS_SECONDS",
        (0.0, 0.0, 0.0, 0.0, 0.0),
    )
    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            store = _EventuallyVisibleMemoryStore(missing_read_count=3)
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=store,
                direct_upload_max_bytes=1024,
            )
            artifact, _upload = await service.create(
                principal="user-1",
                content_type="text/plain",
            )

            store.write_bytes(
                artifact.storage_key,
                b"ready after retries",
                content_type="text/plain",
            )

            completed = await service.complete(
                artifact_id=artifact.artifact_id,
                principal="user-1",
            )

            assert completed.status is TemporalArtifactStatus.COMPLETE
            assert store.read_attempts == 4

async def test_complete_still_fails_when_single_put_bytes_never_appear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-put completion should still return state error after retry budget."""

    monkeypatch.setattr(
        artifact_module,
        "_SINGLE_PUT_READ_RETRY_DELAYS_SECONDS",
        (0.0, 0.0, 0.0, 0.0, 0.0),
    )
    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            store = _EventuallyVisibleMemoryStore(missing_read_count=99)
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=store,
                direct_upload_max_bytes=1024,
            )
            artifact, _upload = await service.create(
                principal="user-1",
                content_type="text/plain",
            )

            with pytest.raises(TemporalArtifactStateError, match="not complete"):
                await service.complete(
                    artifact_id=artifact.artifact_id,
                    principal="user-1",
                )

async def test_complete_single_put_raises_non_visibility_read_error_immediately(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-put completion should not mask non-visibility storage failures."""

    class _AccessDeniedReadStore(_MultipartMemoryStore):
        def read_bytes(self, storage_key: str) -> bytes:
            raise ClientError(
                {"Error": {"Code": "AccessDenied", "Message": "denied"}},
                "GetObject",
            )

    monkeypatch.setattr(
        artifact_module,
        "_SINGLE_PUT_READ_RETRY_DELAYS_SECONDS",
        (0.0, 0.0, 0.0, 0.0, 0.0),
    )
    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            store = _AccessDeniedReadStore()
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=store,
                direct_upload_max_bytes=1024,
            )
            artifact, _upload = await service.create(
                principal="user-1",
                content_type="text/plain",
            )

            store.write_bytes(
                artifact.storage_key,
                b"present but unreadable",
                content_type="text/plain",
            )

            with pytest.raises(ClientError, match="AccessDenied"):
                await service.complete(
                    artifact_id=artifact.artifact_id,
                    principal="user-1",
                )

async def test_complete_multipart_upload_sets_integrity_metadata(
    tmp_path: Path,
) -> None:
    """Multipart completion should persist digest and size metadata deterministically."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            store = _MultipartMemoryStore()
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=store,
                direct_upload_max_bytes=4,
            )
            artifact, upload = await service.create(
                principal="user-1",
                content_type="application/octet-stream",
                size_bytes=8,
            )
            assert upload.upload_id is not None

            etag_1 = store.put_part(upload.upload_id, 1, b"abcd")
            etag_2 = store.put_part(upload.upload_id, 2, b"efgh")
            completed = await service.complete(
                artifact_id=artifact.artifact_id,
                principal="user-1",
                parts=[
                    {"part_number": 1, "etag": etag_1},
                    {"part_number": 2, "etag": etag_2},
                ],
            )

            assert completed.size_bytes == 8
            assert completed.sha256 is not None


async def test_write_payload_complete_persists_trusted_multipart_bytes(
    tmp_path: Path,
) -> None:
    """Trusted activity payloads should honor multipart artifact mode."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            store = _MultipartMemoryStore()
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=store,
                direct_upload_max_bytes=4,
            )
            payload = b"multipart checkpoint archive"
            artifact, upload = await service.create(
                principal="system",
                content_type="application/octet-stream",
                size_bytes=len(payload),
            )

            assert upload.mode == "multipart"
            with pytest.raises(
                TemporalArtifactStateError,
                match="expects multipart completion",
            ):
                await service.write_complete(
                    artifact_id=artifact.artifact_id,
                    principal="system",
                    payload=payload,
                    content_type="application/octet-stream",
                )

            completed = await service.write_payload_complete(
                artifact_id=artifact.artifact_id,
                principal="system",
                payload=payload,
                content_type="application/octet-stream",
            )
            _stored, stored_payload = await service.read(
                artifact_id=artifact.artifact_id, access=access_for_test("system")
            )

            assert completed.status.value == "complete"
            assert completed.size_bytes == len(payload)
            assert completed.sha256 == hashlib.sha256(payload).hexdigest()
            assert stored_payload == payload


async def _pieces(payload: bytes, size: int):
    for offset in range(0, len(payload), size):
        yield payload[offset : offset + size]


@pytest.mark.parametrize("size", [0, 3, 10, 11, 47])
async def test_pieces_become_one_artifact_without_being_held_together(
    tmp_path: Path, monkeypatch, size
) -> None:
    """A payload above the direct limit is uploaded while it is produced."""

    monkeypatch.setattr(artifact_module, "_MULTIPART_WRITE_CHUNK_BYTES", 8)
    payload = bytes(range(97, 97 + 23)) * 3
    payload = payload[:size]
    parts: list[int] = []

    class Store(_MultipartMemoryStore):
        def put_part(self, upload_id, part_number, part):
            parts.append(len(part))
            return super().put_part(upload_id, part_number, part)

        def read_bytes(self, storage_key):
            assert not parts, "a large object was read back whole"
            return super().read_bytes(storage_key)

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            store = Store()
            service = TemporalArtifactService(
                TemporalArtifactRepository(session),
                store=store,
                direct_upload_max_bytes=10,
            )
            completed = await service.write_pieces_complete(
                principal="system",
                pieces=_pieces(payload, 3),
                content_type="application/x-ndjson",
                metadata_json={"name": "journal"},
                retention_days=7,
            )

    assert completed.status.value == "complete"
    assert completed.size_bytes == size
    assert completed.sha256 == hashlib.sha256(payload).hexdigest()
    assert store._objects[completed.storage_key] == payload
    assert parts == ([] if size <= 10 else [8] * (size // 8) + [size % 8])
    assert completed.metadata_json["name"] == "journal"


@pytest.mark.parametrize("failing", ["create", "part", "complete", "source"])
async def test_an_interrupted_piece_upload_is_aborted_and_reported(
    tmp_path: Path, monkeypatch, failing
) -> None:
    """Callers wait out a storage outage, so it must be recognizable as one."""

    monkeypatch.setattr(artifact_module, "_MULTIPART_WRITE_CHUNK_BYTES", 8)
    full = ClientError({"Error": {"Code": "XMinioStorageFull"}}, "UploadPart")

    class Store(_MultipartMemoryStore):
        def create_multipart_upload(self, **kwargs):
            if failing == "create":
                raise full
            return super().create_multipart_upload(**kwargs)

        def put_part(self, upload_id, part_number, part):
            if failing == "part" and part_number == 2:
                raise full
            return super().put_part(upload_id, part_number, part)

        def complete_multipart_upload(self, **kwargs):
            if failing == "complete":
                raise full
            super().complete_multipart_upload(**kwargs)

    async def pieces():
        async for piece in _pieces(b"x" * 40, 3):
            yield piece
        if failing == "source":
            raise ValueError("the source failed")

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            store = Store()
            service = TemporalArtifactService(
                TemporalArtifactRepository(session),
                store=store,
                direct_upload_max_bytes=10,
            )
            with pytest.raises(
                ValueError
                if failing == "source"
                else artifact_module.TemporalArtifactStorageFullError
            ):
                await service.write_pieces_complete(principal="system", pieces=pieces())
            rows = list(await session.scalars(select(TemporalArtifact)))

    assert store._objects == {}
    if failing in {"part", "source"}:
        assert store._uploads == {}
    assert [row.status.value for row in rows] == (
        [] if failing == "create" else ["failed"]
    )


async def test_pieces_can_come_from_the_only_database_connection(
    tmp_path: Path, monkeypatch
) -> None:
    """The journal is read from the database while its upload is open."""

    monkeypatch.setattr(artifact_module, "_MULTIPART_WRITE_CHUNK_BYTES", 8)
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/one.db",
        pool_size=1,
        max_overflow=0,
        pool_timeout=2,
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def pieces():
        for _ in range(12):
            async with sessions() as session:
                value = await session.scalar(text("SELECT 12345"))
            yield str(value).encode()

    try:
        async with sessions() as session:
            completed = await TemporalArtifactService(
                TemporalArtifactRepository(session),
                store=_MultipartMemoryStore(),
                direct_upload_max_bytes=10,
            ).write_pieces_complete(principal="system", pieces=pieces())
    finally:
        await engine.dispose()
    assert completed.size_bytes == 60


async def test_content_addressed_checkpoint_blobs_keep_logical_retention_authority(
    tmp_path: Path,
) -> None:
    """Equivalent checkpoints share bytes until the final logical ref is gone."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            store = LocalTemporalArtifactStore(tmp_path / "artifacts")
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(repo, store=store)
            payload = b"deterministic checkpoint archive"

            first, first_reused = (
                await service.put_content_addressed_payload_complete(
                    principal="system",
                    payload=payload,
                    content_type="application/vnd.moonmind.worktree-archive",
                    scope="checkpoint_archive",
                    retention_class=TemporalArtifactRetentionClass.EPHEMERAL,
                    metadata_json={"artifact_kind": "checkpoint_archive"},
                )
            )
            second, second_reused = (
                await service.put_content_addressed_payload_complete(
                    principal="system",
                    payload=payload,
                    content_type="application/vnd.moonmind.worktree-archive",
                    scope="checkpoint_archive",
                    retention_class=TemporalArtifactRetentionClass.LONG,
                    metadata_json={"artifact_kind": "checkpoint_archive"},
                )
            )

            assert first.artifact_id != second.artifact_id
            assert first.storage_key == second.storage_key
            assert not first_reused
            assert second_reused
            assert first.retention_class is TemporalArtifactRetentionClass.EPHEMERAL
            assert second.retention_class is TemporalArtifactRetentionClass.LONG
            blob_path = store.resolve_storage_key(first.storage_key)
            assert blob_path.read_bytes() == payload

            await service.soft_delete(
                artifact_id=first.artifact_id,
                principal="system",
            )
            await service.hard_delete(
                artifact_id=first.artifact_id,
                principal="system",
            )
            assert blob_path.read_bytes() == payload
            _metadata, restored = await service.read(
                artifact_id=second.artifact_id, access=access_for_test("system")
            )
            assert restored == payload

            await service.soft_delete(
                artifact_id=second.artifact_id,
                principal="system",
            )
            await service.hard_delete(
                artifact_id=second.artifact_id,
                principal="system",
            )
            assert not blob_path.exists()


@pytest.mark.parametrize(
    "corrupt_payload",
    [b"truncated", b"deterministic checkpoint archivf"],
)
async def test_content_addressed_checkpoint_repairs_invalid_existing_blob(
    tmp_path: Path,
    corrupt_payload: bytes,
) -> None:
    """A present key is reusable only when its size and digest both match."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            store = LocalTemporalArtifactStore(tmp_path / "artifacts")
            service = TemporalArtifactService(
                TemporalArtifactRepository(session),
                store=store,
            )
            payload = b"deterministic checkpoint archive"
            first, first_reused = (
                await service.put_content_addressed_payload_complete(
                    principal="system",
                    payload=payload,
                    content_type="application/vnd.moonmind.worktree-archive",
                    scope="checkpoint_archive",
                )
            )
            blob_path = store.resolve_storage_key(first.storage_key)
            blob_path.write_bytes(corrupt_payload)

            second, second_reused = (
                await service.put_content_addressed_payload_complete(
                    principal="system",
                    payload=payload,
                    content_type="application/vnd.moonmind.worktree-archive",
                    scope="checkpoint_archive",
                )
            )

            assert not first_reused
            assert not second_reused
            assert first.storage_key == second.storage_key
            assert blob_path.read_bytes() == payload

async def test_execution_owner_can_read_linked_artifact_from_other_principal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MM-628: browser reads may use execution ownership, not storage ownership alone."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )
            execution_owner = "user-execution-owner"
            artifact, _upload = await service.create(
                principal="user-uploader",
                content_type="application/octet-stream",
                size_bytes=4,
                redaction_level=TemporalArtifactRedactionLevel.RESTRICTED,
            )
            await service.write_complete(
                artifact_id=artifact.artifact_id,
                principal="user-uploader",
                payload=b"data",
                content_type="application/octet-stream",
            )
            session.add(
                TemporalExecutionCanonicalRecord(
                    namespace="moonmind",
                    workflow_id="wf-mm-628",
                    run_id="run-mm-628",
                    workflow_type=TemporalWorkflowType.USER_WORKFLOW,
                    owner_id=execution_owner,
                    owner_type=TemporalExecutionOwnerType.USER,
                    state=MoonMindWorkflowState.EXECUTING,
                    entry="run",
                    search_attributes={},
                    memo={},
                    artifact_refs=[artifact.artifact_id],
                    parameters={},
                )
            )
            session.add(
                TemporalExecutionCanonicalRecord(
                    namespace="moonmind",
                    workflow_id="wf-mm-628-second",
                    run_id="run-mm-628-second",
                    workflow_type=TemporalWorkflowType.USER_WORKFLOW,
                    owner_id=execution_owner,
                    owner_type=TemporalExecutionOwnerType.USER,
                    state=MoonMindWorkflowState.EXECUTING,
                    entry="run",
                    search_attributes={},
                    memo={},
                    artifact_refs=[artifact.artifact_id],
                    parameters={},
                )
            )
            await session.flush()
            await service.link_artifact(
                artifact_id=artifact.artifact_id,
                principal="service:execution-linker",
                execution_ref=ExecutionRef(
                    namespace="moonmind",
                    workflow_id="wf-mm-628",
                    run_id="run-mm-628",
                    link_type="output.primary",
                ),
            )
            await service.link_artifact(
                artifact_id=artifact.artifact_id,
                principal="service:execution-linker",
                execution_ref=ExecutionRef(
                    namespace="moonmind",
                    workflow_id="wf-mm-628-second",
                    run_id="run-mm-628-second",
                    link_type="input.attachment",
                ),
            )

            linked_artifact, _links, _pinned, policy = await service.get_metadata(
                artifact_id=artifact.artifact_id,
                access=access_for_test(execution_owner),
            )
            _raw_artifact, payload = await service.read(
                artifact_id=artifact.artifact_id,
                access=access_for_test(execution_owner),
            )

            assert linked_artifact.artifact_id == artifact.artifact_id
            assert policy.raw_access_allowed is True
            assert payload == b"data"
            batched_links = await repo.list_links_for_artifacts(
                [artifact.artifact_id]
            )
            assert {link.link_type for link in batched_links} == {
                "output.primary",
                "input.attachment",
            }
            assert await repo.list_links_for_artifacts([]) == []

            with pytest.raises(TemporalArtifactAuthorizationError, match="cannot read"):
                await service.get_metadata(
                    artifact_id=artifact.artifact_id,
                    access=access_for_test("user-no-execution-access"),
                )

async def test_write_integration_result_and_failure_artifacts_assign_link_retention(
    tmp_path: Path,
) -> None:
    """Result/failure helpers should keep payloads compact and link-type scoped."""

    async with temporal_db(tmp_path) as session_maker:
        async with session_maker() as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo,
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )
            execution = ExecutionRef(
                namespace="moonmind",
                workflow_id="wf-2",
                run_id="run-2",
                link_type="output.primary",
            )

            result_ref = await service.write_integration_result_artifact(
                principal="service:integration-result",
                execution=execution,
                integration_name="openclaw",
                correlation_id="corr-2",
                payload={"status": "completed", "url": "https://example.test/task/2"},
            )
            failure_ref = await service.write_integration_failure_artifact(
                principal="service:integration-result",
                execution=execution,
                integration_name="openclaw",
                correlation_id="corr-2",
                external_operation_id="task-2",
                normalized_status="failed",
                provider_status="errored",
                summary="Provider returned 500.",
                diagnostics={"httpStatus": 500},
            )

            result_artifact = await service._repository.get_artifact(
                result_ref.artifact_id
            )
            failure_artifact = await service._repository.get_artifact(
                failure_ref.artifact_id
            )

            assert result_artifact.retention_class.value == "standard"
            assert (
                result_artifact.metadata_json["artifact_kind"] == "integration_result"
            )
            assert (
                failure_artifact.metadata_json["artifact_kind"] == "integration_failure"
            )
            assert failure_artifact.retention_class.value == "standard"
