"""Host-local borrow during authenticated clone, never an attachment to an agent.

A reference is a service-created, private bare repository. A shared lease only
covers the temporary clone; Git dissociates and verifies connectivity before
the checkout is returned. Exclusive leases own publication and eviction.
"""
from __future__ import annotations

import fcntl
import logging
import os
import re
import shutil
import stat
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from moonmind.utils.workspace_paths import GIT_REFERENCE_DIRECTORY

REFERENCE_DIRECTORY = GIT_REFERENCE_DIRECTORY
_MAX_GENERATIONS = 32
_MAX_FILES = 4096
_LOGGER = logging.getLogger(__name__)
_SCOPE = re.compile(r"[0-9a-f]{64}")
_MAX_BYTES = 4 * 1024**3
_IDLE_SECONDS = 24 * 3600
_MAX_GENERATION_AGE_SECONDS = 48 * 3600


def valid_scope(scope: str) -> bool:
    return bool(_SCOPE.fullmatch(scope))


def _check_directory(path: Path) -> None:
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise ValueError("reference cache directory is not private")


def _tree_bytes(path: Path) -> int:
    """Reject foreign links/devices instead of traversing their targets."""
    if path.is_symlink() or not path.is_dir():
        raise ValueError("invalid reference tree")
    size = 0
    entries = 0
    def fail(error):
        raise error

    for root, dirs, files in os.walk(path, followlinks=False, onerror=fail):
        for name in dirs + files:
            entries += 1
            if entries > _MAX_FILES:
                raise ValueError("reference tree exceeds entry limit")
            info = (Path(root) / name).lstat()
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("invalid reference object")
            size += info.st_size
    return size


def _validate_reference(path: Path) -> int:
    _check_directory(path)
    size = _tree_bytes(path)
    if not (path / "HEAD").is_file() or not (path / "objects").is_dir():
        raise ValueError("incomplete reference")
    for relative in ("objects/info/alternates", "objects/info/http-alternates",
                     "commondir", "shallow"):
        if (path / relative).exists():
            raise ValueError("external reference authority")
    return size


def _expired(path: Path, now: float) -> bool:
    # HEAD is never modified after seed publication; unlike the directory
    # mtime it therefore bounds generation age even under continuous use.
    return (
        now - path.stat().st_mtime > _IDLE_SECONDS
        or now - (path / "HEAD").stat().st_mtime > _MAX_GENERATION_AGE_SECONDS
    )


class GitReferenceCache:
    def __init__(self, volume_root: Path):
        self.root = volume_root / REFERENCE_DIRECTORY

    @contextmanager
    def _lock(self, *, exclusive: bool) -> Iterator[bool]:
        """Do not queue agent work behind cache maintenance or another clone."""
        fd = None
        locked = False
        try:
            self.root.mkdir(mode=0o700, exist_ok=True)
            _check_directory(self.root)
            fd = os.open(self.root / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("invalid cache lock")
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            locked = True
        except (OSError, ValueError):
            # Unavailable, contended or unsafe storage is a private-clone
            # fallback; never grant a lease without acquiring the lock.
            locked = False
        try:
            yield locked
        finally:
            if fd is not None:
                os.close(fd)

    @contextmanager
    def borrow(self, scope: str) -> Iterator[bool]:
        with self._lock(exclusive=False) as locked:
            available = False
            if locked and valid_scope(scope):
                path = self.root / scope
                try:
                    size = _validate_reference(path)
                    available = not _expired(path, time.time())
                    if available:
                        os.utime(path, None, follow_symlinks=False)
                        _LOGGER.info("Workspace reference borrowed: pinned_logical_bytes=%s", size)
                except (OSError, ValueError):
                    # An incomplete validation or failed lease-touch cannot
                    # lend a reference. The caller falls back to a private clone.
                    available = False
            yield available

    def _prune(self, *, incoming: int) -> int:
        entries = []
        now = time.time()
        for path in self.root.iterdir():
            if not valid_scope(path.name):
                continue
            try:
                size = _validate_reference(path)
            except (OSError, ValueError):
                # Never traverse a corrupt or externally referenced tree.
                # Do not add capacity around ambiguous existing storage.
                raise ValueError("reference cache generation is invalid")
            mtime = path.stat().st_mtime
            if _expired(path, now):
                shutil.rmtree(path)
                _LOGGER.info("Workspace reference expired: logical_bytes=%s", size)
            else:
                entries.append((mtime, path, size))
        total = sum(item[2] for item in entries)
        remaining = len(entries)
        for _, path, size in sorted(entries):
            if total + incoming <= _MAX_BYTES and remaining + bool(incoming) <= _MAX_GENERATIONS:
                break
            shutil.rmtree(path)
            _LOGGER.info("Workspace reference capacity eviction: logical_bytes=%s", size)
            remaining -= 1
            total -= size
        return total

    @contextmanager
    def seed_reservation(self, scope: str, checkout: Path) -> Iterator[bool]:
        """Reserve capacity before the daemon creates an unpublished seed."""
        with self._lock(exclusive=True) as locked:
            reserved = False
            if locked and valid_scope(scope):
                try:
                    incoming = _tree_bytes(checkout / ".git")
                    if 0 < incoming <= _MAX_BYTES:
                        # Evict stale generations even when the same key exists.
                        self._prune(incoming=0)
                        if not (self.root / scope).exists() and not (self.root / scope).is_symlink():
                            total = self._prune(incoming=incoming)
                            reserved = total + incoming <= _MAX_BYTES
                except (OSError, ValueError):
                    # No seed may be created if capacity or tree safety
                    # could not be established under the exclusive lease.
                    reserved = False
            yield reserved

    def publish_seed(self, *, scope: str, staging: Path) -> int:
        """Caller must own the exclusive reservation; no borrowed objects survive."""
        if not valid_scope(scope):
            raise ValueError("invalid reference scope")
        size = _validate_reference(staging)
        if size <= 0 or size > _MAX_BYTES:
            raise ValueError("reference seed exceeds capacity")
        total = self._prune(incoming=size)
        destination = self.root / scope
        if total + size > _MAX_BYTES or destination.exists() or destination.is_symlink():
            raise ValueError("reference seed cannot be published")
        # Both reside in the same trusted workspace volume.
        os.rename(staging, destination)
        return size

    def discard(self, scope: str) -> None:
        """Best effort quarantine of a failed cache; never follows symlinks."""
        if not valid_scope(scope):
            return
        with self._lock(exclusive=True) as locked:
            path = self.root / scope
            if locked:
                try:
                    _check_directory(path)
                    _tree_bytes(path)
                    shutil.rmtree(path)
                except (OSError, ValueError):
                    # Best effort: leave an unsafe or unremovable generation
                    # in place, rather than risk deleting an external path.
                    return

    def prune_idle(self, *, max_entries: int, max_bytes: int | None) -> tuple[int, int]:
        """Evict old generations only under the exclusive cache lease."""
        count = size = 0
        if not self.root.exists():
            return count, size
        with self._lock(exclusive=True) as locked:
            if not locked:
                return count, size
            now = time.time()
            try:
                for path in sorted(self.root.iterdir()):
                    if count >= max_entries:
                        break
                    if not valid_scope(path.name):
                        continue
                    try:
                        entry = _validate_reference(path)
                    except (OSError, ValueError):
                        continue
                    if not _expired(path, now):
                        continue
                    if max_bytes is not None and size+entry > max_bytes:
                        continue
                    shutil.rmtree(path)
                    count += 1
                    size += entry
            except OSError:
                # A concurrent filesystem fault stops this sweep. Only
                # successfully removed entries contribute to its receipt.
                return count, size
        return count, size
