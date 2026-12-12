"""Bounded storage I/O counters attributed to the work that caused them.

Repeated runs against one large repository spend disk and object-store
operations in several places: workflow save and restore, user reads, repository
cloning and scheduled cleanup. These counters say which of them account for the
observed I/O without a periodic disk scan. Counters are fixed-size (known
callers by known operations), and block I/O is sampled only at the boundaries of
the operation being measured.

Attribution travels in a context variable, so storage calls made through
``asyncio.to_thread`` or a context-copying executor count toward the scope that
issued them.
"""

from __future__ import annotations

import contextvars
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

STORAGE_IO_CALLERS = (
    "workflow_save",
    "workflow_restore",
    "user_read",
    "repo_clone",
    "scheduled_cleanup",
    "unattributed",
)
STORAGE_IO_OPERATIONS = ("GET", "HEAD", "PUT", "LIST", "DELETE")

_CGROUP_IO_STAT = Path("/sys/fs/cgroup/io.stat")
_IO_PRESSURE = Path("/proc/pressure/io")
_PROCESS_IO = Path("/proc/self/io")


@dataclass
class _OperationCounts:
    counts: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(STORAGE_IO_OPERATIONS, 0)
    )
    bytes: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(STORAGE_IO_OPERATIONS, 0)
    )

    def add(self, operation: str, nbytes: int) -> None:
        self.counts[operation] += 1
        self.bytes[operation] += max(0, nbytes)

    def to_dict(self) -> dict[str, dict[str, int]]:
        return {
            operation: {
                "count": self.counts[operation],
                "bytes": self.bytes[operation],
            }
            for operation in STORAGE_IO_OPERATIONS
            if self.counts[operation]
        }


@dataclass
class StorageIoScope:
    """Operations issued inside one ``storage_io_scope`` block."""

    caller: str
    operations: _OperationCounts = field(default_factory=_OperationCounts)
    block_io_before: dict[str, int] | None = None
    block_io_after: dict[str, int] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def _add(self, operation: str, nbytes: int) -> None:
        with self._lock:
            self.operations.add(operation, nbytes)

    def summary(self) -> dict[str, object]:
        with self._lock:
            operations = self.operations.to_dict()
        return {
            "caller": self.caller,
            "operations": operations,
            "blockIo": block_io_delta(self.block_io_before, self.block_io_after),
        }


_SCOPES: contextvars.ContextVar[tuple[StorageIoScope, ...]] = contextvars.ContextVar(
    "moonmind_storage_io_scopes", default=()
)
_TOTALS_LOCK = threading.Lock()
_TOTALS: dict[str, _OperationCounts] = {
    caller: _OperationCounts() for caller in STORAGE_IO_CALLERS
}


def _caller(value: str) -> str:
    return value if value in STORAGE_IO_CALLERS else "unattributed"


@contextmanager
def storage_io_scope(
    caller: str, *, sample_block_io: bool = True
) -> Iterator[StorageIoScope]:
    """Attribute storage operations in this context to ``caller``."""

    scope = StorageIoScope(caller=_caller(caller))
    if sample_block_io:
        scope.block_io_before = read_block_io()
    token = _SCOPES.set((*_SCOPES.get(), scope))
    try:
        yield scope
    finally:
        _SCOPES.reset(token)
        if sample_block_io:
            scope.block_io_after = read_block_io()


def attribute_storage_io(caller: str) -> None:
    """Attribute the rest of this context's operations to ``caller``.

    For request handlers whose response body streams after the handler
    returns; each request runs in its own copied context.
    """

    _SCOPES.set((*_SCOPES.get(), StorageIoScope(caller=_caller(caller))))


def current_storage_io_caller() -> str:
    scopes = _SCOPES.get()
    return scopes[-1].caller if scopes else "unattributed"


def record_storage_operation(operation: str, nbytes: int = 0) -> None:
    """Count one object-store or artifact-store operation."""

    if operation not in STORAGE_IO_OPERATIONS:
        raise ValueError(f"unknown storage operation: {operation}")
    scopes = _SCOPES.get()
    caller = scopes[-1].caller if scopes else "unattributed"
    with _TOTALS_LOCK:
        _TOTALS[caller].add(operation, nbytes)
    for scope in scopes:
        scope._add(operation, nbytes)


def storage_io_totals() -> dict[str, dict[str, dict[str, int]]]:
    """Process-lifetime operations by caller, omitting idle callers."""

    with _TOTALS_LOCK:
        return {
            caller: counts.to_dict()
            for caller, counts in _TOTALS.items()
            if any(counts.counts.values())
        }


def reset_storage_io_totals() -> None:
    with _TOTALS_LOCK:
        for caller in STORAGE_IO_CALLERS:
            _TOTALS[caller] = _OperationCounts()


def read_block_io(
    *,
    cgroup_io_stat: Path = _CGROUP_IO_STAT,
    io_pressure: Path = _IO_PRESSURE,
    process_io: Path = _PROCESS_IO,
) -> dict[str, int] | None:
    """Sample cumulative block I/O for this container and this process.

    Reads three small kernel files; never walks a filesystem. The cgroup
    counters cover every process in the container, including child processes
    such as ``git``, and storage-layer reads served from page cache do not
    appear in them. ``process*`` counters are this process's read and write
    calls and bytes, cached or not. Returns ``None`` when nothing is readable.
    """

    sample: dict[str, int] = {}
    try:
        for line in cgroup_io_stat.read_text(encoding="ascii").splitlines():
            for field_text in line.split()[1:]:
                key, _, value = field_text.partition("=")
                if key in {"rbytes", "wbytes", "rios", "wios"} and value.isdigit():
                    name = {
                        "rbytes": "readBytes",
                        "wbytes": "writeBytes",
                        "rios": "readOps",
                        "wios": "writeOps",
                    }[key]
                    sample[name] = sample.get(name, 0) + int(value)
        sample.setdefault("readBytes", 0)
        sample.setdefault("writeBytes", 0)
        sample.setdefault("readOps", 0)
        sample.setdefault("writeOps", 0)
    except OSError:
        sample = {}
    sample.update(_process_io(process_io) or {})
    if not sample:
        return None
    try:
        for line in io_pressure.read_text(encoding="ascii").splitlines():
            if line.startswith("some "):
                for field_text in line.split()[1:]:
                    key, _, value = field_text.partition("=")
                    if key == "total" and value.isdigit():
                        sample["ioWaitMicros"] = int(value)
    except OSError:
        # Pressure stall information is optional (kernels without PSI or
        # hosts that hide it); the counters above still form a sample.
        pass
    return sample


def _process_io(path: Path) -> dict[str, int] | None:
    try:
        values = dict(
            line.split(":", 1)
            for line in path.read_text(encoding="ascii").splitlines()
            if ":" in line
        )
    except OSError:
        return None
    names = {
        "rchar": "processReadBytes",
        "wchar": "processWriteBytes",
        "syscr": "processReadCalls",
        "syscw": "processWriteCalls",
    }
    sample = {
        name: int(values[key].strip())
        for key, name in names.items()
        if key in values and values[key].strip().isdigit()
    }
    return sample or None


def block_io_delta(
    before: Mapping[str, int] | None, after: Mapping[str, int] | None
) -> dict[str, int] | None:
    if before is None or after is None:
        return None
    return {
        key: max(0, after[key] - before[key])
        for key in after
        if key in before
    }


__all__ = [
    "STORAGE_IO_CALLERS",
    "STORAGE_IO_OPERATIONS",
    "StorageIoScope",
    "attribute_storage_io",
    "block_io_delta",
    "current_storage_io_caller",
    "read_block_io",
    "record_storage_operation",
    "reset_storage_io_totals",
    "storage_io_scope",
    "storage_io_totals",
]
