"""Execution-time drain gate for dropping the retired Manifest registry.

Alembic revisions ``376_drop_manifest_registry_4192`` and
``381_manifest_drain_audit_4191`` import the three functions below before the
``manifest`` table is dropped. A populated or unobservable table is refused
until the operator binds the row count of a verified ``pg_dump`` snapshot to
an explicit approval.

This module depends on the standard library only and lives in the
lightweight ``moonmind.gates`` namespace (whose ``__init__`` chain imports
nothing) so migrations can import it without pulling Temporal, database, or
settings dependencies. Do not add heavy imports here and do not re-export
this module through a heavy package ``__init__``.
"""

from __future__ import annotations

import os

#: Forward migration that drops the registry.
DROP_REVISION = "376_drop_manifest_registry_4192"

#: Operator approval switch consulted by the forward drop migration at
#: execution time. A populated ``manifest`` table refuses to drop unless this
#: environment variable carries the approved value; an empty table (fresh
#: install) proceeds without approval. The switch names the existing
#: migration locking/versioning path — concurrent migrators stay serialized
#: by Alembic's transactional DDL — and never imports removed runtime
#: modules.
DRAIN_APPROVAL_ENV_VAR = "MOONMIND_MANIFEST_REGISTRY_DRAIN_APPROVED"

#: Exact approved value for :data:`DRAIN_APPROVAL_ENV_VAR`.
DRAIN_APPROVAL_VALUE = "1"

#: Operator-supplied verified export row count bound to the drain approval.
#: ``require_registry_drop_approval`` refuses a bare ``approved=True`` for a
#: populated or unobservable table unless this variable carries the verified
#: export's row count and it matches the live pre-drop count, so a stale
#: approval or rows inserted/changed after the snapshot cannot authorize the
#: drop.
DRAIN_EXPORT_ROW_COUNT_ENV_VAR = "MOONMIND_MANIFEST_REGISTRY_EXPORT_ROW_COUNT"

#: What a refused drop asks the operator to do, using only ``pg_dump`` and
#: ``psql`` from the deployment's own PostgreSQL tooling.
_PRESERVE_THEN_APPROVE = (
    "after writers stop, snapshot the manifest table with a single-transaction "
    "pg_dump into operator-owned protected storage, restore it into an "
    "isolated database with psql and count its rows, then re-run with "
    f"{DRAIN_APPROVAL_ENV_VAR}={DRAIN_APPROVAL_VALUE} and "
    f"{DRAIN_EXPORT_ROW_COUNT_ENV_VAR}=<verified row count>."
)


def is_drain_approved(environ: dict[str, str] | None = None) -> bool:
    """Return True when the operator approved destructive registry removal.

    Approval is explicit and out-of-band: the operator exports and verifies
    the protected snapshot, then sets :data:`DRAIN_APPROVAL_ENV_VAR` to
    :data:`DRAIN_APPROVAL_VALUE` for the single migration invocation.
    Anything else (missing, blank, or any other value) is not approval.
    """
    source = environ if environ is not None else os.environ
    return str(source.get(DRAIN_APPROVAL_ENV_VAR, "")).strip() == DRAIN_APPROVAL_VALUE


def read_drain_export_row_count(
    environ: dict[str, str] | None = None,
) -> int | None:
    """Read the verified export row count bound to the drain approval.

    Returns the integer from :data:`DRAIN_EXPORT_ROW_COUNT_ENV_VAR`, or
    ``None`` when missing/unparseable so callers fail closed instead of
    treating an unbound approval as sufficient.
    """
    source = environ if environ is not None else os.environ
    raw = str(source.get(DRAIN_EXPORT_ROW_COUNT_ENV_VAR, "")).strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def require_registry_drop_approval(
    *,
    manifest_row_count: int | None,
    approved: bool,
    export_row_count: int | None = None,
    export_verified: bool = False,
    environ: dict[str, str] | None = None,
) -> None:
    """Enforce the migration-execution drain gate for the forward drop.

    The Alembic ``upgrade()`` calls this before dropping. Fresh installs (zero rows) proceed without
    approval. A populated or unobservable table requires both explicit
    operator approval AND the verified export evidence bound to that
    approval: ``export_verified`` must be true and ``export_row_count``
    must be present, matching the live ``manifest_row_count`` when the
    live count is observable. A bare ``approved=True`` with no export
    evidence, or with a count that disagrees with the live set, raises
    ``RuntimeError`` instead of silently dropping unpreserved rows. When
    ``export_row_count``/``export_verified`` are omitted, the approval
    binding is read from the environment
    (:data:`DRAIN_EXPORT_ROW_COUNT_ENV_VAR`; verified is implied by the
    approval workflow only when an explicit count is bound).
    """
    if manifest_row_count is not None and manifest_row_count <= 0:
        return
    bound_export_count = export_row_count
    bound_verified = export_verified
    if bound_export_count is None and environ is not None:
        bound_export_count = read_drain_export_row_count(environ)
        # An explicitly bound count implies the operator completed the
        # verified-export workflow for this invocation; without a bound
        # count there is no evidence to imply.
        bound_verified = bound_verified or bound_export_count is not None
    if approved:
        if not bound_verified or bound_export_count is None:
            raise RuntimeError(
                f"{DROP_REVISION} refused: drain approval is not bound to a "
                f"verified export; {_PRESERVE_THEN_APPROVE} A stale approval "
                "or rows changed after the snapshot must never authorize the "
                "drop."
            )
        if manifest_row_count is not None and bound_export_count != manifest_row_count:
            raise RuntimeError(
                f"{DROP_REVISION} refused: live manifest row count "
                f"({manifest_row_count}) disagrees with the verified export "
                f"({bound_export_count}); re-snapshot consistently after "
                "stopping writers, re-verify, and re-approve before dropping."
            )
        return
    if manifest_row_count is None:
        raise RuntimeError(
            f"{DROP_REVISION} refused: manifest registry row count is "
            f"unobservable; {_PRESERVE_THEN_APPROVE} Concurrent migrators stay "
            "serialized by existing migration locking/versioning."
        )
    raise RuntimeError(
        f"{DROP_REVISION} refused: manifest registry still holds "
        f"{manifest_row_count} row(s); {_PRESERVE_THEN_APPROVE} Concurrent "
        "migrators stay serialized by existing migration locking/versioning."
    )
