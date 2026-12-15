"""Single database/service writer for scoped repository connections (#4005).

Canonical writable authority for connections, assignments, and route
defaults.  Deployment JSON files are versioned read-only snapshots published
from these rows (or classified legacy input); this service never reads a
filesystem record as fallback policy and never prefers a stale snapshot
because the database is unavailable.

All mutations run in one database transaction together with the
metadata-only audit record.  Concurrent default/disable/assignment changes
produce one valid admitted snapshot or an explicit conflict, never a dangling
binding.  Permission checks precede candidate enumeration and mutation.
Secret bodies are never persisted here: credential configuration carries only
SecretRef locators or App refs, and raw PAT-looking values are rejected.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Callable, Never, Sequence
from urllib.parse import urlsplit

from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api_service.db.models import (
    RepositoryConnectionAssignment,
    RepositoryConnectionAuditEvent,
    RepositoryConnectionRecord,
    RepositoryRouteDefault,
)
from moonmind.security.acting_owner import current_owner_id
from moonmind.security.resource_owner import names_owner
from moonmind.workflows.executions.repository_contract import (
    DEFAULT_GIT_CONNECTION_REF,
    REPOSITORY_DENIED,
    REPOSITORY_ID_REUSE,
    REPOSITORY_POLICY_CONFLICT,
    REPOSITORY_ROUTE_AMBIGUOUS,
    REPOSITORY_ROUTE_CONFLICT,
    REPOSITORY_SETUP_REQUIRED,
    RepositoryAssignment,
    RepositoryConnection,
    RepositoryIdentity,
    RepositoryRouteError,
    ScopedRouteCandidate,
    authorize_connection_use,
    connection_caller,
    github_repository_name_from_value,
    normalize_endpoint,
    normalize_scope,
    scope_key_for,
    validate_endpoint_retarget,
    validate_scoped_connection_for_write,
)


class RepositoryConnectionConflict(RepositoryRouteError):
    """Transactional conflict mapped from a uniqueness/revision violation."""


def _forbidden_secret_shapes(config: Mapping[str, Any]) -> str | None:
    """Reject raw secret bodies in metadata-only credential configuration."""

    forbidden_keys = {"token", "pat", "password", "secret", "bearer"}
    stack: list[Any] = [config]
    while stack:
        item = stack.pop()
        if isinstance(item, Mapping):
            for key, value in item.items():
                lowered = str(key).strip().lower()
                if lowered in forbidden_keys and isinstance(value, str) and len(value) >= 8:
                    return str(key)
                stack.append(value)
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return None


def _reject_secret_extras(config: Mapping[str, Any]) -> None:
    """Enforce the metadata-only allowlist: refs carry no extra payload.

    The key denylist below cannot enumerate every field name a raw secret
    could hide under (``accessToken``, ``apiKey``, ``value``, ...), so any
    non-empty ``extra`` mapping is rejected outright: a SecretRef is exactly
    ``provider`` + ``key``, and App refs carry only their identities.
    """

    stack: list[Any] = [config]
    while stack:
        item = stack.pop()
        if isinstance(item, Mapping):
            for key, value in item.items():
                if (
                    str(key).strip().lower() == "extra"
                    and isinstance(value, Mapping)
                    and len(value) > 0
                ):
                    raise RepositoryRouteError(
                        REPOSITORY_DENIED,
                        "credential configuration must be metadata-only "
                        "(provider/key refs carry no extra payload)",
                    )
                stack.append(value)
        elif isinstance(item, (list, tuple)):
            stack.extend(item)


def _credential_config(connection: RepositoryConnection) -> dict[str, Any]:
    config = connection.credential.model_dump(by_alias=True, mode="json")
    _reject_secret_extras(config)
    offending = _forbidden_secret_shapes(config)
    if offending:
        raise RepositoryRouteError(
            REPOSITORY_DENIED,
            "credential configuration must be metadata-only (SecretRef/App refs)",
        )
    return config


def _check_credential_revision(
    *,
    stored_config: Mapping[str, Any],
    stored_revision: int,
    new_config: Mapping[str, Any],
    new_revision: int,
    endpoint_changed: bool,
) -> None:
    """Fence credential changes with an atomic monotonic revision advance.

    Bindings and capability evidence keyed by ``credential_revision`` must
    keep resolving the credential material they admitted: a changed
    configuration (or a retargeted endpoint) requires exactly one revision
    advance, while an ordinary policy edit must leave the revision
    untouched.  Anything else is a policy conflict, never a silent
    re-keying.
    """

    cred_changed = dict(new_config) != dict(stored_config)
    if cred_changed or endpoint_changed:
        if new_revision != stored_revision + 1:
            raise RepositoryRouteError(
                REPOSITORY_POLICY_CONFLICT,
                "credential or endpoint change requires exactly one "
                "credential-revision advance",
            )
    elif new_revision != stored_revision:
        raise RepositoryRouteError(
            REPOSITORY_POLICY_CONFLICT,
            "credential revision must not change without a credential "
            "or endpoint change",
        )


def _record_to_connection(record: RepositoryConnectionRecord) -> RepositoryConnection:
    credential = dict(record.credential_config)
    ownership = {
        "ownerRef": record.owner_ref,
        "scopeType": record.scope_type,
        "allowedPrincipalRefs": list(record.allowed_principal_refs or []),
    }
    if record.scope_ref is not None:
        ownership["scopeRef"] = record.scope_ref
    payload: dict[str, Any] = {
        "schemaVersion": "moonmind.repository-connection.v1",
        "id": record.connection_id,
        "provider": record.provider,
        "displayName": record.display_name,
        "endpointRef": record.endpoint_ref,
        "allowedOperations": list(record.allowed_operations or []),
        "clientPolicy": dict(record.client_policy or {}),
        "credential": credential,
        "lifecycle": record.lifecycle,
        "policyRevision": record.policy_revision,
        "credentialRevision": record.credential_revision,
        "ownership": ownership,
        "hostingService": record.hosting_service,
        "githubOwner": record.github_owner,
    }
    # Lore policy survives the persistent round-trip instead of being
    # silently dropped on restart, update, or snapshot export.
    if record.projection_policy is not None:
        payload["projection"] = dict(record.projection_policy)
    if record.merge_coordinator_policy is not None:
        payload["mergeCoordinator"] = dict(record.merge_coordinator_policy)
    return RepositoryConnection.model_validate(payload)


_GITHUB_REPOSITORY_PREFIXES = (
    "https://github.com/",
    "http://github.com/",
    "ssh://git@github.com/",
    "git@github.com:",
)


# Audit identity migration 391 records when it maps the legacy credential.
_LEGACY_DEFAULT_MIGRATION_REQUEST_ID = "migration:391:legacy-github-credential"


def _github_repository_key(value: Any) -> str:
    """Compare ``owner/name`` and GitHub remote spellings of one repository."""

    text = str(value or "").strip().lower()
    for prefix in _GITHUB_REPOSITORY_PREFIXES:
        if text.startswith(prefix):
            text = text[len(prefix) :]
            break
    return text.strip("/").removesuffix(".git")


def _github_owner_assignment(
    connection: RepositoryConnection, repository: str | None, *, routed: bool = False
) -> RepositoryAssignment | None:
    """Bind an owner grant to one canonical remote on the selected GitHub host."""
    if not getattr(connection, "github_owner", None) or not repository:
        return None
    from moonmind.auth.github_app_wiring import github_api_base_for
    from moonmind.omnigent.host_services.github_credentials import (
        normalize_github_repository_remote,
    )

    if github_api_base_for(connection.endpoint_ref) == "https://api.github.com":
        name = github_repository_name_from_value(repository).lower()
        remote = f"https://github.com/{name}.git"
    else:
        # A bare routed slug denotes github.com. A selected Enterprise token
        # can use a slug on its own host or a URL naming that host.
        if routed and "://" not in repository:
            return None
        remote = normalize_github_repository_remote(repository, endpoint=connection.endpoint_ref)
        if remote is None:
            return None
        remote = remote.lower()
        name = urlsplit(remote).path[1:].removesuffix(".git")
    if not connection.github_owner_matches(name):
        return None
    return RepositoryAssignment(
        connectionId=connection.id,
        identity=RepositoryIdentity(
            endpoint=connection.endpoint_ref, canonicalRemote=remote, displayName=name,
        ),
        revision=connection.policy_revision,
    )


def _repo_key_for(identity: RepositoryIdentity) -> str:
    if (identity.provider_repo_id or "").strip():
        return f"id:{identity.provider_repo_id.strip()}"
    return f"remote:{(identity.canonical_remote or '').strip()}"


def _assignment_to_row(
    assignment: RepositoryAssignment, *, endpoint_normalized: str
) -> RepositoryConnectionAssignment:
    identity = assignment.identity
    return RepositoryConnectionAssignment(
        connection_id=assignment.connection_id,
        endpoint_normalized=endpoint_normalized,
        repo_key=_repo_key_for(identity),
        provider_repo_id=(identity.provider_repo_id or None),
        canonical_remote=(identity.canonical_remote or None),
        display_name=identity.display_name,
        revision=assignment.revision,
        verified=assignment.verified,
    )


class RepositoryConnectionService:
    """Transactional writer; one instance per AsyncSession."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # -- internal helpers -------------------------------------------------

    async def _get_record(self, connection_id: str) -> RepositoryConnectionRecord | None:
        result = await self._session.execute(
            select(RepositoryConnectionRecord).where(
                RepositoryConnectionRecord.connection_id == connection_id
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _is_other_owners(
        record: RepositoryConnectionRecord,
        *,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> bool:
        """Whether the connection lives in an owner scope the caller is not in."""

        ownership = _record_to_connection(record).ownership
        return (
            connection_caller(
                principal_ref=principal_ref,
                principal_scope=principal_scope,
                ownership=ownership,
            )
            is None
        )

    async def _hide_other_owners(
        self,
        connection_id: str,
        *,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> None:
        """Answer a change to another owner's connection like a missing id.

        Runs before request replay, which would otherwise tell them apart. A
        workspace that is not an owner's is refused by name further on.
        """

        if principal_scope[0] == "workspace" and not names_owner(principal_scope[1]):
            return
        record = await self._get_record(connection_id)
        if record is not None and self._is_other_owners(
            record, principal_ref=principal_ref, principal_scope=principal_scope
        ):
            raise RepositoryRouteError(
                REPOSITORY_SETUP_REQUIRED, "connection not found"
            )

    async def _audit(
        self,
        *,
        request_id: str,
        actor_ref: str,
        action: str,
        connection_id: str,
        scope_type: str,
        scope_ref: str | None,
        policy_revision: int | None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        self._session.add(
            RepositoryConnectionAuditEvent(
                owner_id=await current_owner_id(),
                request_id=request_id.strip(),
                actor_ref=actor_ref.strip(),
                action=action,
                connection_id=connection_id,
                scope_type=scope_type,
                scope_ref=scope_ref,
                policy_revision=policy_revision,
                detail_json=dict(detail or {}),
            )
        )

    async def _replayed_action(
        self, *, request_id: str, action: str, connection_id: str
    ) -> bool:
        """Detect a stable-request-identity retry already recorded in this DB."""

        if not request_id.strip():
            raise RepositoryRouteError(
                REPOSITORY_SETUP_REQUIRED, "stable request identity required"
            )
        existing = (
            await self._session.execute(
                select(RepositoryConnectionAuditEvent).where(
                    RepositoryConnectionAuditEvent.owner_id
                    == await current_owner_id(),
                    RepositoryConnectionAuditEvent.request_id == request_id.strip(),
                    RepositoryConnectionAuditEvent.action == action,
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            return False
        # No hidden suffix or fallback creation: a retry reuses the exact
        # request identity; reuse of one identity for a different connection
        # is a conflict, never a new suffixed row.
        if existing.connection_id != connection_id:
            raise RepositoryRouteError(
                REPOSITORY_ROUTE_CONFLICT, "request identity already used"
            )
        return True

    def _check_use(
        self,
        *,
        record: RepositoryConnectionRecord,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
        action: str,
    ) -> RepositoryConnection:
        connection = _record_to_connection(record)
        authorize_connection_use(
            principal_ref=principal_ref,
            principal_scope=principal_scope,
            connection=connection,
            action=action,
        )
        return connection

    async def _lock_record(
        self, connection_id: str
    ) -> RepositoryConnectionRecord | None:
        """Re-read the connection row holding a write lock where supported.

        Assignment/default/retarget mutations serialize against concurrent
        removers through this parent-row lock on PostgreSQL (SELECT ... FOR
        UPDATE).  SQLite serializes writers at the database level and does
        not support FOR UPDATE, so the plain re-read applies there; the
        revision guards and uniqueness constraints still fail closed on
        conflict.
        """

        stmt = select(RepositoryConnectionRecord).where(
            RepositoryConnectionRecord.connection_id == connection_id
        )
        bind = self._session.get_bind()
        dialect_name = getattr(getattr(bind, "dialect", None), "name", "") or ""
        if dialect_name not in {"", "sqlite"}:
            stmt = stmt.with_for_update()
        return (await self._session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    def _stored_assignment(
        row: RepositoryConnectionAssignment, *, endpoint: str
    ) -> RepositoryAssignment:
        """Return the persisted assignment, never the newly submitted one."""

        return RepositoryAssignment(
            connectionId=row.connection_id,
            identity=RepositoryIdentity(
                endpoint=endpoint,
                providerRepoId=row.provider_repo_id,
                canonicalRemote=row.canonical_remote,
                displayName=row.display_name,
            ),
            revision=row.revision,
            verified=row.verified,
        )

    async def recorded_request(
        self, *, request_id: str, action: str, connection_id: str
    ) -> bool:
        """Whether this request identity already committed ``action``.

        Callers that stage dependent writes (such as a Managed Secret) check
        this first so a lost-acknowledgment retry converges on the recorded
        result instead of staging the dependency again.
        """

        return await self._replayed_action(
            request_id=request_id, action=action, connection_id=connection_id
        )

    async def require_available_connection_id(self, connection_id: str) -> None:
        """Refuse an existing or deleted ID; never suffix it into another."""

        existing = await self._get_record(connection_id)
        if existing is None:
            return
        if existing.tombstone:
            raise RepositoryRouteError(
                REPOSITORY_ID_REUSE, "connection id was deleted and cannot be reused"
            )
        raise RepositoryRouteError(
            REPOSITORY_ROUTE_CONFLICT, "connection id already exists"
        )

    async def _raise_write_conflict(
        self, connection: RepositoryConnection, action: str, cause: IntegrityError
    ) -> Never:
        await self._session.rollback()
        if connection.github_owner:
            occupied = await self._session.scalar(
                select(RepositoryConnectionRecord.connection_id).where(
                    RepositoryConnectionRecord.endpoint_normalized
                    == normalize_endpoint(connection.endpoint_ref),
                    RepositoryConnectionRecord.github_owner == connection.github_owner,
                    RepositoryConnectionRecord.owner_ref
                    == getattr(connection.ownership, "owner_ref", None),
                    RepositoryConnectionRecord.connection_id != connection.id,
                )
            )
            if occupied is not None:
                raise RepositoryConnectionConflict(
                    REPOSITORY_ROUTE_CONFLICT,
                    f"GitHub owner {connection.github_owner} is already associated "
                    "with another token.",
                ) from cause
        raise RepositoryConnectionConflict(
            REPOSITORY_ROUTE_CONFLICT, f"connection {action} conflict"
        ) from cause

    async def list_assignments(self, connection_id: str) -> list[RepositoryAssignment]:
        """Return the persisted assignments of one connection, by display name."""

        record = await self._get_record(connection_id)
        if record is None:
            return []
        rows = (
            await self._session.execute(
                select(RepositoryConnectionAssignment).where(
                    RepositoryConnectionAssignment.connection_id == connection_id
                )
            )
        ).scalars().all()
        assignments = [
            self._stored_assignment(row, endpoint=record.endpoint_ref) for row in rows
        ]
        return sorted(
            assignments, key=lambda item: item.identity.display_name.lower()
        )

    # -- connections ------------------------------------------------------

    async def create_connection(
        self,
        connection: RepositoryConnection,
        *,
        actor_ref: str,
        request_id: str,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> RepositoryConnection:
        """Create one scoped connection with its audit record, atomically."""

        validate_scoped_connection_for_write(connection)
        scope_t, scope_n = normalize_scope(
            connection.ownership.scope_type,  # type: ignore[union-attr]
            connection.ownership.scope_ref,  # type: ignore[union-attr]
        )
        # A workspace-scoped principal must not mint system connections and
        # make the credential usable across workspace scopes.
        if scope_t == "system" and principal_scope[0] != "system":
            raise RepositoryRouteError(
                REPOSITORY_DENIED, "system connections require a system principal"
            )
        if await self._replayed_action(
            request_id=request_id, action="connection.create",
            connection_id=connection.id,
        ):
            existing = await self._get_record(connection.id)
            if existing is None:
                raise RepositoryRouteError(
                    REPOSITORY_ROUTE_CONFLICT, "request identity already used"
                )
            # Request identities are idempotency keys, not bearer
            # authorization: apply the normal creation admission before
            # returning the replayed record.
            if (
                principal_ref.strip() != existing.owner_ref.strip()
                and principal_scope[0] != "system"
            ):
                raise RepositoryRouteError(REPOSITORY_DENIED, "creation not admitted")
            return _record_to_connection(existing)
        if connection.ownership is not None and (
            principal_ref.strip() != connection.ownership.owner_ref.strip()
            and principal_scope[0] != "system"
        ):
            raise RepositoryRouteError(REPOSITORY_DENIED, "creation not admitted")
        existing = await self._get_record(connection.id)
        if existing is not None:
            if existing.tombstone:
                raise RepositoryRouteError(
                    REPOSITORY_ID_REUSE, "connection id was deleted and cannot be reused"
                )
            raise RepositoryRouteError(
                REPOSITORY_ROUTE_CONFLICT, "connection id already exists"
            )
        endpoint_normalized = normalize_endpoint(connection.endpoint_ref)
        record = RepositoryConnectionRecord(
            connection_id=connection.id,
            display_name=connection.display_name,
            provider=connection.provider,
            hosting_service=connection.hosting_service or "",
            endpoint_normalized=endpoint_normalized,
            endpoint_ref=connection.endpoint_ref,
            github_owner=connection.github_owner,
            trust_bundle_ref=connection.trust_bundle_ref,
            allowed_operations=list(connection.allowed_operations),
            client_policy=connection.client_policy.model_dump(
                by_alias=True, mode="json"
            ),
            credential_config=_credential_config(connection),
            projection_policy=(
                connection.projection.model_dump(by_alias=True, mode="json")
                if connection.projection is not None
                else None
            ),
            merge_coordinator_policy=(
                connection.merge_coordinator.model_dump(by_alias=True, mode="json")
                if connection.merge_coordinator is not None
                else None
            ),
            lifecycle=connection.lifecycle,
            policy_revision=connection.policy_revision,
            credential_revision=connection.credential_revision,
            owner_ref=connection.ownership.owner_ref.strip(),  # type: ignore[union-attr]
            scope_type=scope_t,
            scope_ref=scope_n,
            allowed_principal_refs=list(
                connection.ownership.allowed_principal_refs  # type: ignore[union-attr]
            ),
        )
        self._session.add(record)
        await self._audit(
            request_id=request_id,
            actor_ref=actor_ref,
            action="connection.create",
            connection_id=connection.id,
            scope_type=scope_t,
            scope_ref=scope_n,
            policy_revision=connection.policy_revision,
        )
        try:
            await self._session.commit()
        except IntegrityError as exc:
            await self._raise_write_conflict(connection, "creation", exc)
        return connection

    async def create_github_app_connection(
        self,
        *,
        setup_service: Any,
        provider_installation: Mapping[str, Any],
        expected_app_ref: str,
        request_id: str,
        connection_id: str,
        expected_account: str = "",
        permitted_repositories: Sequence[str] = (),
        existing_by_request: Mapping[str, str] | None = None,
        # Setup-callback path (single-use state bound to the admitted interaction).
        state: str | None = None,
        installation_ref: str | None = None,
        caller_principal: str = "",
        caller_scope: tuple[str, str | None] | None = None,
        destination_connection_id: str = "",
        # Explicitly authorized operator-import path (no public self-service).
        operator_import: bool = False,
        # Connection metadata persisted through the existing writer.
        display_name: str = "GitHub App connection",
        endpoint_ref: str = "https://github.com",
        allowed_operations: Sequence[str] = ("read",),
        owner_ref: str = "",
        principal_ref: str = "",
        principal_scope: tuple[str, str | None] | None = None,
        actor_ref: str = "",
        key_ref: str | None = None,
    ) -> RepositoryConnection:
        """Enroll one verified GitHub App installation (#4022).

        Supported enrollment entry point mounted on this existing writer: the
        trusted-boundary verification in
        ``moonmind.auth.github_app_setup`` runs first (verified
        user-authorization/installation-association record, single-use state,
        replay/destination rejection), then persistence goes through
        :meth:`create_connection` with the same ``request_id`` operation
        identity, so ambiguous save retries converge on one connection.
        Shared installations are never uninstalled as cleanup.
        """

        from moonmind.auth.github_app_setup import save_verified_app_connection

        return await save_verified_app_connection(
            setup_service=setup_service,
            connection_service=self,
            request_id=request_id,
            connection_id=connection_id,
            provider_installation=provider_installation,
            expected_app_ref=expected_app_ref,
            expected_account=expected_account,
            permitted_repositories=permitted_repositories,
            existing_by_request=existing_by_request,
            state=state,
            installation_ref=installation_ref,
            caller_principal=caller_principal,
            caller_scope=caller_scope,
            destination_connection_id=destination_connection_id,
            operator_import=operator_import,
            display_name=display_name,
            endpoint_ref=endpoint_ref,
            allowed_operations=allowed_operations,
            owner_ref=owner_ref,
            principal_ref=principal_ref,
            principal_scope=principal_scope,
            actor_ref=actor_ref,
            key_ref=key_ref,
        )

    async def get_connection(
        self,
        connection_id: str,
        *,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> RepositoryConnection | None:
        """Return one recorded connection the principal may discover.

        Another owner's connection answers exactly like an id nobody holds.
        """

        record = await self._get_record((connection_id or "").strip())
        if (
            record is None
            or record.tombstone
            or self._is_other_owners(
                record, principal_ref=principal_ref, principal_scope=principal_scope
            )
        ):
            return None
        return self._check_use(
            record=record,
            principal_ref=principal_ref,
            principal_scope=principal_scope,
            action="discover",
        )

    def _manageable(
        self,
        record: RepositoryConnectionRecord,
        *,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> RepositoryConnection | None:
        """Discoverable, or a disabled connection this principal administers."""

        for action in ("discover", "edit"):
            try:
                return self._check_use(
                    record=record,
                    principal_ref=principal_ref,
                    principal_scope=principal_scope,
                    action=action,
                )
            except RepositoryRouteError:
                continue
        return None

    async def get_manageable_connection(
        self,
        connection_id: str,
        *,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> RepositoryConnection | None:
        """Return one connection for Source Control settings (#4019)."""

        record = await self._get_record((connection_id or "").strip())
        if record is None or record.tombstone:
            return None
        return self._manageable(
            record, principal_ref=principal_ref, principal_scope=principal_scope
        )

    async def list_manageable_connections(
        self,
        *,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> list[RepositoryConnection]:
        """List connections Source Control settings may show this principal."""

        rows = (
            await self._session.execute(select(RepositoryConnectionRecord))
        ).scalars().all()
        visible: list[RepositoryConnection] = []
        for record in rows:
            if record.tombstone:
                continue
            connection = self._manageable(
                record, principal_ref=principal_ref, principal_scope=principal_scope
            )
            if connection is not None:
                visible.append(connection)
        return visible

    async def update_connection(
        self,
        connection: RepositoryConnection,
        *,
        actor_ref: str,
        request_id: str,
        expected_policy_revision: int | None,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
        explicit_endpoint_revision: bool = False,
    ) -> RepositoryConnection:
        """Replace connection policy transactionally with revision compare."""

        validate_scoped_connection_for_write(connection)
        await self._hide_other_owners(
            connection.id,
            principal_ref=principal_ref,
            principal_scope=principal_scope,
        )
        if await self._replayed_action(
            request_id=request_id, action="connection.update",
            connection_id=connection.id,
        ):
            record = await self._get_record(connection.id)
            if record is None:
                raise RepositoryRouteError(
                    REPOSITORY_ROUTE_CONFLICT, "request identity already used"
                )
            # Request identities are idempotency keys, not bearer
            # authorization: re-authorize before returning replayed data.
            self._check_use(
                record=record,
                principal_ref=principal_ref,
                principal_scope=principal_scope,
                action="edit",
            )
            return _record_to_connection(record)
        record = await self._lock_record(connection.id)
        if record is None or record.tombstone:
            raise RepositoryRouteError(REPOSITORY_SETUP_REQUIRED, "connection not found")
        self._check_use(
            record=record,
            principal_ref=principal_ref,
            principal_scope=principal_scope,
            action="edit",
        )
        if expected_policy_revision is not None and (
            record.policy_revision != expected_policy_revision
        ):
            raise RepositoryRouteError(
                REPOSITORY_POLICY_CONFLICT, "stale policy revision"
            )
        validate_endpoint_retarget(
            current_endpoint=record.endpoint_normalized,
            proposed_endpoint=connection.endpoint_ref,
            explicit_revision_path=explicit_endpoint_revision
            or record.endpoint_normalized == normalize_endpoint(connection.endpoint_ref),
        )
        endpoint_normalized = normalize_endpoint(connection.endpoint_ref)
        endpoint_changed = endpoint_normalized != record.endpoint_normalized
        github_owner = None if endpoint_changed else connection.github_owner
        new_credential_config = _credential_config(connection)
        _check_credential_revision(
            stored_config=dict(record.credential_config or {}),
            stored_revision=record.credential_revision,
            new_config=new_credential_config,
            new_revision=connection.credential_revision,
            endpoint_changed=endpoint_changed,
        )
        new_policy_revision = record.policy_revision + 1
        if connection.ownership is not None:
            scope_t, scope_n = normalize_scope(
                connection.ownership.scope_type, connection.ownership.scope_ref
            )
            owner_ref = connection.ownership.owner_ref.strip()
            allowed_refs = list(connection.ownership.allowed_principal_refs)
        else:
            scope_t, scope_n = record.scope_type, record.scope_ref
            owner_ref = record.owner_ref
            allowed_refs = list(record.allowed_principal_refs or [])
        if endpoint_changed:
            # Verified assignments and defaults are keyed to the old
            # endpoint; leaving them would select the retargeted credential
            # across endpoint authorities, so they are invalidated in the
            # same transaction (defaults first for referential order).
            await self._session.execute(
                delete(RepositoryRouteDefault).where(
                    RepositoryRouteDefault.connection_id == connection.id
                )
            )
            await self._session.execute(
                delete(RepositoryConnectionAssignment).where(
                    RepositoryConnectionAssignment.connection_id == connection.id
                )
            )
        await self._audit(
            request_id=request_id,
            actor_ref=actor_ref,
            action="connection.update",
            connection_id=connection.id,
            scope_type=scope_t,
            scope_ref=scope_n,
            policy_revision=new_policy_revision,
            detail={
                "expected_revision": expected_policy_revision,
                **({"githubOwner": github_owner} if github_owner != record.github_owner else {}),
            },
        )
        # Compare-and-set on the revision read above: two sessions that both
        # passed the in-memory comparison cannot both commit, so concurrent
        # edits produce the documented conflict instead of lost updates.
        statement = (
            update(RepositoryConnectionRecord)
            .where(
                RepositoryConnectionRecord.connection_id == connection.id,
                RepositoryConnectionRecord.policy_revision == record.policy_revision,
                RepositoryConnectionRecord.tombstone.is_(False),
            )
            .values(
                display_name=connection.display_name,
                provider=connection.provider,
                hosting_service=connection.hosting_service or "",
                github_owner=github_owner,
                endpoint_normalized=endpoint_normalized,
                endpoint_ref=connection.endpoint_ref,
                trust_bundle_ref=connection.trust_bundle_ref,
                allowed_operations=list(connection.allowed_operations),
                client_policy=connection.client_policy.model_dump(
                    by_alias=True, mode="json"
                ),
                credential_config=new_credential_config,
                projection_policy=(
                    connection.projection.model_dump(by_alias=True, mode="json")
                    if connection.projection is not None
                    else None
                ),
                merge_coordinator_policy=(
                    connection.merge_coordinator.model_dump(by_alias=True, mode="json")
                    if connection.merge_coordinator is not None
                    else None
                ),
                lifecycle=connection.lifecycle,
                policy_revision=new_policy_revision,
                credential_revision=connection.credential_revision,
                owner_ref=owner_ref,
                scope_type=scope_t,
                scope_ref=scope_n,
                allowed_principal_refs=allowed_refs,
            )
        )
        try:
            updated = await self._session.execute(statement)
            if updated.rowcount != 1:
                await self._session.rollback()
                raise RepositoryRouteError(
                    REPOSITORY_POLICY_CONFLICT,
                    "concurrent policy change; retry with the current revision",
                )
            await self._session.commit()
        except IntegrityError as exc:
            await self._raise_write_conflict(connection, "update", exc)
        await self._session.refresh(record)
        return _record_to_connection(record)

    async def disable_connection(
        self,
        connection_id: str,
        *,
        actor_ref: str,
        request_id: str,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> RepositoryConnection:
        """Disable without breaking active cleanup (bindings stay, use denied)."""

        return await self._set_lifecycle(
            connection_id,
            lifecycle="disabled",
            verb="disable",
            actor_ref=actor_ref,
            request_id=request_id,
            principal_ref=principal_ref,
            principal_scope=principal_scope,
        )

    async def enable_connection(
        self,
        connection_id: str,
        *,
        actor_ref: str,
        request_id: str,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> RepositoryConnection:
        """Reactivate a disabled connection with its kept records unchanged.

        Disabling only stops new use, so the credential, assignments, and
        defaults are still the ones the operator configured; enabling admits
        them again. Deleted (tombstoned) connections stay unrecoverable.
        """

        return await self._set_lifecycle(
            connection_id,
            lifecycle="active",
            verb="enable",
            actor_ref=actor_ref,
            request_id=request_id,
            principal_ref=principal_ref,
            principal_scope=principal_scope,
        )

    async def _set_lifecycle(
        self,
        connection_id: str,
        *,
        lifecycle: str,
        verb: str,
        actor_ref: str,
        request_id: str,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> RepositoryConnection:
        action = f"connection.{verb}"
        await self._hide_other_owners(
            connection_id,
            principal_ref=principal_ref,
            principal_scope=principal_scope,
        )
        if await self._replayed_action(
            request_id=request_id, action=action, connection_id=connection_id
        ):
            record = await self._get_record(connection_id)
            if record is None:
                raise RepositoryRouteError(
                    REPOSITORY_ROUTE_CONFLICT, "request identity already used"
                )
            self._check_use(
                record=record,
                principal_ref=principal_ref,
                principal_scope=principal_scope,
                action=verb,
            )
            if record.lifecycle != lifecycle:
                # A later change replaced this request's outcome; answering
                # with the current record would report a different result.
                raise RepositoryRouteError(
                    REPOSITORY_ROUTE_CONFLICT,
                    f"connection {verb} was superseded by a later change",
                )
            return _record_to_connection(record)
        record = await self._get_record(connection_id)
        if record is None or record.tombstone:
            raise RepositoryRouteError(
                REPOSITORY_SETUP_REQUIRED, "connection not found"
            )
        self._check_use(
            record=record,
            principal_ref=principal_ref,
            principal_scope=principal_scope,
            action=verb,
        )
        record.lifecycle = lifecycle
        record.policy_revision = record.policy_revision + 1
        await self._audit(
            request_id=request_id,
            actor_ref=actor_ref,
            action=action,
            connection_id=connection_id,
            scope_type=record.scope_type,
            scope_ref=record.scope_ref,
            policy_revision=record.policy_revision,
        )
        await self._session.commit()
        await self._session.refresh(record)
        return _record_to_connection(record)

    async def delete_connection(
        self,
        connection_id: str,
        *,
        actor_ref: str,
        request_id: str,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
        has_active_bindings: Callable[[str], bool],
    ) -> None:
        """Delete only with no active bindings; tombstone blocks ID reuse.

        The binding authority check is mandatory: deletion without
        consulting the owning execution/binding authority would tombstone a
        connection while admitted work still depends on its credential, so a
        missing check fails closed instead of silently proceeding.
        """

        if has_active_bindings is None:
            raise RepositoryRouteError(
                REPOSITORY_SETUP_REQUIRED, "binding authority unavailable"
            )
        await self._hide_other_owners(
            connection_id,
            principal_ref=principal_ref,
            principal_scope=principal_scope,
        )
        if await self._replayed_action(
            request_id=request_id, action="connection.delete",
            connection_id=connection_id,
        ):
            record = await self._get_record(connection_id)
            # No connection data is returned here; a retry against an
            # already-tombstoned record stays successful, while a live
            # record still requires delete authority.
            if record is not None and not record.tombstone:
                self._check_use(
                    record=record,
                    principal_ref=principal_ref,
                    principal_scope=principal_scope,
                    action="delete",
                )
            return
        record = await self._get_record(connection_id)
        if record is None or record.tombstone:
            raise RepositoryRouteError(REPOSITORY_SETUP_REQUIRED, "connection not found")
        self._check_use(
            record=record,
            principal_ref=principal_ref,
            principal_scope=principal_scope,
            action="delete",
        )
        if has_active_bindings(connection_id):
            raise RepositoryRouteError(
                REPOSITORY_ROUTE_CONFLICT, "active bindings block deletion"
            )
        remaining = (
            await self._session.execute(
                select(RepositoryConnectionAssignment).where(
                    RepositoryConnectionAssignment.connection_id == connection_id
                )
            )
        ).scalars().all()
        if remaining:
            raise RepositoryRouteError(
                REPOSITORY_ROUTE_CONFLICT, "assignments block deletion"
            )
        defaults = (
            await self._session.execute(
                select(RepositoryRouteDefault).where(
                    RepositoryRouteDefault.connection_id == connection_id
                )
            )
        ).scalars().all()
        if defaults:
            raise RepositoryRouteError(
                REPOSITORY_ROUTE_CONFLICT, "route defaults block deletion"
            )
        record.lifecycle = "deleted"
        record.tombstone = True
        record.github_owner = None
        record.policy_revision = record.policy_revision + 1
        await self._audit(
            request_id=request_id,
            actor_ref=actor_ref,
            action="connection.delete",
            connection_id=connection_id,
            scope_type=record.scope_type,
            scope_ref=record.scope_ref,
            policy_revision=record.policy_revision,
        )
        await self._session.commit()

    # -- assignments ------------------------------------------------------

    async def set_assignment(
        self,
        assignment: RepositoryAssignment,
        *,
        actor_ref: str,
        request_id: str,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> RepositoryAssignment:
        """Create or replace one assignment atomically with audit."""

        await self._hide_other_owners(
            assignment.connection_id,
            principal_ref=principal_ref,
            principal_scope=principal_scope,
        )
        if await self._replayed_action(
            request_id=request_id, action="assignment.set",
            connection_id=assignment.connection_id,
        ):
            record = await self._get_record(assignment.connection_id)
            if record is None:
                raise RepositoryRouteError(
                    REPOSITORY_ROUTE_CONFLICT, "request identity already used"
                )
            self._check_use(
                record=record,
                principal_ref=principal_ref,
                principal_scope=principal_scope,
                action="attach",
            )
            # Return the persisted assignment, never the newly submitted
            # one: a reused request identity for a different repository
            # must not grant authority that does not exist.
            endpoint_normalized = normalize_endpoint(assignment.identity.endpoint)
            stored = (
                await self._session.execute(
                    select(RepositoryConnectionAssignment).where(
                        RepositoryConnectionAssignment.connection_id
                        == assignment.connection_id,
                        RepositoryConnectionAssignment.endpoint_normalized
                        == endpoint_normalized,
                        RepositoryConnectionAssignment.repo_key
                        == _repo_key_for(assignment.identity),
                    )
                )
            ).scalar_one_or_none()
            if stored is None:
                raise RepositoryRouteError(
                    REPOSITORY_ROUTE_CONFLICT, "request identity already used"
                )
            return self._stored_assignment(
                stored, endpoint=assignment.identity.endpoint
            )
        record = await self._lock_record(assignment.connection_id)
        if record is None or record.tombstone:
            raise RepositoryRouteError(REPOSITORY_SETUP_REQUIRED, "connection not found")
        self._check_use(
            record=record,
            principal_ref=principal_ref,
            principal_scope=principal_scope,
            action="attach",
        )
        if record.lifecycle != "active":
            raise RepositoryRouteError(REPOSITORY_DENIED, "connection is not active")
        endpoint_normalized = normalize_endpoint(assignment.identity.endpoint)
        if endpoint_normalized != record.endpoint_normalized:
            raise RepositoryRouteError(
                REPOSITORY_DENIED, "assignment endpoint must match the connection"
            )
        if assignment.broad_rule:
            raise RepositoryRouteError(
                REPOSITORY_SETUP_REQUIRED, "broad rules need explicit grant"
            )
        if not assignment.verified:
            raise RepositoryRouteError(
                REPOSITORY_SETUP_REQUIRED, "unverified assignments grant nothing"
            )
        existing = (
            await self._session.execute(
                select(RepositoryConnectionAssignment).where(
                    RepositoryConnectionAssignment.connection_id
                    == assignment.connection_id,
                    RepositoryConnectionAssignment.endpoint_normalized
                    == endpoint_normalized,
                    RepositoryConnectionAssignment.repo_key
                    == _repo_key_for(assignment.identity),
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            self._session.add(
                _assignment_to_row(assignment, endpoint_normalized=endpoint_normalized)
            )
            stored_revision = assignment.revision
        else:
            # Compare-and-set on the submitted revision: concurrent editors
            # of the same row conflict instead of silently replacing
            # the identity the other edit verified.
            replaced = await self._session.execute(
                update(RepositoryConnectionAssignment)
                .where(
                    RepositoryConnectionAssignment.id == existing.id,
                    RepositoryConnectionAssignment.revision == assignment.revision,
                )
                .values(
                    provider_repo_id=assignment.identity.provider_repo_id,
                    canonical_remote=assignment.identity.canonical_remote,
                    display_name=assignment.identity.display_name,
                    revision=assignment.revision + 1,
                    verified=assignment.verified,
                )
            )
            if replaced.rowcount != 1:
                await self._session.rollback()
                raise RepositoryRouteError(
                    REPOSITORY_POLICY_CONFLICT,
                    "concurrent assignment change; retry with the current revision",
                )
            stored_revision = assignment.revision + 1
        await self._audit(
            request_id=request_id,
            actor_ref=actor_ref,
            action="assignment.set",
            connection_id=assignment.connection_id,
            scope_type=record.scope_type,
            scope_ref=record.scope_ref,
            policy_revision=record.policy_revision,
            detail={
                "repo_key": _repo_key_for(assignment.identity),
                "revision": stored_revision,
            },
        )
        try:
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            raise RepositoryConnectionConflict(
                REPOSITORY_ROUTE_CONFLICT, "assignment conflict"
            ) from exc
        return assignment.model_copy(update={"revision": stored_revision})

    async def remove_assignment(
        self,
        *,
        connection_id: str,
        identity: RepositoryIdentity,
        actor_ref: str,
        request_id: str,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> None:
        """Remove one assignment; never leaves a dangling default binding."""

        await self._hide_other_owners(
            connection_id,
            principal_ref=principal_ref,
            principal_scope=principal_scope,
        )
        if await self._replayed_action(
            request_id=request_id, action="assignment.remove",
            connection_id=connection_id,
        ):
            record = await self._get_record(connection_id)
            if record is not None and not record.tombstone:
                self._check_use(
                    record=record,
                    principal_ref=principal_ref,
                    principal_scope=principal_scope,
                    action="detach",
                )
            return
        record = await self._lock_record(connection_id)
        if record is None or record.tombstone:
            raise RepositoryRouteError(REPOSITORY_SETUP_REQUIRED, "connection not found")
        self._check_use(
            record=record,
            principal_ref=principal_ref,
            principal_scope=principal_scope,
            action="detach",
        )
        endpoint_normalized = normalize_endpoint(identity.endpoint)
        repo_key = _repo_key_for(identity)
        # A removed assignment must not leave a dangling default binding:
        # defaults are removed first for referential order, in the same
        # transaction as the assignment delete.
        await self._session.execute(
            delete(RepositoryRouteDefault).where(
                RepositoryRouteDefault.connection_id == connection_id,
                RepositoryRouteDefault.endpoint_normalized == endpoint_normalized,
                RepositoryRouteDefault.repo_key == repo_key,
            )
        )
        await self._session.execute(
            delete(RepositoryConnectionAssignment).where(
                RepositoryConnectionAssignment.connection_id == connection_id,
                RepositoryConnectionAssignment.endpoint_normalized
                == endpoint_normalized,
                RepositoryConnectionAssignment.repo_key == repo_key,
            )
        )
        await self._audit(
            request_id=request_id,
            actor_ref=actor_ref,
            action="assignment.remove",
            connection_id=connection_id,
            scope_type=record.scope_type,
            scope_ref=record.scope_ref,
            policy_revision=record.policy_revision,
            detail={"repo_key": repo_key},
        )
        await self._session.commit()

    # -- route defaults ---------------------------------------------------

    async def set_route_default(
        self,
        *,
        scope_type: str,
        scope_ref: str | None,
        identity: RepositoryIdentity,
        capability_bundle: Sequence[str],
        connection_id: str,
        actor_ref: str,
        request_id: str,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> None:
        """Replace the default for one route key transactionally."""

        await self._hide_other_owners(
            connection_id,
            principal_ref=principal_ref,
            principal_scope=principal_scope,
        )
        if await self._replayed_action(
            request_id=request_id, action="route_default.set",
            connection_id=connection_id,
        ):
            record = await self._get_record(connection_id)
            if record is not None and not record.tombstone:
                self._check_use(
                    record=record,
                    principal_ref=principal_ref,
                    principal_scope=principal_scope,
                    action="edit",
                )
            return
        bundle = ",".join(
            sorted(
                {
                    str(op).strip().lower()
                    for op in capability_bundle
                    if str(op).strip()
                }
            )
        )
        if not bundle:
            raise RepositoryRouteError(
                REPOSITORY_SETUP_REQUIRED, "empty capability bundle"
            )
        norm_scope_t, norm_scope_n = normalize_scope(scope_type, scope_ref)
        # The connection use-check alone never authorizes the requested
        # default scope: a principal admitted to a shared connection must
        # not plant defaults for another workspace (or system) scope.
        if principal_scope[0] != "system":
            p_scope_t, p_scope_n = normalize_scope(
                principal_scope[0], principal_scope[1]
            )
            if (norm_scope_t, norm_scope_n) != (p_scope_t, p_scope_n):
                raise RepositoryRouteError(
                    REPOSITORY_DENIED,
                    "route default scope must match the principal scope",
                )
        scope_key = scope_key_for(scope_type, scope_ref)
        record = await self._lock_record(connection_id)
        if record is None or record.tombstone:
            raise RepositoryRouteError(REPOSITORY_SETUP_REQUIRED, "connection not found")
        self._check_use(
            record=record,
            principal_ref=principal_ref,
            principal_scope=principal_scope,
            action="edit",
        )
        if record.lifecycle != "active":
            raise RepositoryRouteError(REPOSITORY_DENIED, "connection is not active")
        endpoint_normalized = normalize_endpoint(identity.endpoint)
        repo_key = _repo_key_for(identity)
        assignment = (
            await self._session.execute(
                select(RepositoryConnectionAssignment).where(
                    RepositoryConnectionAssignment.connection_id == connection_id,
                    RepositoryConnectionAssignment.endpoint_normalized
                    == endpoint_normalized,
                    RepositoryConnectionAssignment.repo_key == repo_key,
                )
            )
        ).scalar_one_or_none()
        if assignment is None or not assignment.verified:
            raise RepositoryRouteError(
                REPOSITORY_SETUP_REQUIRED, "default needs a verified assignment"
            )
        existing = (
            await self._session.execute(
                select(RepositoryRouteDefault).where(
                    RepositoryRouteDefault.scope_key == scope_key,
                    RepositoryRouteDefault.endpoint_normalized == endpoint_normalized,
                    RepositoryRouteDefault.repo_key == repo_key,
                    RepositoryRouteDefault.capability_bundle == bundle,
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            self._session.add(
                RepositoryRouteDefault(
                    scope_type=norm_scope_t,
                    scope_ref=norm_scope_n,
                    scope_key=scope_key,
                    endpoint_normalized=endpoint_normalized,
                    repo_key=repo_key,
                    capability_bundle=bundle,
                    connection_id=connection_id,
                    policy_revision=record.policy_revision,
                    request_id=request_id.strip(),
                )
            )
        else:
            existing.connection_id = connection_id
            existing.policy_revision = record.policy_revision
            existing.request_id = request_id.strip()
        await self._audit(
            request_id=request_id,
            actor_ref=actor_ref,
            action="route_default.set",
            connection_id=connection_id,
            scope_type=norm_scope_t,
            scope_ref=norm_scope_n,
            policy_revision=record.policy_revision,
            detail={"repo_key": repo_key, "bundle": bundle},
        )
        # Re-validate the assignment in the same transaction immediately
        # before commit: a concurrent remover that committed after the first
        # read (and after the parent-row lock on backends without row
        # locking) must turn this into a refusal, never a dangling default.
        assignment = (
            await self._session.execute(
                select(RepositoryConnectionAssignment).where(
                    RepositoryConnectionAssignment.connection_id == connection_id,
                    RepositoryConnectionAssignment.endpoint_normalized
                    == endpoint_normalized,
                    RepositoryConnectionAssignment.repo_key == repo_key,
                )
            )
        ).scalar_one_or_none()
        if assignment is None or not assignment.verified:
            await self._session.rollback()
            raise RepositoryRouteError(
                REPOSITORY_ROUTE_CONFLICT,
                "assignment changed while committing the default",
            )
        try:
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            raise RepositoryConnectionConflict(
                REPOSITORY_ROUTE_CONFLICT, "concurrent default change conflict"
            ) from exc

    # -- reads (no filesystem fallback) -----------------------------------

    async def list_admitted_routes(
        self,
        *,
        identity: RepositoryIdentity,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> list[tuple[RepositoryConnection, RepositoryAssignment]]:
        """Enumerate candidates only after authorization (no secret bodies)."""

        endpoint_normalized = normalize_endpoint(identity.endpoint)
        repo_key = _repo_key_for(identity)
        rows = (
            await self._session.execute(
                select(RepositoryConnectionAssignment).where(
                    RepositoryConnectionAssignment.endpoint_normalized
                    == endpoint_normalized,
                    RepositoryConnectionAssignment.repo_key == repo_key,
                )
            )
        ).scalars().all()
        admitted: list[tuple[RepositoryConnection, RepositoryAssignment]] = []
        for row in rows:
            record = await self._get_record(row.connection_id)
            if record is None or record.tombstone:
                continue
            try:
                connection = self._check_use(
                    record=record,
                    principal_ref=principal_ref,
                    principal_scope=principal_scope,
                    action="use",
                )
            except RepositoryRouteError:
                # Denied candidates are filtered without metadata leakage.
                continue
            admitted.append(
                (
                    connection,
                    RepositoryAssignment(
                        connectionId=row.connection_id,
                        identity=RepositoryIdentity(
                            endpoint=identity.endpoint,
                            providerRepoId=row.provider_repo_id,
                            canonicalRemote=row.canonical_remote,
                            displayName=row.display_name,
                        ),
                        revision=row.revision,
                        verified=row.verified,
                    ),
                )
            )
        # Owner routes use a concrete canonical remote. A display alias alone
        # cannot attach that grant to an arbitrary provider repository ID.
        if identity.canonical_remote and not any(a.verified for _, a in admitted):
            candidates = await self.launch_candidates(
                identity.canonical_remote,
                principal_ref=principal_ref,
                principal_scope=principal_scope,
            )
            admitted.extend(
                (candidate.connection, candidate.assignment)
                for candidate in candidates
                if candidate.assignment.identity.route_id() == identity.route_id()
            )
        return admitted

    async def launch_assignment(
        self, connection: RepositoryConnection, repository: str | None
    ) -> RepositoryAssignment:
        """Return the assignment that admits an explicitly selected connection.

        An exact assignment takes priority over the connection's GitHub owner.
        A migrated deployment default can also serve an explicitly named
        repository until the operator scopes it for the first time.
        """

        try:
            return await self._recorded_launch_assignment(connection, repository)
        except RepositoryRouteError as exc:
            name = github_repository_name_from_value(repository)
            if (
                exc.code != REPOSITORY_SETUP_REQUIRED
                or not name
                or not await self._is_unscoped_migrated_default(connection)
            ):
                raise
        endpoint = connection.endpoint_ref
        return RepositoryAssignment(
            connectionId=connection.id,
            identity=RepositoryIdentity(
                endpoint=endpoint,
                canonicalRemote=f"{endpoint.rstrip('/')}/{name}.git",
                displayName=name,
            ),
        )

    async def admit_selected_use(
        self,
        connection_ref: str,
        repository: str,
        *,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> dict[str, Any]:
        """Admit an explicitly selected connection for later use by one run.

        The active connection must admit the principal and match the repository
        by assignment or GitHub owner. Activities acting for the run recheck
        that recorded grant with its original principal.
        """

        connection = await self.get_connection(
            connection_ref, principal_ref=principal_ref, principal_scope=principal_scope
        )
        if connection is None:
            raise RepositoryRouteError(
                REPOSITORY_SETUP_REQUIRED,
                f"repository connection {connection_ref} is not recorded",
            )
        assignment = await self._recorded_launch_assignment(connection, repository)
        scope_type, scope_ref = normalize_scope(*principal_scope)
        return {
            "connectionRef": connection.id,
            "repository": repository,
            "principalRef": principal_ref,
            "scopeType": scope_type,
            "scopeRef": scope_ref,
            "providerRepoId": assignment.identity.provider_repo_id,
            "assignmentRevision": assignment.revision,
        }

    async def admitted_selected_connection(
        self, admission: Mapping[str, Any]
    ) -> RepositoryConnection:
        """Reload the connection and repository ``admit_selected_use`` admitted.

        The connection must still admit the recorded principal and be active,
        and the assignment must be the one admitted: a retargeted or changed
        assignment needs a new admission.
        """

        connection_ref = str(admission.get("connectionRef") or "")
        repository = str(admission.get("repository") or "")
        connection = await self.get_connection(
            connection_ref,
            principal_ref=str(admission.get("principalRef") or ""),
            principal_scope=(
                str(admission.get("scopeType") or ""),
                admission.get("scopeRef"),
            ),
        )
        if connection is None:
            raise RepositoryRouteError(
                REPOSITORY_DENIED,
                f"repository connection {connection_ref} is no longer recorded",
            )
        assignment = await self._recorded_launch_assignment(connection, repository)
        if (assignment.identity.provider_repo_id or None) != (
            admission.get("providerRepoId") or None
        ) or assignment.revision != admission.get("assignmentRevision"):
            raise RepositoryRouteError(
                REPOSITORY_DENIED,
                f"assignment of {repository} to {connection_ref} changed after "
                "admission; submit the work again to re-admit it",
            )
        return connection

    async def _is_unscoped_migrated_default(
        self, connection: RepositoryConnection
    ) -> bool:
        """Whether migration 391's mapping has never been explicitly scoped.

        The migration writes its ``connection.create`` audit identity only
        when the default row is its own mapping; it keeps an operator's
        existing row without one.
        """

        if connection.id != DEFAULT_GIT_CONNECTION_REF or connection.github_owner:
            return False
        migrated = (
            await self._session.execute(
                select(RepositoryConnectionAuditEvent.id).where(
                    RepositoryConnectionAuditEvent.connection_id == connection.id,
                    RepositoryConnectionAuditEvent.request_id
                    == _LEGACY_DEFAULT_MIGRATION_REQUEST_ID,
                    RepositoryConnectionAuditEvent.action == "connection.create",
                )
            )
        ).first()
        if migrated is None:
            return False
        # Explicit assignment management permanently replaces the migration's
        # unscoped bootstrap. Removing the final grant must not restore it.
        scoped = (
            await self._session.execute(
                select(RepositoryConnectionAuditEvent.id).where(
                    RepositoryConnectionAuditEvent.connection_id == connection.id,
                    or_(
                        RepositoryConnectionAuditEvent.action.in_(
                            ("assignment.set", "assignment.remove")
                        ),
                        RepositoryConnectionAuditEvent.detail_json["githubOwner"]
                        .as_string().is_not(None),
                    ),
                )
            )
        ).first()
        if scoped is not None:
            return False
        assigned = (
            await self._session.execute(
                select(RepositoryConnectionAssignment.id).where(
                    RepositoryConnectionAssignment.connection_id == connection.id
                )
            )
        ).first()
        return assigned is None

    async def _recorded_launch_assignment(
        self, connection: RepositoryConnection, repository: str | None
    ) -> RepositoryAssignment:
        """Resolve an exact assignment or bind the token's owner grant to this repo."""
        assignment = await self._exact_launch_assignment(connection, repository)
        if assignment is None:
            assignment = _github_owner_assignment(connection, repository)
        if assignment is None:
            raise RepositoryRouteError(
                REPOSITORY_SETUP_REQUIRED,
                f"repository connection {connection.id} is not assigned to "
                f"{repository or 'an unnamed repository'}. "
                "Check its repository or GitHub owner association.",
            )
        return assignment

    async def _exact_launch_assignment(
        self, connection: RepositoryConnection, repository: str | None
    ) -> RepositoryAssignment | None:
        """Return the verified recorded assignment for a launch's repository.

        A launch names its repository (``owner/name`` or a remote URL), not a
        provider ID, so it is matched against each assignment's recorded name
        or canonical remote. Permissions are inherited from the connection.
        No match, or a name shared by several assignments, admits nothing.
        """

        # Explicit Enterprise selection has an origin authority. Compare URL
        # and slug aliases only on that trusted origin; global routing remains
        # unchanged and cannot infer a hosting provider from an arbitrary URL.
        from moonmind.auth.github_app_wiring import github_api_base_for
        from moonmind.omnigent.host_services.github_credentials import (
            normalize_github_repository_remote,
        )

        enterprise = (
            connection.provider == "git"
            and getattr(connection, "hosting_service", None) == "github"
            and github_api_base_for(connection.endpoint_ref) != "https://api.github.com"
        )

        def selected_key(value):
            if not enterprise:
                return _github_repository_key(value)
            remote = normalize_github_repository_remote(value, endpoint=connection.endpoint_ref)
            return remote.casefold() if remote else ""

        wanted = selected_key(repository)
        rows = (
            await self._session.execute(
                select(RepositoryConnectionAssignment).where(
                    RepositoryConnectionAssignment.connection_id == connection.id,
                    RepositoryConnectionAssignment.verified.is_(True),
                )
            )
        ).scalars().all()
        matches = [
            row
            for row in rows
            if wanted
            and wanted
            in {
                selected_key(row.canonical_remote or row.display_name)
                if enterprise else _github_repository_key(row.display_name),
                selected_key(row.canonical_remote),
            }
        ]
        if not matches:
            return None
        if len(matches) > 1:
            raise RepositoryRouteError(
                REPOSITORY_ROUTE_AMBIGUOUS,
                f"several assignments of repository connection {connection.id} "
                f"match {repository}",
            )
        return self._stored_assignment(matches[0], endpoint=connection.endpoint_ref)

    async def launch_candidates(
        self,
        repository: str,
        *,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> list[ScopedRouteCandidate]:
        """Read permitted recorded routes for a launch, without probing secrets."""
        from moonmind.auth.bound_acquisition import BoundAccessError

        connections = await self.export_snapshot_connections(
            principal_ref=principal_ref,
            principal_scope=principal_scope,
        )
        exact_candidates = []
        owner_candidates = []
        for connection in connections:
            # A GitLab project is used only through its selected connection,
            # never routed by a GitHub-style repository name.
            if (
                connection.lifecycle != "active"
                or connection.hosting_service == "generic_git"
            ):
                continue
            try:
                assignment = await self._exact_launch_assignment(connection, repository)
                if assignment is not None:
                    exact_candidates.append(
                        ScopedRouteCandidate(connection=connection, assignment=assignment)
                    )
                    continue
                assignment = _github_owner_assignment(connection, repository, routed=True)
                if assignment is not None:
                    owner_candidates.append(
                        ScopedRouteCandidate(connection=connection, assignment=assignment)
                    )
            except BoundAccessError:
                # A revoked endpoint is ineligible for routing, not a failure
                # of unrelated connections. Explicit selection still raises.
                continue
            except RepositoryRouteError as exc:
                if exc.code == REPOSITORY_SETUP_REQUIRED:
                    continue
                raise
        # Keep an explicitly assigned repository on its existing connection.
        return exact_candidates or owner_candidates

    async def routed_connection_ref(
        self,
        repository: str,
        *,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> str | None:
        """Return the unique repository assignment or matching owner connection.

        ``None`` when no permitted connection is assigned or several are, so
        the caller keeps its own default instead of guessing.
        """

        candidates = await self.launch_candidates(
            repository, principal_ref=principal_ref, principal_scope=principal_scope
        )
        refs = {candidate.connection.id for candidate in candidates}
        return next(iter(refs)) if len(refs) == 1 else None

    async def lore_projection_owner(self, repository: str) -> str | None:
        """Return the Lore connection whose review projection is this GitHub repo.

        A projected repository holds derived review state, so publishing to it
        directly would bypass the authoritative Lore owner. Every Lore
        connection that is not deleted counts, whoever may use it.
        """

        wanted = _github_repository_key(repository)
        if not wanted:
            return None
        rows = (
            await self._session.execute(
                select(RepositoryConnectionRecord).where(
                    RepositoryConnectionRecord.provider == "lore"
                )
            )
        ).scalars().all()
        for record in rows:
            projection = dict(record.projection_policy or {})
            if (
                not record.tombstone
                and record.lifecycle != "deleted"
                and projection.get("provider") == "github"
                and _github_repository_key(projection.get("repository")) == wanted
            ):
                return record.connection_id
        return None

    async def export_snapshot_connections(
        self,
        *,
        principal_ref: str,
        principal_scope: tuple[str, str | None],
    ) -> list[RepositoryConnection]:
        """Export metadata-only connections the principal may discover."""

        rows = (
            await self._session.execute(select(RepositoryConnectionRecord))
        ).scalars().all()
        visible: list[RepositoryConnection] = []
        for record in rows:
            if record.tombstone:
                continue
            try:
                visible.append(
                    self._check_use(
                        record=record,
                        principal_ref=principal_ref,
                        principal_scope=principal_scope,
                        action="discover",
                    )
                )
            except RepositoryRouteError:
                continue
        return visible


__all__ = ["RepositoryConnectionConflict", "RepositoryConnectionService"]
