"""One small local operation record per deployment operation (REQ-04).

The record distinguishes desired state (what the operator requested) from
installed state (what the controller confirmed), records selected concrete
images once, keeps every attempt error so later noise cannot erase the first
one, and is written atomically so interruption leaves a recoverable record
instead of a truncated sole copy.

Automatic attempts are bounded by ``MAX_AUTO_ATTEMPTS``. Exhaustion is not a
permanent ban: an explicit ``begin_retry`` starts a fresh bounded attempt
group with prior diagnostics retained. Reporting or cleanup failures are
recorded alongside the result and can never erase a confirmed installation
or hide failed mandatory verification.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

MAX_AUTO_ATTEMPTS = 3
MAX_ATTEMPT_GROUPS = 5
MAX_ATTEMPT_SUMMARY_CHARS = 600

OPEN_STATUSES = ("pending", "staged", "applying")
TERMINAL_STATUSES = ("succeeded", "partially_verified", "failed", "superseded")

# Operation ids originate from caller-supplied URL paths, so they are treated
# as untrusted input: only a bounded safe alphabet may reach the filesystem.
# Generated ids are UUID hex with dashes, which this pattern accepts.
_SAFE_OPERATION_ID_RE = None


def _safe_operation_id_pattern():
    global _SAFE_OPERATION_ID_RE
    if _SAFE_OPERATION_ID_RE is None:
        import re

        _SAFE_OPERATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    return _SAFE_OPERATION_ID_RE


def check_operation_id(operation_id: str) -> str:
    """Validate a caller-supplied operation id before any filesystem use."""
    if not isinstance(operation_id, str) or not _safe_operation_id_pattern().match(
        operation_id
    ):
        raise ValueError(f"Refusing unsafe operation id: {operation_id!r}")
    return operation_id


def _utc_now() -> str:
    # Millisecond resolution keeps rapid successive operations (restart
    # recovery, double-submit) distinctly ordered; second resolution ties
    # and makes "newest open" selection nondeterministic.
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=path.name + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def error_summary(attempts: list) -> str:
    if not attempts:
        return ""
    first = attempts[0]
    last = attempts[-1]
    summary = f"attempt {first.get('attempt')}: {_error_cause(first.get('error'))}"
    if len(attempts) > 1:
        summary += f" (latest attempt {last.get('attempt')}: {_error_cause(last.get('error'))})"
    return summary


def _error_cause(error: Any) -> str:
    """Keep the final diagnostic ahead of verbose Compose progress."""
    lines = [line.strip() for line in str(error or "").splitlines() if line.strip()]
    cause = " ".join((lines[-1] if lines else "unknown failure").split())
    # Release helpers already lead with the final cause plus phase/exit context.
    # Keep that useful context when it fits, without retaining progress output.
    if len(lines) > 1:
        lead = " ".join(lines[0].split())
        if cause in lead and len(lead) <= MAX_ATTEMPT_SUMMARY_CHARS:
            return lead
    if len(cause) > MAX_ATTEMPT_SUMMARY_CHARS:
        return "..." + cause[-(MAX_ATTEMPT_SUMMARY_CHARS - 3) :]
    return cause


def _read_operation(path: Path) -> dict:
    operation = json.loads(path.read_text(encoding="utf-8"))
    # Older controllers persisted entire command tails as summaries. Derive
    # the projection on read so their causes become visible without rewriting
    # the original record or discarding any attempt diagnostics.
    if operation.get("attempts"):
        operation["errorSummary"] = error_summary(operation["attempts"])
    return operation


class OperationStore:
    """Crash-safe JSON store for controller operation records."""

    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self.operations_dir = self.state_dir / "operations"

    def _locate(self, operation_id: str) -> Path:
        """Return the record file for a caller-supplied id, or raise KeyError.

        The id is validated against the safe alphabet first, then resolved
        strictly by enumerating the operations directory and matching the
        filename. No caller-controlled string ever reaches path
        construction, so a path escape is structurally impossible.
        """
        filename = check_operation_id(operation_id) + ".json"
        if self.operations_dir.is_dir():
            for candidate in sorted(self.operations_dir.iterdir()):
                if candidate.is_file() and candidate.name == filename:
                    return candidate
        raise KeyError(f"Unknown operation: {operation_id}")

    def record_mtime_ns(self, operation_id: str) -> int:
        """Filesystem mtime of one record (creation-order tie-break).

        Rapid successive submissions can share a timestamp quantum; the
        record file's nanosecond mtime orders them deterministically where
        ``createdAt`` ties. Missing/unreadable records sort first (0).
        """
        try:
            return self._locate(operation_id).stat().st_mtime_ns
        except (OSError, KeyError, ValueError):
            return 0

    def _save(self, path: Path, operation: dict) -> dict:
        operation["updatedAt"] = _utc_now()
        _atomic_write_json(path, operation)
        return operation

    def _write(self, operation: dict) -> dict:
        # Writes always target the located record, never a caller-built path.
        return self._save(self._locate(operation["operationId"]), operation)

    def begin(
        self,
        *,
        stack: str,
        desired_image: str,
        source_revision: str,
        reason: str = "",
        target: Mapping[str, Any] | None = None,
        operation_id: str | None = None,
    ) -> dict:
        """Start an operation, reattaching to an open one for the same target.

        A lost acknowledgment must not fork a duplicate writer: a caller that
        supplies its own ``operation_id`` reattaches to that record whatever
        its status, so resubmitting after a timeout observes the original
        operation instead of starting another. When an unfinished operation
        already targets the same image, the caller reattaches to it instead
        of launching a competing apply. A completed operation answers only
        its own identity: any other request is new work, because a tag such
        as ``latest`` names whatever the registry publishes next and only a
        fresh pull can tell whether that changed.
        """
        if operation_id is not None:
            check_operation_id(operation_id)
            try:
                return self.load(operation_id)
            except KeyError:
                pass
        for operation in self.list_open(stack=stack):
            if operation.get("desired", {}).get("image") == desired_image:
                return operation
        operation = {
            "operationId": operation_id or str(uuid.uuid4()),
            "stack": stack,
            "status": "pending",
            "desired": {
                "image": desired_image,
                "sourceRevision": source_revision,
                "reason": reason,
            },
            "target": dict(target or {}),
            "installed": None,
            "attemptGroup": 1,
            "attempts": [],
            "autoAttemptsExhausted": False,
            "verification": [],
            "reportingFailures": [],
            "previousRelease": None,
            "createdAt": _utc_now(),
            "updatedAt": _utc_now(),
        }
        # Creation is the one path that builds a filename. Its id is either
        # generated in-process or a caller id already validated against the
        # safe alphabet above (no separators), so it cannot escape the
        # operations directory.
        return self._save(
            self.operations_dir / f"{operation['operationId']}.json", operation
        )

    def load(self, operation_id: str) -> dict:
        return _read_operation(self._locate(operation_id))

    def list_open(self, *, stack: str | None = None) -> list:
        operations = []
        if not self.operations_dir.is_dir():
            return operations
        for path in sorted(self.operations_dir.glob("*.json")):
            try:
                operation = _read_operation(path)
            except (OSError, ValueError):
                continue
            if stack is not None and operation.get("stack") != stack:
                continue
            if operation.get("status") in OPEN_STATUSES:
                operations.append(operation)
        return operations

    def list_terminal(self, *, stack: str | None = None) -> list:
        """Return terminal (non-open) operation records, newest last."""
        operations = []
        if not self.operations_dir.is_dir():
            return operations
        for path in sorted(self.operations_dir.glob("*.json")):
            try:
                operation = _read_operation(path)
            except (OSError, ValueError):
                continue
            if stack is not None and operation.get("stack") != stack:
                continue
            if operation.get("status") in TERMINAL_STATUSES:
                operations.append(operation)
        operations.sort(
            key=lambda op: (
                ((op.get("installed") or {}).get("confirmedAt") or ""),
                op.get("updatedAt") or "",
                op.get("createdAt") or "",
            )
        )
        return operations

    def supersede(self, operation_id: str, *, reason: str = "") -> dict:
        """Close an open operation as superseded without applying it.

        Stale open targets (an older pending operation for a stack that has
        since moved on) must never be replayed by restart recovery. The
        record is retained with its diagnostics; only its status changes,
        so ``list_open`` no longer returns it.
        """
        operation = self.load(operation_id)
        if operation.get("status") in TERMINAL_STATUSES:
            return operation
        operation["status"] = "superseded"
        operation["supersededReason"] = reason
        operation["supersededAt"] = _utc_now()
        return self._write(operation)

    def mark_stage(self, operation_id: str, *, stage: str) -> dict:
        operation = self.load(operation_id)
        if operation.get("installed") is not None:
            return operation
        operation["status"] = stage
        return self._write(operation)

    def record_attempt_error(self, operation_id: str, *, error: str) -> dict:
        operation = self.load(operation_id)
        attempts = list(operation.get("attempts") or [])
        group_base = (operation.get("attemptGroup", 1) - 1) * MAX_AUTO_ATTEMPTS
        attempt = group_base + len(
            [a for a in attempts if a.get("attemptGroup", 1) == operation.get("attemptGroup", 1)]
        ) + 1
        attempts.append(
            {
                "attempt": attempt,
                "attemptGroup": operation.get("attemptGroup", 1),
                "error": error,
                "at": _utc_now(),
            }
        )
        operation["attempts"] = attempts
        operation["errorSummary"] = error_summary(attempts)
        group_attempts = len(
            [a for a in attempts if a.get("attemptGroup", 1) == operation.get("attemptGroup", 1)]
        )
        if group_attempts >= MAX_AUTO_ATTEMPTS:
            operation["autoAttemptsExhausted"] = True
            if operation.get("installed") is not None:
                if operation.get("status") in OPEN_STATUSES:
                    operation["status"] = "partially_verified"
            elif operation.get("status") != "succeeded":
                operation["status"] = "failed"
        elif operation.get("status") == "failed" and not operation.get("autoAttemptsExhausted"):
            operation["status"] = "pending"
        return self._write(operation)

    def fail_resource_activation(
        self, operation_id: str, *, reason: str, unverified: bool = False
    ) -> dict:
        """Do not automatically repeat a scoped apply with uncertain effects."""
        operation = self.record_attempt_error(operation_id, error=reason)
        operation["status"] = "failed"
        operation["autoAttemptsExhausted"] = True
        operation["resourceActivationUnverified"] = unverified
        return self._write(operation)

    def begin_retry(self, operation_id: str) -> dict:
        """Start a fresh bounded attempt group for a failed operation.

        Only ``failed`` is retryable: succeeded/partially verified records
        already installed their image, open ones are owned by a writer or
        restart recovery, and superseded ones are stale intent that must
        never be recreated over a newer target. Prior diagnostics are kept.
        """
        operation = self.load(operation_id)
        if operation.get("status") != "failed":
            raise RuntimeError(
                f"Only a failed operation can be retried (status "
                f"{operation.get('status')!r}); submit a new operation instead."
            )
        if operation.get("attemptGroup", 1) >= MAX_ATTEMPT_GROUPS:
            raise RuntimeError(
                "Retry budget exhausted for this operation; start a new "
                "authorized operation instead of editing state files."
            )
        operation["attemptGroup"] = operation.get("attemptGroup", 1) + 1
        operation["autoAttemptsExhausted"] = False
        operation["status"] = "pending"
        return self._write(operation)

    def record_controller_handoff(
        self, operation_id: str, values: Mapping[str, Any]
    ) -> dict:
        """Remember which controller this attempt group handed the operation to."""
        operation = self.load(operation_id)
        operation["controllerHandoff"] = {**dict(values), "at": _utc_now()}
        return self._write(operation)

    def record_omnigent_step(self, operation_id: str, phase: str | None) -> dict:
        """Identify the one-off this kernel-owned controller is awaiting."""
        operation = self.load(operation_id)
        operation["omnigentStep"] = phase
        return self._write(operation)

    def record_omnigent_selection(
        self, operation_id: str, selection: Mapping[str, Any]
    ) -> dict:
        """Keep the selected revision across apply retries and restarts."""
        operation = self.load(operation_id)
        operation["omnigentSelection"] = dict(selection)
        return self._write(operation)

    def record_journal_transition(self, operation_id: str, values: Mapping[str, Any]) -> dict:
        """Preserve the installed helper image across partial recreation."""
        operation = self.load(operation_id)
        operation["journalTransition"] = {
            **(operation.get("journalTransition") or {}), **dict(values)
        }
        return self._write(operation)

    def record_storage_transition(self, operation_id: str, values: Mapping[str, Any]) -> dict:
        """Keep verified copy provenance separate from application readiness."""
        operation = self.load(operation_id)
        operation["storageTransition"] = {
            **(operation.get("storageTransition") or {}), **dict(values)
        }
        return self._write(operation)

    def bind_release_configuration(
        self, operation_id: str, *, target: Mapping[str, Any], image: str
    ) -> dict:
        """Keep submitted intent alongside the selected image's effective files."""
        operation = self.load(operation_id)
        operation["releaseConfiguration"] = {"submittedTarget": operation["target"]}
        operation["resolvedImage"] = image
        operation["target"] = dict(target)
        return self._write(operation)

    def record_routing_cutover(
        self, operation_id: str, values: Mapping[str, Any]
    ) -> dict:
        """Keep the latest one-time unversioned routing cutover receipt."""
        operation = self.load(operation_id)
        operation["routingCutover"] = dict(values)
        return self._write(operation)

    def routing_cutover(
        self, *, stack: str, statuses: tuple[str, ...] = ("completed",)
    ) -> dict | None:
        """The operation whose cutover for ``stack`` reached ``statuses``.

        Completion is durable stack state: later operations never change
        routing again. ``attention`` also means routing was cleared, so either
        status sets the rollback floor.
        """
        if not self.operations_dir.is_dir():
            return None
        for path in sorted(self.operations_dir.glob("*.json")):
            try:
                operation = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            cutover = operation.get("routingCutover") or {}
            if operation.get("stack") == stack and cutover.get("status") in statuses:
                return operation
        return None

    def confirm_installed(
        self, operation_id: str, *, image: str, verification_pending: bool = False
    ) -> dict:
        """Keep installation durable while required verification remains open."""
        operation = self.load(operation_id)
        if operation.get("installed") is None:
            operation["installed"] = {"image": image, "confirmedAt": _utc_now()}
        operation["status"] = "applying" if verification_pending else "succeeded"
        return self._write(operation)

    def finish_verification(self, operation_id: str, *, complete: bool) -> dict:
        """Publish a terminal result only after the installed checks finish."""
        operation = self.load(operation_id)
        if operation.get("installed") is None:
            raise ValueError("Verification cannot finish before installation")
        operation["status"] = "succeeded" if complete else "partially_verified"
        return self._write(operation)

    def record_verification(
        self, operation_id: str, *, name: str, status: str, detail: str = ""
    ) -> dict:
        operation = self.load(operation_id)
        checks = list(operation.get("verification") or [])
        checks.append({"name": name, "status": status, "detail": detail, "at": _utc_now()})
        operation["verification"] = checks
        if status in ("failed", "unavailable") and operation.get("status") == "succeeded":
            operation["status"] = "partially_verified"
        return self._write(operation)

    def note_reporting_failure(self, operation_id: str, *, error: str) -> dict:
        """A reporting/cleanup failure must not erase confirmed installation."""
        operation = self.load(operation_id)
        failures = list(operation.get("reportingFailures") or [])
        failures.append(error)
        operation["reportingFailures"] = failures
        return self._write(operation)

    def retain_previous_release(self, operation_id: str, *, image: str, compatible: bool) -> dict:
        """Retain a supported previous release for restoration, gated on
        actual schema/history compatibility, never automatic DB downgrade."""
        operation = self.load(operation_id)
        operation["previousRelease"] = {"image": image, "compatible": compatible}
        return self._write(operation)


__all__ = [
    "MAX_ATTEMPT_GROUPS",
    "MAX_AUTO_ATTEMPTS",
    "OPEN_STATUSES",
    "TERMINAL_STATUSES",
    "OperationStore",
    "error_summary",
]
