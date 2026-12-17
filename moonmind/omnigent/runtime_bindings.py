"""Stable, CAS-fenced runtime-binding aggregate for generic hosts."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, NamedTuple, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_validator
from sqlalchemy import select, update, text
from sqlalchemy.exc import IntegrityError

from moonmind.omnigent.harness_platform.failures import (
    HarnessPlatformError,
    HarnessPlatformFailure,
)

logger = logging.getLogger(__name__)


class RuntimeBindingState(StrEnum):
    planned = "planned"
    credentials_acquired = "credentials_acquired"
    credentials_materialized = "credentials_materialized"
    host_allocating = "host_allocating"
    host_ready = "host_ready"
    session_creating = "session_creating"
    session_active = "session_active"
    draining = "draining"
    cleanup_pending = "cleanup_pending"
    cleaned = "cleaned"
    failed = "failed"


_ALLOWED_TRANSITIONS: dict[RuntimeBindingState, set[RuntimeBindingState]] = {
    RuntimeBindingState.planned: {
        RuntimeBindingState.credentials_acquired,
        RuntimeBindingState.failed,
    },
    RuntimeBindingState.credentials_acquired: {
        RuntimeBindingState.credentials_materialized,
        RuntimeBindingState.cleanup_pending,
        RuntimeBindingState.failed,
    },
    RuntimeBindingState.credentials_materialized: {
        RuntimeBindingState.host_allocating,
        RuntimeBindingState.cleanup_pending,
        RuntimeBindingState.failed,
    },
    RuntimeBindingState.host_allocating: {
        RuntimeBindingState.host_ready,
        RuntimeBindingState.cleanup_pending,
        RuntimeBindingState.failed,
    },
    RuntimeBindingState.host_ready: {
        RuntimeBindingState.session_creating,
        RuntimeBindingState.cleanup_pending,
        RuntimeBindingState.failed,
    },
    RuntimeBindingState.session_creating: {
        RuntimeBindingState.session_active,
        RuntimeBindingState.cleanup_pending,
        RuntimeBindingState.failed,
    },
    RuntimeBindingState.session_active: {
        RuntimeBindingState.draining,
        RuntimeBindingState.cleanup_pending,
        RuntimeBindingState.failed,
    },
    RuntimeBindingState.draining: {
        RuntimeBindingState.cleanup_pending,
        RuntimeBindingState.failed,
    },
    RuntimeBindingState.cleanup_pending: {
        RuntimeBindingState.cleaned,
        RuntimeBindingState.failed,
    },
    RuntimeBindingState.failed: {
        RuntimeBindingState.cleanup_pending,
        RuntimeBindingState.cleaned,
    },
    RuntimeBindingState.cleaned: set(),
}


class StableRuntimeBinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schemaVersion: str = Field(
        "moonmind.omnigent-runtime-binding.v2", alias="schemaVersion"
    )
    bindingId: str = Field(alias="bindingId")
    latestSnapshotRef: str = Field(alias="latestSnapshotRef")
    executionPlanRef: str = Field(alias="executionPlanRef")
    revision: int = Field(ge=1)
    fencingGeneration: int = Field(alias="fencingGeneration", ge=1)
    state: RuntimeBindingState
    providerLeases: dict[str, dict[str, Any]] = Field(alias="providerLeases")
    credentialRuntimeHandles: dict[str, dict[str, Any]] = Field(
        default_factory=dict, alias="credentialRuntimeHandles"
    )
    hostBindingRef: str | None = Field(None, alias="hostBindingRef")
    hostLeaseRef: str | None = Field(None, alias="hostLeaseRef")
    hostLeaseGeneration: int | None = Field(None, alias="hostLeaseGeneration")
    omnigentHostId: str | None = Field(None, alias="omnigentHostId")
    omnigentSessionId: str | None = Field(None, alias="omnigentSessionId")
    attestationRefs: dict[str, str] = Field(
        default_factory=dict, alias="attestationRefs"
    )
    cleanupAuthorityRefs: tuple[str | dict[str, Any], ...] = Field(
        default_factory=tuple, alias="cleanupAuthorityRefs"
    )
    failureCode: str | None = Field(None, alias="failureCode")
    terminalResult: dict[str, Any] | None = Field(None, alias="terminalResult")
    phaseResults: dict[str, Any] | None = Field(None, alias="phaseResults")
    heartbeatAt: datetime | None = Field(None, alias="heartbeatAt")

    @model_validator(mode="after")
    def validate_authority(self, info: ValidationInfo) -> "StableRuntimeBinding":
        if not self.bindingId.startswith("omnigent-runtime-binding:"):
            raise ValueError("bindingId is invalid")
        if not self.executionPlanRef.startswith("omnigent-execution-plan:sha256:"):
            raise ValueError("executionPlanRef is invalid")
        payload = self.model_dump(
            by_alias=True, mode="json", exclude={"latestSnapshotRef"}
        )
        # Existing v2 snapshots predate independent phase receipts. An absent
        # receipt must not change their digest during restart or replay.
        if payload.get("phaseResults") is None:
            payload.pop("phaseResults", None)
        if not (info.context or {}).get("skip_snapshot_validation"):
            expected = _snapshot_ref(payload)
            if self.latestSnapshotRef != expected:
                raise ValueError("latestSnapshotRef digest mismatch")
        for key in _walk_keys(payload):
            if _is_forbidden_secret_key(key):
                raise ValueError(
                    f"runtime binding contains forbidden secret-bearing key {key}"
                )
        return self


def _walk_keys(value: Any):
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _walk_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_keys(item)


_SAFE_TOKEN_METRIC_KEYS = frozenset(
    {
        "cachedinputtokens",
        "inputtokens",
        "maxtokens",
        "outputtokens",
        "reasoningtokens",
        "tokencount",
        "tokens",
        "tokenusage",
        "totaltokens",
    }
)


def _is_forbidden_secret_key(key: str) -> bool:
    normalized = "".join(character for character in key.lower() if character.isalnum())
    if normalized in _SAFE_TOKEN_METRIC_KEYS:
        return False
    if normalized.endswith("ref") or normalized.endswith("refs"):
        return False
    if normalized in {"key", "apikey", "authorization", "credential", "credentials"}:
        return True
    return any(
        fragment in normalized
        for fragment in (
            "accesstoken",
            "authtoken",
            "bearertoken",
            "password",
            "privatekey",
            "refreshtoken",
            "secret",
        )
    )


def _snapshot_ref(payload: dict[str, Any]) -> str:
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str
    ).encode()
    return (
        "omnigent-runtime-binding-snapshot:sha256:"
        + hashlib.sha256(encoded).hexdigest()
    )


def stable_binding_id(
    *,
    execution_plan_ref: str,
    idempotency_key: str,
    admission_epoch: int | None = None,
) -> str:
    """Return the stable identity of one admitted execution attempt.

    Plan and request identity alone make every Activity retry of the same
    attempt idempotent, which is what the fenced lifecycle needs.

    MoonLadderStudios/MoonMind#3880 AC5 adds the admission epoch: a deliberate
    re-admission after lost capacity is a new attempt, not a retry of the one
    whose host, credentials and provider lease were already released. Reusing
    the released attempt's identity would hand the next attempt an aggregate
    that is terminally ``cleaned`` with no terminal result, and a host-lease
    row that is already cleaned, so the advertised recovery could only fail as
    a binding conflict. Each admission epoch therefore owns its own attempt
    aggregate while retries within an epoch keep sharing one.

    Epoch ``0`` (and ``None``) is the pre-#3880 ticket shape, which never
    re-admits; it keeps the original identity so in-flight runs and their
    persisted aggregates resolve unchanged.
    """

    parts = [execution_plan_ref, idempotency_key]
    if admission_epoch:
        parts.append(str(int(admission_epoch)))
    encoded = "\0".join(parts).encode("utf-8")
    return "omnigent-runtime-binding:sha256:" + hashlib.sha256(encoded).hexdigest()


def _binding(data: dict[str, Any]) -> StableRuntimeBinding:
    payload = {
        "schemaVersion": "moonmind.omnigent-runtime-binding.v2",
        "credentialRuntimeHandles": {},
        "hostBindingRef": None,
        "hostLeaseRef": None,
        "hostLeaseGeneration": None,
        "omnigentHostId": None,
        "omnigentSessionId": None,
        "attestationRefs": {},
        "cleanupAuthorityRefs": [],
        "failureCode": None,
        "terminalResult": None,
        "heartbeatAt": None,
        **dict(data),
    }
    payload["latestSnapshotRef"] = "pending"
    normalized = StableRuntimeBinding.model_validate(
        payload, context={"skip_snapshot_validation": True}
    ).model_dump(by_alias=True, mode="json")
    normalized.pop("latestSnapshotRef", None)
    if normalized.get("phaseResults") is None:
        normalized.pop("phaseResults", None)
    normalized["latestSnapshotRef"] = _snapshot_ref(normalized)
    return StableRuntimeBinding.model_validate(normalized)


def create_stable_runtime_binding(
    *,
    execution_plan_ref: str,
    idempotency_key: str,
    provider_leases: dict[str, dict[str, Any]],
    admission_epoch: int | None = None,
    initial_phase_results: dict[str, Any] | None = None,
) -> StableRuntimeBinding:
    return _binding(
        {
            "bindingId": stable_binding_id(
                execution_plan_ref=execution_plan_ref,
                idempotency_key=idempotency_key,
                admission_epoch=admission_epoch,
            ),
            "executionPlanRef": execution_plan_ref,
            "revision": 1,
            "fencingGeneration": 1,
            "state": RuntimeBindingState.credentials_acquired,
            "providerLeases": provider_leases,
            "credentialRuntimeHandles": {},
            "attestationRefs": {},
            "cleanupAuthorityRefs": [],
            "phaseResults": initial_phase_results,
            "heartbeatAt": datetime.now(UTC),
        }
    )


def evolve_binding(
    existing: StableRuntimeBinding,
    *,
    expected_revision: int,
    expected_fencing_generation: int,
    state: RuntimeBindingState | None = None,
    updates: dict[str, Any] | None = None,
    increment_fence: bool = False,
) -> StableRuntimeBinding:
    if (
        existing.revision != expected_revision
        or existing.fencingGeneration != expected_fencing_generation
    ):
        raise HarnessPlatformError(
            "runtime binding CAS fence does not match",
            code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
        )
    target = state or existing.state
    if target != existing.state and target not in _ALLOWED_TRANSITIONS[existing.state]:
        raise HarnessPlatformError(
            f"invalid runtime binding transition {existing.state} -> {target}",
            code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
        )
    data = existing.model_dump(by_alias=True, mode="json")
    immutable = {
        "bindingId": data["bindingId"],
        "executionPlanRef": data["executionPlanRef"],
        "providerLeases": data["providerLeases"],
    }
    if existing.terminalResult is not None:
        immutable["terminalResult"] = data["terminalResult"]
    data.update(dict(updates or {}))
    for phase, receipt in (existing.phaseResults or {}).items():
        if (data.get("phaseResults") or {}).get(phase) != receipt:
            raise HarnessPlatformError(
                f"runtime binding attempted to replace the {phase} receipt",
                code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
            )
    for key, value in immutable.items():
        if data.get(key) != value:
            raise HarnessPlatformError(
                f"runtime binding update attempted to mutate immutable {key}",
                code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
            )
    data["revision"] = existing.revision + 1
    data["fencingGeneration"] = existing.fencingGeneration + (
        1 if increment_fence else 0
    )
    data["state"] = target.value
    data["heartbeatAt"] = datetime.now(UTC)
    return _binding(data)


@runtime_checkable
class StableRuntimeBindingStore(Protocol):
    """Persist and CAS-fence the stable runtime-binding aggregate.

    Source issue: MoonLadderStudios/MoonMind#3711 (required work 2). Both the
    hermetic and the database implementation are held to one shared behavior
    contract, so a test double cannot diverge on creation idempotency, revision
    fencing, or the conflict vocabulary a caller must handle.
    """

    async def get(self, binding_id: str) -> "StableRuntimeBinding | None": ...

    def finalization(self, binding_id: str):
        """Serialize save/restore/publish deliveries; yield freshly read authority."""

    async def create_initial(
        self,
        *,
        execution_plan_ref: str,
        idempotency_key: str,
        provider_leases: dict[str, dict[str, Any]],
        admission_epoch: int | None = None,
        initial_phase_results: dict[str, Any] | None = None,
    ) -> "StableRuntimeBinding": ...

    async def update(
        self,
        binding_id: str,
        *,
        expected_revision: int,
        expected_fencing_generation: int,
        state: "RuntimeBindingState | None" = None,
        updates: dict[str, Any] | None = None,
        increment_fence: bool = False,
    ) -> "StableRuntimeBinding": ...

    async def list_recoverable(
        self, *, stale_before: datetime, after: str = "", limit: int | None = None
    ) -> tuple["StableRuntimeBinding", ...]:
        """Return stale uncleaned bindings, in ID order from just past ``after``.

        The order wraps to the front, so a caller that resumes from its last row
        reaches every row. Without ``limit`` every one is returned.
        """


def awaits_recovery(binding: StableRuntimeBinding, *, stale_before: datetime) -> bool:
    """Whether ``list_recoverable`` includes this binding."""

    return binding.state is not RuntimeBindingState.cleaned and (
        binding.heartbeatAt is None or binding.heartbeatAt < stale_before
    )


def _validate_initial_binding(existing: StableRuntimeBinding, proposed: StableRuntimeBinding) -> None:
    old_owner = (existing.phaseResults or {}).get("owner")
    new_owner = (proposed.phaseResults or {}).get("owner")
    if (existing.executionPlanRef != proposed.executionPlanRef
            or existing.providerLeases != proposed.providerLeases
            or (old_owner and new_owner and old_owner != new_owner)):
        raise HarnessPlatformError("runtime binding create conflict",
            code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT)


async def reserve_github_projection(
    store: StableRuntimeBindingStore, binding: StableRuntimeBinding
) -> tuple[StableRuntimeBinding, dict[str, Any]]:
    """Persist an ordered publication claim using the existing binding CAS.

    Binding revisions survive workers and credential caches. This receipt is
    reserved before acquisition and follows that invocation's value unchanged.
    A losing CAS has no credential or destination side effects to reconcile.
    """
    from uuid import uuid4

    if binding.state in {
        RuntimeBindingState.planned,
        RuntimeBindingState.draining,
        RuntimeBindingState.failed,
        RuntimeBindingState.cleanup_pending,
        RuntimeBindingState.cleaned,
    }:
        raise HarnessPlatformError(
            "GitHub projection owner is being cleaned",
            code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
        )
    reservation = {
        "ownerRef": f"{binding.bindingId}:{binding.fencingGeneration}",
        "revision": binding.revision + 1,
        "reservationId": str(uuid4()),
    }
    updated = await store.update(
        binding.bindingId,
        expected_revision=binding.revision,
        expected_fencing_generation=binding.fencingGeneration,
        updates={
            "cleanupAuthorityRefs": [
                *binding.cleanupAuthorityRefs,
                {
                    "kind": "github_projection_reservation",
                    "projectionReservation": reservation,
                },
            ]
        },
    )
    return updated, reservation


async def validate_github_projection(
    store: StableRuntimeBindingStore, binding_id: str, reservation: dict[str, Any]
) -> None:
    """Recheck the existing durable owner after filesystem and provider waits."""
    current = await store.get(binding_id)
    if current is None or current.state in {
        RuntimeBindingState.planned,
        RuntimeBindingState.draining,
        RuntimeBindingState.failed,
        RuntimeBindingState.cleanup_pending,
        RuntimeBindingState.cleaned,
    }:
        raise HarnessPlatformError(
            "GitHub projection owner is unavailable",
            code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
        )
    latest = next(
        (
            item.get("projectionReservation")
            for item in reversed(current.cleanupAuthorityRefs)
            if isinstance(item, dict)
            and item.get("kind") == "github_projection_reservation"
        ),
        None,
    )
    if (
        latest != reservation
        or reservation.get("ownerRef")
        != f"{current.bindingId}:{current.fencingGeneration}"
    ):
        raise HarnessPlatformError(
            "GitHub projection reservation fence changed",
            code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
        )


class InMemoryStableRuntimeBindingStore:
    def __init__(self) -> None:
        self._bindings: dict[str, StableRuntimeBinding] = {}
        self._finalization_locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def finalization(self, binding_id: str):
        async with self._finalization_locks.setdefault(binding_id, asyncio.Lock()):
            yield await self.get(binding_id)

    async def get(self, binding_id: str) -> StableRuntimeBinding | None:
        return self._bindings.get(binding_id)

    async def create_initial(
        self,
        *,
        execution_plan_ref: str,
        idempotency_key: str,
        provider_leases: dict[str, dict[str, Any]],
        admission_epoch: int | None = None,
        initial_phase_results: dict[str, Any] | None = None,
    ) -> StableRuntimeBinding:
        binding = create_stable_runtime_binding(
            execution_plan_ref=execution_plan_ref,
            idempotency_key=idempotency_key,
            provider_leases=provider_leases,
            admission_epoch=admission_epoch,
            initial_phase_results=initial_phase_results,
        )
        existing = self._bindings.get(binding.bindingId)
        if existing is not None:
            _validate_initial_binding(existing, binding)
            return existing
        self._bindings[binding.bindingId] = binding
        return binding

    async def update(
        self,
        binding_id: str,
        *,
        expected_revision: int,
        expected_fencing_generation: int,
        state: RuntimeBindingState | None = None,
        updates: dict[str, Any] | None = None,
        increment_fence: bool = False,
    ) -> StableRuntimeBinding:
        existing = self._bindings.get(binding_id)
        if existing is None:
            raise HarnessPlatformError(
                "runtime binding does not exist",
                code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
            )
        updated = evolve_binding(
            existing,
            expected_revision=expected_revision,
            expected_fencing_generation=expected_fencing_generation,
            state=state,
            updates=updates,
            increment_fence=increment_fence,
        )
        self._bindings[binding_id] = updated
        return updated

    async def list_recoverable(
        self, *, stale_before: datetime, after: str = "", limit: int | None = None
    ) -> tuple[StableRuntimeBinding, ...]:
        return tuple(
            sorted(
                (
                    binding
                    for binding in self._bindings.values()
                    if awaits_recovery(binding, stale_before=stale_before)
                ),
                key=lambda binding: (binding.bindingId <= after, binding.bindingId),
            )[:limit]
        )


class DbRuntimeBindingStore:
    """DB implementation using stable identity and revision/fence CAS."""

    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    @asynccontextmanager
    async def finalization(self, binding_id: str):
        # A transaction-scoped PostgreSQL lock serializes all worker processes.
        # It has no clock/PID-based takeover and releases when its owner dies.
        # Phase writes keep their existing independent revision/fence CAS.
        key = int.from_bytes(hashlib.sha256(("finalization:" + binding_id).encode()).digest()[:8], "big", signed=True)
        for attempt in range(120):
            async with self._session_factory() as session, session.begin():
                acquired = (await session.execute(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key})).scalar_one()
                if acquired:
                    yield await self.get(binding_id)
                    return
            # Waiters release their pool connections, so the current owner can
            # commit receipts even when many deliveries arrive concurrently.
            await asyncio.sleep(0.25)
        raise HarnessPlatformError("finalization is still owned by another delivery",
            code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT)

    @staticmethod
    def _from_row(row: Any) -> StableRuntimeBinding:
        binding = _binding(
            {
                "bindingId": row.binding_id,
                "executionPlanRef": row.execution_plan_ref,
                "revision": row.revision,
                "fencingGeneration": row.fencing_generation,
                "state": row.state,
                "providerLeases": row.provider_leases_json,
                "credentialRuntimeHandles": row.credential_runtime_handles_json,
                "hostBindingRef": row.host_binding_ref,
                "hostLeaseRef": row.host_lease_ref,
                "hostLeaseGeneration": row.host_lease_generation,
                "omnigentHostId": row.omnigent_host_id,
                "omnigentSessionId": row.session_id,
                "attestationRefs": row.attestation_refs_json,
                "cleanupAuthorityRefs": row.cleanup_authority_refs_json,
                "failureCode": row.failure_code,
                "terminalResult": row.terminal_result_json,
                "phaseResults": row.phase_results_json,
                "heartbeatAt": (
                    row.heartbeat_at.replace(tzinfo=UTC)
                    if row.heartbeat_at is not None and row.heartbeat_at.tzinfo is None
                    else row.heartbeat_at
                ),
            }
        )
        if binding.latestSnapshotRef != row.latest_snapshot_ref:
            raise HarnessPlatformError(
                "persisted runtime binding snapshot digest does not match its payload",
                code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
            )
        return binding

    async def get(self, binding_id: str) -> StableRuntimeBinding | None:
        from api_service.db.models import OmnigentRuntimeBindingRecord

        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(OmnigentRuntimeBindingRecord).where(
                        OmnigentRuntimeBindingRecord.binding_id == binding_id
                    )
                )
            ).scalar_one_or_none()
            return self._from_row(row) if row is not None else None

    async def create_initial(
        self,
        *,
        execution_plan_ref: str,
        idempotency_key: str,
        provider_leases: dict[str, dict[str, Any]],
        admission_epoch: int | None = None,
        initial_phase_results: dict[str, Any] | None = None,
    ) -> StableRuntimeBinding:
        from api_service.db.models import OmnigentRuntimeBindingRecord

        binding = create_stable_runtime_binding(
            execution_plan_ref=execution_plan_ref,
            idempotency_key=idempotency_key,
            provider_leases=provider_leases,
            admission_epoch=admission_epoch,
            initial_phase_results=initial_phase_results,
        )
        existing = await self.get(binding.bindingId)
        if existing is not None:
            _validate_initial_binding(existing, binding)
            return existing
        async with self._session_factory() as session:
            session.add(
                OmnigentRuntimeBindingRecord(
                    runtime_binding_ref=binding.latestSnapshotRef,
                    binding_id=binding.bindingId,
                    latest_snapshot_ref=binding.latestSnapshotRef,
                    execution_plan_ref=binding.executionPlanRef,
                    revision=binding.revision,
                    fencing_generation=binding.fencingGeneration,
                    state=binding.state.value,
                    heartbeat_at=binding.heartbeatAt,
                    provider_leases_json=binding.providerLeases,
                    credential_runtime_handles_json={},
                    attestation_refs_json={},
                    cleanup_authority_refs_json=[],
                    terminal_result_json=binding.terminalResult,
                    phase_results_json=binding.phaseResults,
                )
            )
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raced = await self.get(binding.bindingId)
                if raced is not None:
                    _validate_initial_binding(raced, binding)
                    return raced
                raise HarnessPlatformError(
                    "runtime binding create conflict",
                    code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
                ) from exc
        return binding

    async def update(
        self,
        binding_id: str,
        *,
        expected_revision: int,
        expected_fencing_generation: int,
        state: RuntimeBindingState | None = None,
        updates: dict[str, Any] | None = None,
        increment_fence: bool = False,
    ) -> StableRuntimeBinding:
        from api_service.db.models import OmnigentRuntimeBindingRecord

        existing = await self.get(binding_id)
        if existing is None:
            raise HarnessPlatformError(
                "runtime binding does not exist",
                code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
            )
        evolved = evolve_binding(
            existing,
            expected_revision=expected_revision,
            expected_fencing_generation=expected_fencing_generation,
            state=state,
            updates=updates,
            increment_fence=increment_fence,
        )
        values = {
            "latest_snapshot_ref": evolved.latestSnapshotRef,
            "revision": evolved.revision,
            "fencing_generation": evolved.fencingGeneration,
            "state": evolved.state.value,
            "failure_code": evolved.failureCode,
            "terminal_result_json": evolved.terminalResult,
            "phase_results_json": evolved.phaseResults,
            "heartbeat_at": evolved.heartbeatAt,
            "credential_runtime_handles_json": evolved.credentialRuntimeHandles,
            "host_binding_ref": evolved.hostBindingRef,
            "host_lease_ref": evolved.hostLeaseRef,
            "host_lease_generation": evolved.hostLeaseGeneration,
            "omnigent_host_id": evolved.omnigentHostId,
            "session_id": evolved.omnigentSessionId,
            "attestation_refs_json": evolved.attestationRefs,
            "cleanup_authority_refs_json": list(evolved.cleanupAuthorityRefs),
        }
        async with self._session_factory() as session:
            result = await session.execute(
                update(OmnigentRuntimeBindingRecord)
                .where(
                    OmnigentRuntimeBindingRecord.binding_id == binding_id,
                    OmnigentRuntimeBindingRecord.revision == expected_revision,
                    OmnigentRuntimeBindingRecord.fencing_generation
                    == expected_fencing_generation,
                )
                .values(**values)
            )
            if result.rowcount != 1:
                await session.rollback()
                raise HarnessPlatformError(
                    "runtime binding CAS update conflict",
                    code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
                )
            await session.commit()
        return evolved

    async def list_recoverable(
        self, *, stale_before: datetime, after: str = "", limit: int | None = None
    ) -> tuple[StableRuntimeBinding, ...]:
        from api_service.db.models import OmnigentRuntimeBindingRecord

        async with self._session_factory() as session:
            rows = (
                (
                    await session.execute(
                        select(OmnigentRuntimeBindingRecord)
                        .where(
                            OmnigentRuntimeBindingRecord.state
                            != RuntimeBindingState.cleaned.value,
                            OmnigentRuntimeBindingRecord.binding_id.like(
                                "omnigent-runtime-binding:sha256:%"
                            ),
                            # The legacy harness store shares the table and
                            # binding-ID namespace, but owns a different schema.
                            # Stable rows have an immutable initial snapshot PK;
                            # do not coerce legacy lifecycle/credential authority.
                            OmnigentRuntimeBindingRecord.runtime_binding_ref.like(
                                "omnigent-runtime-binding-snapshot:sha256:%"
                            ),
                            (
                                OmnigentRuntimeBindingRecord.heartbeat_at.is_(None)
                                | (
                                    OmnigentRuntimeBindingRecord.heartbeat_at
                                    < stale_before
                                )
                            ),
                        )
                        .order_by(
                            OmnigentRuntimeBindingRecord.binding_id <= after,
                            OmnigentRuntimeBindingRecord.binding_id,
                        )
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
            return tuple(self._from_row(row) for row in rows)


class RuntimeBindingSessionAuthoritySink:
    def __init__(self, store: Any, binding: StableRuntimeBinding) -> None:
        self._store = store
        self.binding = binding
        self._lock = asyncio.Lock()

    async def refresh(self):
        async with self._lock:
            self.binding = await self._store.get(self.binding.bindingId)
            return self.binding

    async def record_phase(self, phase: str, receipt: dict[str, Any]) -> None:
        """Commit one immutable phase under the same lock as lease heartbeats."""
        async with self._lock:
            phases = dict(self.binding.phaseResults or {})
            if phase in phases:
                if phases[phase] != receipt:
                    raise HarnessPlatformError(
                        "phase receipt conflicts with completed work",
                        code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
                    )
                return
            phases[phase] = receipt
            self.binding = await self._store.update(
                self.binding.bindingId,
                expected_revision=self.binding.revision,
                expected_fencing_generation=self.binding.fencingGeneration,
                updates={"phaseResults": phases},
            )

    async def session_created(self, session_id: str) -> None:
        async with self._lock:
            if self.binding.omnigentSessionId:
                if self.binding.omnigentSessionId != session_id:
                    raise HarnessPlatformError(
                        "runtime binding is already committed to a different session",
                        code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
                    )
                return
            self.binding = await self._store.update(
                self.binding.bindingId,
                expected_revision=self.binding.revision,
                expected_fencing_generation=self.binding.fencingGeneration,
                state=RuntimeBindingState.session_active,
                updates={"omnigentSessionId": session_id},
            )

    async def reserve_github_projection(self) -> dict[str, Any]:
        """Reserve the next gh projection under the lease heartbeat's lock."""
        async with self._lock:
            self.binding, reservation = await reserve_github_projection(
                self._store, self.binding
            )
            return reservation

    async def record_authority(self, authority: dict[str, Any]) -> None:
        """Record cleanup authority before the filesystem effect it governs."""
        async with self._lock:
            cleanup = list(self.binding.cleanupAuthorityRefs)
            if authority in cleanup:
                return
            self.binding = await self._store.update(
                self.binding.bindingId,
                expected_revision=self.binding.revision,
                expected_fencing_generation=self.binding.fencingGeneration,
                updates={"cleanupAuthorityRefs": [*cleanup, authority]},
            )

    async def heartbeat(self) -> StableRuntimeBinding:
        async with self._lock:
            self.binding = await self._store.update(
                self.binding.bindingId,
                expected_revision=self.binding.revision,
                expected_fencing_generation=self.binding.fencingGeneration,
            )
            return self.binding


def cleanup_failure_code(exc: BaseException) -> str:
    """Return the bounded code recorded for a failed cleanup."""

    return str(getattr(exc, "code", "") or type(exc).__name__)[:128]


async def record_cleanup_failure(
    store: StableRuntimeBindingStore,
    binding_id: str,
    code: str,
    *,
    fencing_generation: int | None = None,
) -> StableRuntimeBinding | None:
    """Keep the latest cleanup failure code on a binding still awaiting cleanup.

    ``failureCode`` tells an operator, or a step waiting on host capacity, why
    the binding's cleanup is unfinished. ``fencing_generation`` limits the write
    to the caller's own fence: a newer fence means the janitor took the
    cleanup over. An unchanged code is not rewritten, so a repeatedly blocked
    recovery makes no writes. Recording is best effort and returns ``None``
    when nothing was recorded; a lost CAS race or store outage is logged, so
    recording never replaces the failure it describes.
    """

    try:
        current = await store.get(binding_id)
        if (
            current is None
            or current.state is RuntimeBindingState.cleaned
            or current.failureCode == code
            or (
                fencing_generation is not None
                and current.fencingGeneration != fencing_generation
            )
        ):
            return None
        return await store.update(
            binding_id,
            expected_revision=current.revision,
            expected_fencing_generation=current.fencingGeneration,
            updates={"failureCode": code},
        )
    except Exception:
        logger.warning(
            "Could not record cleanup failure %s on runtime binding %s",
            code,
            binding_id,
            exc_info=True,
        )
        return None


__all__ = [
    "DbRuntimeBindingStore",
    "InMemoryStableRuntimeBindingStore",
    "RuntimeBindingSessionAuthoritySink",
    "RuntimeBindingState",
    "StableRuntimeBinding",
    "StableRuntimeBindingStore",
    "cleanup_failure_code",
    "create_stable_runtime_binding",
    "evolve_binding",
    "record_cleanup_failure",
    "stable_binding_id",
]


class CodexSeedPredecessor(NamedTuple):
    phaseResults: dict[str, Any]


async def codex_seed_predecessor(*, request, plan, binding, store, artifacts):
    """Resolve only exact re-admission receipts or a scoped saved-step checkpoint."""
    step = request.step_execution
    if step is None:
        raise ValueError("Codex seed lineage requires its Step Execution")
    lineage = request.parameters.get("_codexSeedAdmissionLineage") or []
    if not isinstance(lineage, list) or len(lineage) > 3:
        raise ValueError("Codex seed admission lineage is invalid")
    capacity = request.admitted_provider_capacity
    epoch = capacity.admission_epoch if capacity is not None else 0
    last_epoch = epoch
    for receipt in reversed(lineage):
        if (
            not isinstance(receipt, dict)
            or set(receipt)
            != {
                "executionPlanRef",
                "idempotencyKey",
                "admissionEpoch",
                "runtimeBindingRef",
            }
            or receipt["executionPlanRef"] != plan.planRef
            or receipt["idempotencyKey"] != request.idempotency_key
            or type(receipt["admissionEpoch"]) is not int
            or not 0 <= receipt["admissionEpoch"] < last_epoch
        ):
            raise ValueError("Codex seed admission lineage conflicts with admission")
        last_epoch = receipt["admissionEpoch"]
        expected = stable_binding_id(
            execution_plan_ref=plan.planRef,
            idempotency_key=request.idempotency_key,
            admission_epoch=last_epoch,
        )
        if receipt["runtimeBindingRef"] != expected or expected == binding.bindingId:
            raise ValueError("Codex seed predecessor identity is invalid")
        source = await store.get(expected)
        if source is None:
            continue  # This exact earlier admission never materialized a binding.
        if (source.state is not RuntimeBindingState.cleaned
            or source.executionPlanRef != plan.planRef):
            raise ValueError("Codex seed predecessor is not settled")
        if not any(key.startswith("codexFileSeeds:") for key in source.phaseResults or {}):
            continue  # Acquisition failed before any seed was accepted.
        authority = (source.phaseResults or {}).get("runtimeContextAuthority") or {}
        if (
            authority.get("workflowId") != step.workflow_id
            or authority.get("runId") != step.run_id
            or authority.get("stepExecutionId") != step.step_execution_id
        ):
            raise ValueError(
                "Codex seed predecessor has no settled same-step authority"
            )
        if any(key.startswith("codexFileSeeds:") for key in source.phaseResults or {}):
            return source
    hints = request.parameters.get("metadata") or {}
    hints = hints.get("moonmind") or {} if isinstance(hints, dict) else {}
    reference = hints.get("sharedStepCheckpointRef")
    if not reference:
        if epoch > 1 and not lineage:
            raise ValueError("Codex seed re-admission lost its predecessor lineage")
        return None
    from moonmind.core.artifacts import temporal_artifact_id
    from moonmind.schemas.temporal_models import StepExecutionCheckpointModel
    from moonmind.omnigent.harness_platform.execution_plan import (
        OmnigentExecutionPlanEnvelope,
        verify_execution_plan_envelope,
    )

    if (
        hints.get("sharedCheckpointRequired") is not True
        or not isinstance(reference, str)
        or temporal_artifact_id(reference) is None
        or step.execution_ordinal <= 1
    ):
        raise ValueError("Codex seed checkpoint reference is invalid")
    body, recorded_body = await artifacts.read_codex_seed_checkpoint(reference, request=request)
    if len(body) > 4 * 1024 * 1024:
        raise ValueError("Codex seed checkpoint exceeds its bound")
    checkpoint = StepExecutionCheckpointModel.model_validate_json(body)
    identity = checkpoint.source
    if (
        checkpoint.boundary not in {"after_execution", "after_gate", "before_publication"}
        or (identity.workflow_id, identity.run_id, identity.logical_step_id)
        != (step.workflow_id, step.run_id, step.logical_step_id)
        or identity.execution_ordinal >= step.execution_ordinal
        or temporal_artifact_id(checkpoint.task_input_snapshot_ref)
        != temporal_artifact_id(plan.payload.authority.taskInputSnapshotRef)
        or not checkpoint.plan_ref
        or not checkpoint.plan_digest
    ):
        raise ValueError("Codex seed checkpoint belongs to another step or input")
    recorded = verify_execution_plan_envelope(
        OmnigentExecutionPlanEnvelope.model_validate_json(
            recorded_body
        )
    )
    if (
        checkpoint.plan_digest != "sha256:" + recorded.planRef.rsplit(":", 1)[-1]
        or recorded.payload.authority.taskInputSnapshotDigest
        != plan.payload.authority.taskInputSnapshotDigest
        or temporal_artifact_id(recorded.payload.authority.taskInputSnapshotRef)
        != temporal_artifact_id(plan.payload.authority.taskInputSnapshotRef)
        or recorded.payload.providerConfigurationSnapshot
        != plan.payload.providerConfigurationSnapshot
    ):
        raise ValueError(
            "Codex seed checkpoint conflicts with frozen provider admission"
        )
    receipts = checkpoint.codex_file_seed_receipts
    source = checkpoint.codex_file_seed_source
    if not receipts:
        raise ValueError("Codex seed checkpoint lost its frozen receipts")
    if not source or source.get("executionPlanRef") != recorded.planRef:
        raise ValueError("Codex seed checkpoint lost its source binding evidence")
    owner = await store.get(source.get("runtimeBindingRef"))
    owned_checkpoint_refs = [] if owner is None else [
        value.get("checkpointRef")
        for key, value in (owner.phaseResults or {}).items()
        if (key == "saved" or key.startswith("codexSeedCheckpoint:"))
        and isinstance(value, dict)
    ]
    if (owner is None or owner.state not in {
        RuntimeBindingState.draining, RuntimeBindingState.cleanup_pending,
        RuntimeBindingState.cleaned,
    } or temporal_artifact_id(reference) not in {
        temporal_artifact_id(value) for value in owned_checkpoint_refs
    }):
        raise ValueError("Codex seed checkpoint source authority is unavailable")
    expected, attestation = codex_seed_checkpoint_evidence(
        owner,
        plan_ref=recorded.planRef,
        step=identity,
    )
    if (
        expected != receipts
        # Reconciliation advances the writer fence without invalidating an
        # already-owned checkpoint or its immutable seed receipts. This reads
        # retained data only; successor process authority is checked separately.
        or type(source.get("runtimeBindingFencingGeneration")) is not int
        or not 1 <= source["runtimeBindingFencingGeneration"]
        <= attestation["runtimeBindingFencingGeneration"]
        or type(source.get("runtimeBindingRevision")) is not int
        or not 1 <= source["runtimeBindingRevision"] <= owner.revision
    ):
        raise ValueError("Codex seed checkpoint conflicts with its durable source")
    # Exact retained source phases establish producer authority; JSON shape or
    # content addressing alone must never authorize captured credential bytes.
    return CodexSeedPredecessor(
        phaseResults={
            "codexFileSeeds:" + slot: value for slot, value in receipts.items()
        }
    )


def codex_seed_checkpoint_evidence(binding, *, plan_ref, step):
    """Project immutable phases only from the exact durable execution owner."""
    authority = (binding.phaseResults or {}).get("runtimeContextAuthority") or {}
    receipts = {
        key.removeprefix("codexFileSeeds:"): value
        for key, value in (binding.phaseResults or {}).items()
        if key.startswith("codexFileSeeds:")
    }
    if not receipts:
        return {}, None
    from moonmind.schemas.temporal_models import build_step_execution_id

    step_id = getattr(step, "step_execution_id", None) or build_step_execution_id(step)
    if (
        binding.executionPlanRef != plan_ref
        or authority.get("workflowId") != step.workflow_id
        or authority.get("runId") != step.run_id
        or authority.get("stepExecutionId") != step_id
    ):
        raise ValueError("Codex seed checkpoint has no exact execution authority")
    return receipts, {
        "runtimeBindingRef": binding.bindingId,
        "runtimeBindingRevision": binding.revision,
        "runtimeBindingFencingGeneration": binding.fencingGeneration,
        "executionPlanRef": binding.executionPlanRef,
    }
