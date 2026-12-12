"""Storage I/O counters by caller and operation (MoonLadderStudios/MoonMind#5656).

Repeated-repository workloads need to say which work (save, restore, user
reads, cloning, scheduled cleanup) accounts for object-store and block I/O
without a periodic disk scan.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.db.models import Base
from moonmind.workflows.temporal import artifacts as artifact_module
from moonmind.workflows.temporal.artifacts import (
    LocalTemporalArtifactStore,
    S3TemporalArtifactStore,
    TemporalArtifactRepository,
    TemporalArtifactService,
)
from moonmind.workflows.temporal.storage_io import (
    read_block_io,
    record_storage_operation,
    reset_storage_io_totals,
    storage_io_scope,
    storage_io_totals,
)
from tests.artifact_access import access_for_test


@pytest.fixture(autouse=True)
def _fresh_totals():
    reset_storage_io_totals()
    yield
    reset_storage_io_totals()


@asynccontextmanager
async def _db(tmp_path: Path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/storage_io.db", future=True
    )
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield maker
    finally:
        await engine.dispose()


class _MemoryS3:
    """Enough of an S3 client to observe which requests the adapter makes."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str | None]] = {}
        self.requests: list[str] = []
        self.by_key = defaultdict(Counter)
        self.checksums = True

    def head_bucket(self, **kwargs):
        self.requests.append("head_bucket")

    def put_object(self, *, Bucket, Key, Body, ContentType=None, ChecksumAlgorithm=None):
        self.requests.append("put_object")
        self.by_key[Key]["PUT"] += 1
        checksum = (
            base64.b64encode(hashlib.sha256(Body).digest()).decode()
            if ChecksumAlgorithm == "SHA256"
            else None
        )
        self.objects[Key] = (bytes(Body), checksum)

    def head_object(self, *, Bucket, Key, ChecksumMode=None):
        self.requests.append("head_object")
        self.by_key[Key]["HEAD"] += 1
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        body, checksum = self.objects[Key]
        response = {"ContentLength": len(body)}
        if self.checksums and ChecksumMode == "ENABLED" and checksum:
            response["ChecksumSHA256"] = checksum
        return response

    def get_object(self, *, Bucket, Key):
        self.requests.append("get_object")
        self.by_key[Key]["GET"] += 1
        body = self.objects[Key][0]
        counts = self.by_key[Key]

        class _Body:
            def read(self):
                counts["read"] += len(body)
                return body

            def iter_chunks(self, size):
                for offset in range(0, len(body), size):
                    chunk = body[offset : offset + size]
                    counts["read"] += len(chunk)
                    yield chunk

            def close(self):
                pass

        return {"Body": _Body()}

    def delete_object(self, *, Bucket, Key):
        self.requests.append("delete_object")
        self.objects.pop(Key, None)

    def list_objects_v2(self, **kwargs):
        self.requests.append("list_objects_v2")
        return {"Contents": []}


def _s3_store(monkeypatch: pytest.MonkeyPatch) -> tuple[S3TemporalArtifactStore, _MemoryS3]:
    client = _MemoryS3()
    monkeypatch.setattr(artifact_module.boto3, "client", lambda **kwargs: client)
    store = S3TemporalArtifactStore(
        endpoint_url="http://synthetic.invalid",
        bucket="fixture",
        access_key_id="fixture",
        secret_access_key="fixture",
        region_name="us-east-1",
        use_ssl=False,
    )
    return store, client


def test_scope_attributes_operations_to_its_caller_including_worker_threads() -> None:
    async def _exercise() -> dict[str, object]:
        with storage_io_scope("workflow_save", sample_block_io=False) as scope:
            record_storage_operation("PUT", 10)
            await asyncio.to_thread(record_storage_operation, "HEAD")
            with storage_io_scope("workflow_restore", sample_block_io=False) as inner:
                record_storage_operation("GET", 7)
        assert inner.summary()["operations"] == {"GET": {"count": 1, "bytes": 7}}
        return scope.summary()

    summary = asyncio.run(_exercise())
    record_storage_operation("LIST")

    # The outer scope sees everything issued inside it, nested work included.
    assert summary["caller"] == "workflow_save"
    assert summary["operations"] == {
        "GET": {"count": 1, "bytes": 7},
        "HEAD": {"count": 1, "bytes": 0},
        "PUT": {"count": 1, "bytes": 10},
    }
    # Process totals attribute each operation to the innermost caller only.
    assert storage_io_totals() == {
        "workflow_save": {
            "HEAD": {"count": 1, "bytes": 0},
            "PUT": {"count": 1, "bytes": 10},
        },
        "workflow_restore": {"GET": {"count": 1, "bytes": 7}},
        "unattributed": {"LIST": {"count": 1, "bytes": 0}},
    }


def test_unknown_callers_and_operations_stay_bounded() -> None:
    with storage_io_scope("anything-else", sample_block_io=False) as scope:
        record_storage_operation("DELETE")
    assert scope.caller == "unattributed"
    with pytest.raises(ValueError):
        record_storage_operation("POST")


def test_block_io_reads_cgroup_counters_and_io_pressure(tmp_path: Path) -> None:
    io_stat = tmp_path / "io.stat"
    io_stat.write_text(
        "8:0 rbytes=4096 wbytes=8192 rios=2 wios=3 dbytes=0 dios=0\n"
        "8:16 rbytes=100 wbytes=0 rios=1 wios=0 dbytes=0 dios=0\n",
        encoding="ascii",
    )
    pressure = tmp_path / "io"
    pressure.write_text(
        "some avg10=0.00 avg60=0.00 avg300=0.00 total=1234\n"
        "full avg10=0.00 avg60=0.00 avg300=0.00 total=99\n",
        encoding="ascii",
    )

    sample = read_block_io(
        cgroup_io_stat=io_stat, io_pressure=pressure, process_io=tmp_path / "none"
    )

    assert sample == {
        "readBytes": 4196,
        "writeBytes": 8192,
        "readOps": 3,
        "writeOps": 3,
        "ioWaitMicros": 1234,
    }


def test_block_io_includes_process_read_and_write_calls(tmp_path: Path) -> None:
    """Page-cache hits never reach the block counters; process calls do."""

    process_io = tmp_path / "io"
    process_io.write_text(
        "rchar: 1\nwchar: 2\nsyscr: 3\nsyscw: 4\nread_bytes: 5\nwrite_bytes: 6\n",
        encoding="ascii",
    )
    missing = tmp_path / "missing"

    assert read_block_io(
        cgroup_io_stat=missing, io_pressure=missing, process_io=process_io
    ) == {
        "processReadBytes": 1,
        "processWriteBytes": 2,
        "processReadCalls": 3,
        "processWriteCalls": 4,
    }
    assert (
        read_block_io(cgroup_io_stat=missing, io_pressure=missing, process_io=missing)
        is None
    )


def test_local_store_counts_operations(tmp_path: Path) -> None:
    store = LocalTemporalArtifactStore(tmp_path / "artifacts")
    with storage_io_scope("scheduled_cleanup", sample_block_io=False) as scope:
        store.write_bytes("ns/key", b"payload", content_type=None)
        assert store.read_bytes("ns/key") == b"payload"
        assert b"".join(store.read_chunks("ns/key", chunk_size=3)) == b"payload"
        assert store.object_exists("ns/key")
        store.pending_write_keys(limit=1)
        store.delete("ns/key")

    assert scope.summary()["operations"] == {
        "GET": {"count": 2, "bytes": 14},
        "HEAD": {"count": 1, "bytes": 0},
        "PUT": {"count": 1, "bytes": 7},
        "LIST": {"count": 1, "bytes": 0},
        "DELETE": {"count": 1, "bytes": 0},
    }


def test_s3_store_counts_each_request_by_caller(monkeypatch) -> None:
    store, _client = _s3_store(monkeypatch)
    with storage_io_scope("workflow_save", sample_block_io=False):
        store.write_bytes("ns/key", b"payload", content_type="text/plain")
    with storage_io_scope("user_read", sample_block_io=False):
        assert store.read_bytes("ns/key") == b"payload"
        assert store.object_exists("ns/key")
    with storage_io_scope("scheduled_cleanup", sample_block_io=False):
        store.pending_write_keys(limit=5)
        store.delete("ns/key")

    totals = storage_io_totals()
    assert totals["workflow_save"] == {"PUT": {"count": 1, "bytes": 7}}
    assert totals["user_read"] == {
        "GET": {"count": 1, "bytes": 7},
        "HEAD": {"count": 1, "bytes": 0},
    }
    assert totals["scheduled_cleanup"] == {
        "LIST": {"count": 1, "bytes": 0},
        "DELETE": {"count": 1, "bytes": 0},
    }


def test_s3_object_identity_uses_the_stored_checksum_instead_of_a_full_read(
    monkeypatch,
) -> None:
    """The server records each object's SHA-256, so a HEAD proves identity.

    Corrupt same-size bytes still fail, and an object written without a
    SHA-256 checksum keeps the full-read verification.
    """

    store, client = _s3_store(monkeypatch)
    payload = b"deterministic checkpoint archive"
    digest = hashlib.sha256(payload).hexdigest()
    store.write_bytes("ns/key", payload, content_type=None)
    client.requests.clear()

    assert store.object_matches("ns/key", sha256=digest, size_bytes=len(payload))
    assert client.requests == ["head_object"]

    store.write_bytes("ns/key", b"deterministic checkpoint archivf", content_type=None)
    client.requests.clear()
    assert not store.object_matches("ns/key", sha256=digest, size_bytes=len(payload))
    assert client.requests == ["head_object"]

    client.objects["ns/key"] = (payload, None)
    client.requests.clear()
    assert store.object_matches("ns/key", sha256=digest, size_bytes=len(payload))
    assert client.requests == ["head_object", "get_object"]


@pytest.mark.asyncio
async def test_service_reads_count_toward_the_issuing_scope(tmp_path: Path) -> None:
    """Executor-run storage calls inherit the caller of the awaiting task."""

    async with _db(tmp_path) as maker:
        async with maker() as session:
            service = TemporalArtifactService(
                TemporalArtifactRepository(session),
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )
            artifact, _upload = await service.create(
                principal="owner", content_type="text/plain"
            )
            with storage_io_scope("workflow_save", sample_block_io=False) as save:
                await service.write_complete(
                    artifact_id=artifact.artifact_id,
                    principal="owner",
                    payload=b"retained",
                )
            with storage_io_scope("workflow_restore", sample_block_io=False) as restore:
                _metadata, data = await service.read(
                    artifact_id=artifact.artifact_id, access=access_for_test("owner")
                )

    assert data == b"retained"
    assert save.summary()["operations"]["PUT"] == {"count": 1, "bytes": 8}
    assert restore.summary()["operations"]["GET"]["bytes"] == 8


def test_local_store_proves_unchanged_bytes_without_rereading_them(
    tmp_path: Path,
) -> None:
    """A digest the store wrote or read stays proof until the file changes.

    Any write to the file changes its ctime (which userspace cannot reset),
    so corrupt same-size bytes are still read and rejected.
    """

    store = LocalTemporalArtifactStore(tmp_path / "artifacts")
    payload = b"deterministic checkpoint archive"
    digest = hashlib.sha256(payload).hexdigest()
    store.write_bytes("ns/blob", payload, content_type=None)

    with storage_io_scope("workflow_save", sample_block_io=False) as written:
        assert store.object_matches("ns/blob", sha256=digest, size_bytes=len(payload))
    assert "GET" not in written.summary()["operations"]

    store.resolve_storage_key("ns/blob").write_bytes(b"deterministic checkpoint archivf")
    with storage_io_scope("workflow_save", sample_block_io=False) as corrupted:
        assert not store.object_matches(
            "ns/blob", sha256=digest, size_bytes=len(payload)
        )
    assert corrupted.summary()["operations"]["GET"]["count"] == 1

    store.resolve_storage_key("ns/blob").write_bytes(payload)
    assert store.object_matches("ns/blob", sha256=digest, size_bytes=len(payload))
    with storage_io_scope("workflow_save", sample_block_io=False) as verified:
        assert store.object_matches("ns/blob", sha256=digest, size_bytes=len(payload))
    assert "GET" not in verified.summary()["operations"]
