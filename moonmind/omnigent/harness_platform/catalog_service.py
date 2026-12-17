"""Authenticated Omnigent inventory synchronization and durable projection.

The service owns the only production path that turns ``/v1/harnesses``,
``/v1/agents`` and ``/v1/hosts`` into planner authority.  Implementation
identity is bound to the exact, digest-pinned Omnigent build and the normalized
catalog row; harness names alone never carry trust.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

from sqlalchemy import delete as sa_delete
from sqlalchemy import select, tuple_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from moonmind.omnigent.harness_platform.catalog import (
    HarnessCapabilities,
    HarnessCatalogSnapshot,
    HarnessImplementationIdentity,
    HarnessRecord,
    HarnessTrustRecord,
    TrustState,
    classify_harness_trust,
    create_catalog_snapshot,
)
from moonmind.omnigent.harness_platform.failures import (
    HarnessPlatformError,
    HarnessPlatformFailure,
)

logger = logging.getLogger(__name__)

_MAX_SNAPSHOTS_PER_ENDPOINT = 50
_PRUNE_BATCH_SIZE = 64


class OmnigentInventoryClient(Protocol):
    async def get_version(self) -> str:
        raise NotImplementedError

    async def list_harnesses(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def list_agents(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def list_hosts(self) -> list[dict[str, Any]]:
        raise NotImplementedError


@dataclass(frozen=True)
class HarnessCatalogSyncResult:
    snapshot: HarnessCatalogSnapshot
    trust_records: tuple[HarnessTrustRecord, ...]
    diagnostics: Mapping[str, Any]


class OmnigentHarnessCatalogRepository(Protocol):
    async def persist(
        self,
        result: HarnessCatalogSyncResult,
    ) -> HarnessCatalogSyncResult:
        raise NotImplementedError

    async def load(self, catalog_ref: str) -> HarnessCatalogSyncResult | None:
        raise NotImplementedError

    async def latest(self, endpoint_ref: str) -> HarnessCatalogSyncResult | None:
        raise NotImplementedError


def _canonical_digest(value: Any) -> str:
    body = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(body).hexdigest()


def _bounded_rows(
    rows: Sequence[Mapping[str, Any]], *, label: str
) -> list[dict[str, Any]]:
    if len(rows) > 10_000:
        raise HarnessPlatformError(
            f"Omnigent {label} inventory exceeds the 10000-row synchronization bound",
            code=HarnessPlatformFailure.OMNIGENT_HARNESS_CATALOG_STALE,
        )
    normalized: list[dict[str, Any]] = []
    for row in rows:
        encoded = json.dumps(row, sort_keys=True, default=str)
        if len(encoded.encode("utf-8")) > 256_000:
            raise HarnessPlatformError(
                f"Omnigent {label} row exceeds the synchronization size bound",
                code=HarnessPlatformFailure.OMNIGENT_HARNESS_CATALOG_STALE,
            )
        normalized.append(json.loads(encoded))
    return sorted(
        normalized, key=lambda item: str(item.get("id") or item.get("host_id") or "")
    )


def _normalize_capabilities(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    # Omnigent's wire contract is snake_case while MoonMind's durable catalog
    # schema uses stable camelCase field aliases. Normalize explicitly at the
    # endpoint boundary; silently dropping integration/auth fields would make a
    # real catalog look incompatible even though synthetic test rows worked.
    wire_to_schema = {
        "integration_mode": "integrationMode",
        "auth": "authModel",
        "auth_model": "authModel",
        "fork_history": "forkHistory",
        "model_family": "modelFamily",
        "effort": "effortFamily",
        "effort_family": "effortFamily",
        "live_queue": "liveQueue",
    }
    allowed = {
        field.alias or name for name, field in HarnessCapabilities.model_fields.items()
    }
    normalized: dict[str, Any] = {}
    for raw_key, item in value.items():
        key = wire_to_schema.get(str(raw_key), str(raw_key))
        if key in allowed:
            normalized[key] = item
    return normalized


def _normalize_harness(
    row: Mapping[str, Any],
    *,
    omnigent_version: str,
    omnigent_build_digest: str,
) -> HarnessRecord:
    harness_id = str(row.get("id") or "").strip()
    if not harness_id:
        raise HarnessPlatformError(
            "Omnigent returned a harness without an id",
            code=HarnessPlatformFailure.OMNIGENT_HARNESS_CATALOG_STALE,
        )
    plugin_entry_point = (
        str(row.get("plugin_entry_point") or row.get("pluginEntryPoint") or "").strip()
        or None
    )
    source_kind = "plugin" if plugin_entry_point else "core"
    package = str(row.get("package") or "omnigent").strip().lower()
    implementation_material = {
        "omnigentBuildDigest": omnigent_build_digest,
        "harness": dict(row),
    }
    implementation = HarnessImplementationIdentity(
        sourceKind=source_kind,
        package=package,
        version=omnigent_version,
        digest=_canonical_digest(implementation_material),
        pluginEntryPoint=plugin_entry_point,
    )
    aliases = row.get("aliases") if isinstance(row.get("aliases"), list) else []
    setup_steps = row.get("setup_steps", row.get("setupSteps", []))
    if not isinstance(setup_steps, list):
        setup_steps = []
    runtime_requirements = row.get(
        "runtime_requirements", row.get("runtimeRequirements", {})
    )
    if not isinstance(runtime_requirements, Mapping):
        runtime_requirements = {}
    return HarnessRecord.model_validate(
        {
            "id": harness_id,
            "aliases": [str(item) for item in aliases],
            "label": str(row.get("label") or harness_id),
            "implementation": implementation.model_dump(by_alias=True, mode="json"),
            "runtimeRequirements": dict(runtime_requirements),
            "capabilities": _normalize_capabilities(row.get("capabilities")),
            "setupSteps": [item for item in setup_steps if isinstance(item, Mapping)],
        }
    )


class OmnigentHarnessCatalogService:
    """Synchronize an authenticated endpoint into immutable planner authority."""

    def __init__(
        self,
        *,
        client: OmnigentInventoryClient,
        repository: OmnigentHarnessCatalogRepository,
        endpoint_ref: str,
        omnigent_build_digest: str,
        trust_policy: Callable[[HarnessRecord], TrustState] | None = None,
        clock: Callable[[], datetime] | None = None,
        observation_overlay: (
            Callable[[HarnessCatalogSyncResult], HarnessCatalogSyncResult] | None
        ) = None,
    ) -> None:
        if (
            not omnigent_build_digest.startswith("sha256:")
            or len(omnigent_build_digest) != 71
        ):
            raise ValueError("omnigent_build_digest must be an immutable sha256 digest")
        self._client = client
        self._repository = repository
        self._endpoint_ref = endpoint_ref
        self._build_digest = omnigent_build_digest
        self._trust_policy = trust_policy or self._default_trust_policy
        self._clock = clock or (lambda: datetime.now(UTC))
        # Applied to the composed observation before it is persisted, so a
        # deployment-local overlay publishes exactly one immutable row and
        # readers can never select an intermediate, overlay-free snapshot.
        self._observation_overlay = observation_overlay

    @staticmethod
    def _default_trust_policy(record: HarnessRecord) -> TrustState:
        # Core code is part of the authenticated, digest-pinned Omnigent build.
        # Plugins require an explicit approval record after discovery.
        if record.implementation.sourceKind == "core":
            return TrustState.core_trusted
        return TrustState.quarantined

    async def synchronize(self) -> HarnessCatalogSyncResult:
        version = str(await self._client.get_version()).strip()
        harness_rows = _bounded_rows(
            await self._client.list_harnesses(), label="harness"
        )
        agent_rows = _bounded_rows(await self._client.list_agents(), label="agent")
        host_rows = _bounded_rows(await self._client.list_hosts(), label="host")
        observed_at = self._clock().astimezone(UTC)
        source = {
            "version": version,
            "buildDigest": self._build_digest,
            "harnesses": harness_rows,
            "agents": agent_rows,
            "hosts": host_rows,
        }
        source_digest = _canonical_digest(source)
        harnesses = [
            _normalize_harness(
                row,
                omnigent_version=version,
                omnigent_build_digest=self._build_digest,
            )
            for row in harness_rows
        ]
        plugin_errors = [
            {
                "harnessId": record.id,
                "error": str(
                    row.get("plugin_load_error") or row.get("pluginLoadError")
                ),
            }
            for row, record in zip(harness_rows, harnesses, strict=True)
            if row.get("plugin_load_error") or row.get("pluginLoadError")
        ]
        snapshot = create_catalog_snapshot(
            endpointRef=self._endpoint_ref,
            omnigentVersion=version,
            omnigentBuildDigest=self._build_digest,
            observedAt=observed_at,
            sourceDigest=source_digest,
            harnesses=[
                item.model_dump(by_alias=True, mode="json") for item in harnesses
            ],
            pluginLoadErrors=plugin_errors,
        )
        trust_records = tuple(
            classify_harness_trust(
                harnessId=record.id,
                implementation=record.implementation,
                trustState=(
                    TrustState.quarantined
                    if any(error["harnessId"] == record.id for error in plugin_errors)
                    else self._trust_policy(record)
                ),
                decidedBy="catalog-sync",
                decidedAt=observed_at,
            )
            for record in harnesses
        )
        result = HarnessCatalogSyncResult(
            snapshot=snapshot,
            trust_records=trust_records,
            diagnostics={
                "agentCount": len(agent_rows),
                "hostCount": len(host_rows),
                "harnessCount": len(harnesses),
                "lastSyncAt": observed_at.isoformat(),
                "pluginLoadErrors": plugin_errors,
                # These are bounded inventory projections, not a second planner authority.
                "agents": agent_rows,
                "hosts": host_rows,
            },
        )
        if self._observation_overlay is not None:
            result = self._observation_overlay(result)
        return await self._repository.persist(result)


class InMemoryHarnessCatalogRepository:
    def __init__(self) -> None:
        self._results: dict[str, HarnessCatalogSyncResult] = {}

    async def persist(
        self, result: HarnessCatalogSyncResult
    ) -> HarnessCatalogSyncResult:
        existing = self._results.get(result.snapshot.catalogRef)
        if existing is not None and existing != result:
            raise HarnessPlatformError(
                f"catalog conflict for {result.snapshot.catalogRef}",
                code=HarnessPlatformFailure.OMNIGENT_EXECUTION_PLAN_CONFLICT,
            )
        self._results[result.snapshot.catalogRef] = result
        return result

    async def load(self, catalog_ref: str) -> HarnessCatalogSyncResult | None:
        return self._results.get(catalog_ref)

    async def latest(self, endpoint_ref: str) -> HarnessCatalogSyncResult | None:
        matching = [
            item
            for item in self._results.values()
            if item.snapshot.endpointRef == endpoint_ref
        ]
        return max(matching, key=lambda item: item.snapshot.observedAt, default=None)


class DbHarnessCatalogRepository:
    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    async def persist(
        self, result: HarnessCatalogSyncResult
    ) -> HarnessCatalogSyncResult:
        async with self._session_factory() as session:
            try:
                await self.persist_in_session(session, result)
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                loaded = await self.load(result.snapshot.catalogRef)
                if loaded is not None:
                    return loaded
                raise HarnessPlatformError(
                    "catalog persistence conflict",
                    code=HarnessPlatformFailure.OMNIGENT_EXECUTION_PLAN_CONFLICT,
                ) from exc
            try:
                await self._prune_observations(
                    session, endpoint_ref=result.snapshot.endpointRef
                )
            except SQLAlchemyError:
                # The observation is already durable. Closing this session rolls
                # back both deletion and progress for the next refresh.
                logger.warning(
                    "Catalog pruning deferred for %s",
                    result.snapshot.endpointRef,
                    exc_info=True,
                )
        return result

    @staticmethod
    async def persist_in_session(
        session: Any, result: HarnessCatalogSyncResult
    ) -> HarnessCatalogSyncResult:
        """Stage immutable catalog/trust authority with its caller's plan.

        Catalog pruning remains owned by standalone synchronization; compilation
        cannot delete observations or commit unrelated admission work.
        """
        from api_service.db.models import OmnigentHarnessCatalogSnapshotRecord
        from api_service.db.models import OmnigentHarnessTrustRecord as DbTrustRecord

        async def locked_or_insert(model, key, values):
            row = await session.get(
                model, key, with_for_update=True, populate_existing=True
            )
            if row is not None:
                return row
            # Isolate only the unique insert race. begin_nested preflushes
            # caller changes, so losing this insert cannot discard them.
            savepoint = await session.begin_nested()
            try:
                row = model(**values)
                session.add(row)
                await session.flush()
            except BaseException as primary:
                try:
                    await savepoint.rollback()
                except BaseException as cleanup:
                    primary.add_note(
                        f"Catalog insert rollback also failed: {type(cleanup).__name__}"
                    )
                    raise primary
                if not isinstance(primary, IntegrityError):
                    raise
                row = await session.get(
                    model, key, with_for_update=True, populate_existing=True
                )
                if row is None:
                    raise
                return row
            else:
                await savepoint.commit()
                return row

        snapshot = result.snapshot
        snapshot_json = snapshot.model_dump(by_alias=True, mode="json")
        existing = await locked_or_insert(
            OmnigentHarnessCatalogSnapshotRecord,
            snapshot.catalogRef,
            {
                "catalog_ref": snapshot.catalogRef,
                "endpoint_ref": snapshot.endpointRef,
                "omnigent_version": snapshot.omnigentVersion,
                "omnigent_build_digest": snapshot.omnigentBuildDigest,
                "observed_at": snapshot.observedAt,
                "source_digest": snapshot.sourceDigest,
                "snapshot_json": snapshot_json,
                "diagnostics_json": dict(result.diagnostics),
            },
        )
        if existing.snapshot_json != snapshot_json:
            raise HarnessPlatformError(
                "catalog persistence conflict",
                code=HarnessPlatformFailure.OMNIGENT_EXECUTION_PLAN_CONFLICT,
            )
        for trust in sorted(
            result.trust_records, key=lambda item: item.implementationRef
        ):
            values = {
                "harness_id": trust.harnessId,
                "catalog_ref": snapshot.catalogRef,
                "trust_state": trust.trustState.value,
                "reason_code": (
                    "plugin_load_error"
                    if any(
                        item.get("harnessId") == trust.harnessId
                        for item in snapshot.pluginLoadErrors
                    )
                    else None
                ),
                "plugin_load_error_json": next(
                    (
                        dict(item)
                        for item in snapshot.pluginLoadErrors
                        if item.get("harnessId") == trust.harnessId
                    ),
                    None,
                ),
            }
            row = await locked_or_insert(
                DbTrustRecord,
                trust.implementationRef,
                {"implementation_ref": trust.implementationRef, **values},
            )
            # Inspect the locked current decision, never a stale identity-map
            # value: admission cannot overwrite a concurrent operator block.
            if row.trust_state in {
                TrustState.plugin_approved.value,
                TrustState.blocked.value,
            }:
                continue
            # An implementation retains its original catalog association.
            values.pop("catalog_ref", None)
            for key, value in values.items():
                setattr(row, key, value)
        await session.flush()
        return result

    async def _prune_observations(self, session: Any, *, endpoint_ref: str) -> None:
        """Sweep one page toward older rows, then wrap to revisit released pins."""
        from api_service.db.models import (
            OmnigentAgentProfileVersion as Profile,
            OmnigentCatalogPruneCursor as Cursor,
            OmnigentExecutionPlanRecord as Plan,
            OmnigentHarnessCatalogSnapshotRecord as Snapshot,
            OmnigentHarnessTrustRecord as Trust,
        )

        cursor = await session.get(Cursor, endpoint_ref, with_for_update=True)
        ref, observed = Snapshot.catalog_ref, Snapshot.observed_at
        ordered = (
            select(observed, ref)
            .where(Snapshot.endpoint_ref == endpoint_ref)
            .order_by(observed.desc(), ref.desc())
        )
        # The key is unique even when several observations share a timestamp.
        window = ordered.offset(_MAX_SNAPSHOTS_PER_ENDPOINT - 1).limit(1)
        page = ordered.where(tuple_(observed, ref) < window.scalar_subquery())
        if cursor is not None:
            page = page.where(
                tuple_(observed, ref) < (cursor.observed_at, cursor.catalog_ref)
            )
        rows = (await session.execute(page.limit(_PRUNE_BATCH_SIZE))).all()

        if not rows and cursor is None:
            return

        if rows:
            # Publishers take KEY SHARE on the exact snapshot. Lock only this
            # page, skipping active writers, then recheck in a *new* statement
            # so a publisher that just committed is visible at READ COMMITTED.
            locked = await session.scalars(
                select(ref)
                .where(ref.in_([row.catalog_ref for row in rows]))
                .with_for_update(skip_locked=True)
            )

            # Probe only the first owner even for a snapshot shared by many plans.
            def unpinned(owner, column):
                return (
                    select(1)
                    .select_from(owner)
                    .where(column == ref)
                    .limit(1)
                    .scalar_subquery()
                    .is_(None)
                )

            await session.execute(
                sa_delete(Snapshot)
                .where(
                    Snapshot.endpoint_ref == endpoint_ref,
                    ref.in_(locked.all()),
                    unpinned(Trust, Trust.catalog_ref),
                    *(unpinned(Plan, pin) for pin in Plan.catalog_pins.values()),
                    *(unpinned(Profile, pin) for pin in Profile.catalog_pins.values()),
                )
                .execution_options(synchronize_session=False)
            )

        if len(rows) == _PRUNE_BATCH_SIZE:
            if cursor is None:
                cursor = Cursor(endpoint_ref=endpoint_ref)
                session.add(cursor)
            cursor.observed_at, cursor.catalog_ref = rows[-1]
        elif cursor is not None:
            await session.delete(cursor)
        await session.commit()

    async def load(self, catalog_ref: str) -> HarnessCatalogSyncResult | None:
        from api_service.db.models import OmnigentHarnessCatalogSnapshotRecord

        async with self._session_factory() as session:
            row = await session.get(OmnigentHarnessCatalogSnapshotRecord, catalog_ref)
            if row is None:
                return None
            snapshot = HarnessCatalogSnapshot.model_validate(row.snapshot_json)
            trust_rows = await self._trust_rows(session, (snapshot,))
            return self._result(snapshot, trust_rows, row.diagnostics_json)

    async def load_many(
        self, catalog_refs: Iterable[str]
    ) -> dict[str, HarnessCatalogSyncResult]:
        """Load distinct catalogs together, leaving out any that cannot be used.

        ``load`` raises for an invalid stored catalog because its caller needs
        that one. Here a damaged row must not take the others with it, so it is
        logged and left out, and callers treat it like a missing catalog.
        """
        from api_service.db.models import (
            OmnigentHarnessCatalogSnapshotRecord as Snapshot,
        )

        refs = set(catalog_refs)
        if not refs:
            return {}
        snapshots: dict[str, tuple[HarnessCatalogSnapshot, Any]] = {}
        results: dict[str, HarnessCatalogSyncResult] = {}
        async with self._session_factory() as session:
            rows = await session.execute(
                select(
                    Snapshot.catalog_ref,
                    Snapshot.snapshot_json,
                    Snapshot.diagnostics_json,
                ).where(Snapshot.catalog_ref.in_(refs))
            )
            for ref, document, diagnostics in rows.all():
                try:
                    snapshot = HarnessCatalogSnapshot.model_validate(document)
                except ValueError as exc:
                    self._log_unusable(ref, exc)
                else:
                    snapshots[ref] = (snapshot, diagnostics)
            trust_rows = await self._trust_rows(
                session, [snapshot for snapshot, _ in snapshots.values()]
            )
        for ref, (snapshot, diagnostics) in snapshots.items():
            try:
                results[ref] = self._result(snapshot, trust_rows, diagnostics)
            except (TypeError, ValueError) as exc:
                self._log_unusable(ref, exc)
        return results

    @staticmethod
    def _log_unusable(catalog_ref: str, exc: Exception) -> None:
        logger.warning(
            "Stored harness catalog %s is invalid: %s", catalog_ref, str(exc)[:500]
        )

    @staticmethod
    async def _trust_rows(
        session: Any, snapshots: Sequence[HarnessCatalogSnapshot]
    ) -> dict[str, Any]:
        """Read the current trust decisions for these snapshots' implementations."""
        from api_service.db.models import OmnigentHarnessTrustRecord as Trust

        implementations = {
            item.implementation.implementation_ref()
            for snapshot in snapshots
            for item in snapshot.harnesses
        }
        if not implementations:
            return {}
        # Columns, not entities: a borrowed session must not answer from a
        # trust decision it read earlier.
        rows = await session.execute(
            select(
                Trust.implementation_ref,
                Trust.harness_id,
                Trust.trust_state,
                Trust.created_at,
                Trust.updated_at,
            ).where(Trust.implementation_ref.in_(implementations))
        )
        return {row.implementation_ref: row for row in rows.all()}

    @staticmethod
    def _result(
        snapshot: HarnessCatalogSnapshot,
        trust_rows: Mapping[str, Any],
        diagnostics: Any,
    ) -> HarnessCatalogSyncResult:
        """Join one snapshot to the trust of its own implementations only."""
        implementations = {
            item.implementation.implementation_ref(): item.implementation
            for item in snapshot.harnesses
        }
        return HarnessCatalogSyncResult(
            snapshot=snapshot,
            trust_records=tuple(
                classify_harness_trust(
                    harnessId=trust_rows[ref].harness_id,
                    implementation=implementation,
                    trustState=TrustState(trust_rows[ref].trust_state),
                    decidedBy="catalog-repository",
                    decidedAt=trust_rows[ref].updated_at or trust_rows[ref].created_at,
                )
                for ref, implementation in implementations.items()
                if ref in trust_rows
            ),
            diagnostics=dict(diagnostics or {}),
        )

    async def latest_refs(self, endpoint_refs: Iterable[str]) -> dict[str, str]:
        """Name the newest observation of each endpoint that has one."""
        from api_service.db.models import (
            OmnigentHarnessCatalogSnapshotRecord as Snapshot,
        )

        endpoints = tuple(dict.fromkeys(endpoint_refs))
        if not endpoints:
            return {}
        # One index seek per endpoint. Ranking an endpoint's rows instead would
        # read its whole retained history on every call.
        newest = (
            select(Snapshot.catalog_ref)
            .where(Snapshot.endpoint_ref == endpoint)
            .order_by(Snapshot.observed_at.desc(), Snapshot.catalog_ref.desc())
            .limit(1)
            .scalar_subquery()
            for endpoint in endpoints
        )
        async with self._session_factory() as session:
            refs = (await session.execute(select(*newest))).one()
        return {
            endpoint: ref for endpoint, ref in zip(endpoints, refs, strict=True) if ref
        }

    async def latest(self, endpoint_ref: str) -> HarnessCatalogSyncResult | None:
        ref = (await self.latest_refs((endpoint_ref,))).get(endpoint_ref)
        return await self.load(ref) if ref else None


__all__ = [
    "DbHarnessCatalogRepository",
    "HarnessCatalogSyncResult",
    "InMemoryHarnessCatalogRepository",
    "OmnigentHarnessCatalogRepository",
    "OmnigentHarnessCatalogService",
]
