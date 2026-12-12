import pytest

from moonmind.schemas.saved_work_models import SAVED_WORK_FORMAT_SIZE_LIMITS
from moonmind.workflows.temporal.runtime.workspace_archive import (
    build_workspace_archive,
)


def test_archive_excludes_credentials_and_is_deterministic(tmp_path):
    (tmp_path / ".env").write_text("PASSWORD=do-not-export")
    (tmp_path / "source.py").write_text("print('hello')\n")
    first, entries = build_workspace_archive(tmp_path)
    (tmp_path / "source.py").touch()
    second, _ = build_workspace_archive(tmp_path)
    assert first == second
    assert [entry["path"] for entry in entries] == ["source.py"]


def test_archive_blocks_credential_bytes_before_returning_an_export(tmp_path):
    (tmp_path / "source.py").write_text("ghp_" + "a" * 35)
    with pytest.raises(ValueError, match="secret scanning"):
        build_workspace_archive(tmp_path)


def test_archive_enforces_limits_and_detects_mutation(tmp_path, monkeypatch):
    import tarfile

    source = tmp_path / "file.txt"
    source.write_text("original")
    monkeypatch.setitem(SAVED_WORK_FORMAT_SIZE_LIMITS, "max_file_bytes", 2)
    with pytest.raises(ValueError, match="limits"):
        build_workspace_archive(tmp_path)
    monkeypatch.setitem(SAVED_WORK_FORMAT_SIZE_LIMITS, "max_file_bytes", 100)
    real_add = tarfile.TarFile.addfile

    def mutate(archive, *args, **kwargs):
        real_add(archive, *args, **kwargs)
        source.write_text("changed while reading")

    monkeypatch.setattr(tarfile.TarFile, "addfile", mutate)
    with pytest.raises(ValueError, match="changed during"):
        build_workspace_archive(tmp_path)


def test_large_repository_snapshot_round_trips_with_default_budget(
    tmp_path, monkeypatch
):
    from moonmind.publish.saved_work_source import _extract_snapshot

    # Exercise the measured 1.2 GB repository shape at 1/1024 scale, keeping
    # ordinary CI cheap while deriving both bounds from the deployed defaults.
    for key in ("max_file_bytes", "max_total_bytes"):
        monkeypatch.setitem(
            SAVED_WORK_FORMAT_SIZE_LIMITS,
            key,
            SAVED_WORK_FORMAT_SIZE_LIMITS[key] // 1024,
        )
    source = tmp_path / "source"
    source.mkdir()
    payload = b"repository content\n" * (96 * 1024 // 19)
    for index in range(12):
        (source / f"asset-{index}.txt").write_bytes(payload)

    archive, entries = build_workspace_archive(source, high_security_mode=False)
    restored = tmp_path / "restored"
    restored.mkdir()
    restored_entries = _extract_snapshot(archive, restored)

    assert len(entries) == len(restored_entries) == 12
    assert all((restored / entry["path"]).read_bytes() == payload for entry in entries)


def test_archive_reports_total_byte_limit_and_keeps_source(tmp_path, monkeypatch):
    monkeypatch.setitem(SAVED_WORK_FORMAT_SIZE_LIMITS, "max_total_bytes", 10)
    (tmp_path / "one").write_bytes(b"a" * 6)
    (tmp_path / "two").write_bytes(b"b" * 6)

    with pytest.raises(ValueError, match=r"total bytes 12 > 10"):
        build_workspace_archive(tmp_path, high_security_mode=False)

    assert (tmp_path / "one").read_bytes() == b"a" * 6
    assert (tmp_path / "two").read_bytes() == b"b" * 6


def count_archive_io(monkeypatch, source=None):
    """Count logical bytes at the temporary file and selected source boundaries."""
    import tempfile
    from collections import Counter
    from pathlib import Path

    counts = Counter()
    original = tempfile.TemporaryFile

    def count_reads(file, key):
        read = file.read

        def counted_read(*args):
            data = read(*args)
            counts[key] += len(data)
            return data

        file.read = counted_read

    if source is not None:
        open_path = Path.open

        def counted_open(path, *args, **kwargs):
            file = open_path(path, *args, **kwargs)
            if path == source and file.readable():
                count_reads(file, "sourceRead")
            return file

        monkeypatch.setattr(Path, "open", counted_open)

    def temporary_file(*args, **kwargs):
        file = original(*args, **kwargs)
        count_reads(file, "read")
        write = file.write

        def counted_write(data):
            size = write(data)
            counts["written"] += size
            return size

        file.write = counted_write
        return file

    monkeypatch.setattr(tempfile, "TemporaryFile", temporary_file)
    return counts


@pytest.mark.parametrize("scan", [False, True])
def test_archive_only_spools_compressed_bytes(tmp_path, monkeypatch, scan):
    import gzip
    import tracemalloc

    counts = count_archive_io(monkeypatch)
    data = b"ordinary text\n" * 700_000
    (tmp_path / "text").write_bytes(data)
    tracemalloc.start()
    try:
        archive, _ = build_workspace_archive(tmp_path, high_security_mode=scan)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < len(data)
    assert data in gzip.decompress(archive)
    assert counts["written"] <= len(archive)
    assert counts["read"] <= len(archive)


def test_archive_rejects_split_secret_before_export(tmp_path, monkeypatch):
    import gzip

    # A regular file begins just after its 512-byte tar header.
    monkeypatch.setitem(SAVED_WORK_FORMAT_SIZE_LIMITS, "max_spool_chunk_bytes", 65536)
    data = b" " * (65536 - 512 - 2) + b"ghp_" + b"a" * 35
    source = tmp_path / "text"
    source.write_bytes(data)
    with pytest.raises(ValueError, match="secret scanning"):
        build_workspace_archive(tmp_path)
    archive, _ = build_workspace_archive(tmp_path, high_security_mode=False)
    assert gzip.decompress(archive)[65534:65538] == b"ghp_"
    assert source.read_bytes() == data


@pytest.mark.asyncio
async def test_managed_capture_streams_the_same_archive(tmp_path, monkeypatch):
    import hashlib
    from types import SimpleNamespace

    from moonmind.workflows.temporal.activity_runtime import (
        TemporalAgentRuntimeActivities,
    )

    source = tmp_path / "file"
    source.write_bytes(b"captured\n" * 100_000)
    expected, _ = build_workspace_archive(tmp_path)
    counts = count_archive_io(monkeypatch)
    payload, digest, scan = await TemporalAgentRuntimeActivities(
        workspace_root=tmp_path
    )._build_managed_checkpoint_archive(
        tmp_path,
        [SimpleNamespace(path="file", type="file")],
        SimpleNamespace(max_total_bytes=source.stat().st_size),
        True,
    )
    assert payload == expected
    assert digest == "sha256:" + hashlib.sha256(payload).hexdigest()
    assert scan["disposition"] == "clean"
    assert counts["written"] <= len(payload)
    assert counts["read"] <= len(payload)


def test_stream_rejects_escape_count_and_compressed_size(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "escape").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="escapes workspace"):
        build_workspace_archive(root)
    (root / "escape").unlink()
    (root / "a").write_bytes(b"1")
    (root / "b").write_bytes(b"2")
    monkeypatch.setitem(SAVED_WORK_FORMAT_SIZE_LIMITS, "max_file_count", 1)
    with pytest.raises(ValueError, match="file count"):
        build_workspace_archive(root)
    monkeypatch.setitem(SAVED_WORK_FORMAT_SIZE_LIMITS, "max_total_bytes", 1)
    with pytest.raises(ValueError, match="compressed bytes"):
        build_workspace_archive(root, members={"a"})
