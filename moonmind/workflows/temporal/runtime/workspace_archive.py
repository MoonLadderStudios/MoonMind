"""Bounded, deterministic workspace exports at the filesystem boundary."""

from __future__ import annotations

import gzip
import hashlib
import os
import stat
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from moonmind.schemas.saved_work_models import (
    SAVED_WORK_FORMAT_SIZE_LIMITS,
    SavedWorkExportScanner,
    saved_work_path_exclusion,
)


@contextmanager
def write_workspace_tar(
    compressed: BinaryIO, *, high_security_mode: bool
) -> Iterator[tuple[tarfile.TarFile, SavedWorkExportScanner]]:
    """Scan exactly the tar bytes going to gzip, including headers and padding."""
    scanner = SavedWorkExportScanner(
        location="checkpoint.archive.tar", high_security_mode=high_security_mode
    )
    with gzip.GzipFile(fileobj=compressed, mode="wb", mtime=0) as output:

        class Sink:
            def write(self, chunk: bytes) -> int:
                scanner.update(chunk)
                return output.write(chunk)

        # Group small tar writes so overlap is a fraction of each scan window.
        with tarfile.open(
            fileobj=Sink(),
            mode="w|",
            bufsize=min(
                SAVED_WORK_FORMAT_SIZE_LIMITS["max_spool_chunk_bytes"], 256 * 1024
            ),
            format=tarfile.PAX_FORMAT,
        ) as archive:
            yield archive, scanner


def build_workspace_archive(
    workspace: Path,
    *,
    members: set[str] | None = None,
    high_security_mode: bool = True,
    excluded_paths: set[str] | None = None,
):
    """Enforce export bounds and exclusions, with explicitly selected scanning."""
    limits = SAVED_WORK_FORMAT_SIZE_LIMITS
    entries = []
    fingerprints = {}
    total = 0
    paths = (
        workspace.rglob("*")
        if members is None
        else (workspace / name for name in members)
    )
    with tempfile.TemporaryFile() as compressed:
        with write_workspace_tar(compressed, high_security_mode=high_security_mode) as (
            archive,
            scanner,
        ):
            for path in sorted(paths):
                relative = path.relative_to(workspace).as_posix()
                if saved_work_path_exclusion(relative) or relative in (
                    excluded_paths or ()
                ):
                    continue
                if not path.exists() and not path.is_symlink():
                    continue
                if not path.resolve().is_relative_to(workspace):
                    raise ValueError("workspace archive member escapes workspace")
                before = path.lstat()
                if stat.S_ISDIR(before.st_mode):
                    continue
                if not (stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode)):
                    raise ValueError("workspace archive has unsupported file type")
                total += before.st_size
                for dimension, observed, limit in (
                    ("file bytes", before.st_size, limits["max_file_bytes"]),
                    ("total bytes", total, limits["max_total_bytes"]),
                    ("file count", len(entries) + 1, limits["max_file_count"]),
                ):
                    if observed > limit:
                        raise ValueError(
                            "workspace archive exceeds saved-work limits: "
                            f"{dimension} {observed} > {limit}"
                        )
                fingerprints[path] = (
                    before.st_ino,
                    before.st_size,
                    before.st_mtime_ns,
                    before.st_mode,
                )
                info = archive.gettarinfo(str(path), arcname=relative)
                info.uid = info.gid = info.mtime = 0
                info.uname = info.gname = ""
                entry = {
                    "path": relative,
                    "mode": format(stat.S_IMODE(before.st_mode), "04o"),
                }
                if stat.S_ISLNK(before.st_mode):
                    archive.addfile(info)
                    entry.update(type="symlink", target=os.readlink(path))
                else:
                    digest = hashlib.sha256()

                    class Reader:
                        def read(self, size=-1):
                            data = source.read(size)
                            digest.update(data)
                            return data

                    with path.open("rb") as source:
                        archive.addfile(info, Reader())
                    entry.update(
                        type="file",
                        digest="sha256:" + digest.hexdigest(),
                        bytes=info.size,
                    )
                entries.append(entry)
        for path, expected in fingerprints.items():
            after = path.lstat()
            if (
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                after.st_mode,
            ) != expected:
                raise ValueError("workspace changed during archive capture")
        if scanner.result(export_digest="pending")["disposition"] == "blocked":
            raise ValueError("workspace archive failed export secret scanning")
        if compressed.tell() > limits["max_total_bytes"]:
            raise ValueError(
                "workspace archive exceeds saved-work limits: "
                f"compressed bytes {compressed.tell()} > {limits['max_total_bytes']}"
            )
        compressed.seek(0)
        return compressed.read(), entries
