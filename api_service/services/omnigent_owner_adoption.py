"""Transactional identity and adoption foundation (not wired to live admission).

Only a verified designated administrator can adopt. Caller owns the
transaction and must finish/quiesce native schedules and provider volume
migration before a future live admission path may invoke it.
"""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api_service.db.models import (
    ManagedAgentProviderProfile,
    ManagedSecret,
    OmnigentAccountIdentity,
    OmnigentOwnerAdoption,
    RecurringWorkflowDefinition,
    RepositoryConnectionRecord,
    RepositoryRouteDefault,
    SecretInvalidationOutbox,
    SecretMutationReceipt,
    SettingsOverride,
)
from api_service.services.omnigent_session_bridge import SessionIdentity
from moonmind.security.operator_admission import OperatorAdmissionError
from moonmind.security.resource_owner import OPERATOR_OWNER_ID

_OWNER_SETTINGS = (
    "integrations.github.token_ref",
    "workflow.default_provider_profile_ref",
)


async def resolve_owner(session: AsyncSession, identity: SessionIdentity) -> str:
    """Serialize identity resolution using the migration-seeded singleton.

    It also prevents an identity mapping and retirement/adoption racing each
    other. An account recreated with the same timestamp after retirement gets
    a fresh owner. No caller-provided ownership or administrator flag is stored.
    """
    lock = await session.scalar(
        select(OmnigentOwnerAdoption)
        .where(OmnigentOwnerAdoption.id == 1)
        .with_for_update()
    )
    if lock is None:
        raise OperatorAdmissionError("unavailable", "Account owner schema unavailable")
    row = await session.scalar(
        select(OmnigentAccountIdentity).where(
            OmnigentAccountIdentity.upstream_id == identity.upstream_id,
            OmnigentAccountIdentity.upstream_created_at == identity.created_at,
            OmnigentAccountIdentity.retired_at.is_(None),
        )
    )
    if row is None:
        row = OmnigentAccountIdentity(
            owner_id=str(uuid4()),
            upstream_id=identity.upstream_id,
            upstream_created_at=identity.created_at,
        )
        session.add(row)
        await session.flush()
    if row.removal_pending_at is not None:
        raise OperatorAdmissionError("auth_invalid")
    return row.owner_id


async def adopt_operator_metadata(
    session: AsyncSession,
    identity: SessionIdentity,
    *,
    designated_upstream_id: str,
    designated_created_at: int,
) -> str:
    """Move account-free metadata, once, in the caller's transaction.

    Does not move credentials on disk, replay native schedules, authorize old
    system work, or activate login. Refuses any enabled native schedule or
    provider profile with a legacy volume because those need independent
    quiescence and isolated qualification, not a metadata-only reassignment.
    """
    if (
        not identity.is_admin
        or identity.upstream_id != designated_upstream_id
        or identity.created_at != designated_created_at
    ):
        raise OperatorAdmissionError("auth_invalid")
    async with session.begin_nested():
        owner = await resolve_owner(session, identity)
        receipt = await session.get(OmnigentOwnerAdoption, 1)
        if receipt is None:
            raise OperatorAdmissionError("unavailable")
        if receipt.adopter_owner_id == owner:
            return owner
        if receipt.adopter_owner_id is not None:
            raise OperatorAdmissionError("unavailable", "Operator already adopted")
        if await session.scalar(
            select(ManagedAgentProviderProfile.profile_id)
            .where(
                ManagedAgentProviderProfile.owner_id == OPERATOR_OWNER_ID,
                ManagedAgentProviderProfile.volume_ref.is_not(None),
            )
            .limit(1)
        ):
            raise OperatorAdmissionError(
                "unavailable", "Provider volume migration required"
            )
        if await session.scalar(
            select(RecurringWorkflowDefinition.id)
            .where(
                RecurringWorkflowDefinition.owner_id == OPERATOR_OWNER_ID,
                RecurringWorkflowDefinition.temporal_schedule_id.is_not(None),
            )
            .limit(1)
        ):
            raise OperatorAdmissionError(
                "unavailable", "Native schedule migration required"
            )
        # Direct UPDATE never selects the encrypted value.
        for model in (
            ManagedSecret,
            SecretMutationReceipt,
            SecretInvalidationOutbox,
            ManagedAgentProviderProfile,
            RecurringWorkflowDefinition,
        ):
            await session.execute(
                update(model)
                .where(model.owner_id == OPERATOR_OWNER_ID)
                .values(owner_id=owner)
            )
        await session.execute(
            update(RepositoryConnectionRecord)
            .where(RepositoryConnectionRecord.owner_ref == OPERATOR_OWNER_ID)
            .values(
                owner_ref=owner,
                scope_type="workspace",
                scope_ref=owner,
                allowed_principal_refs=[owner],
            )
        )
        await session.execute(
            update(RepositoryRouteDefault)
            .where(RepositoryRouteDefault.scope_key == f"workspace:{OPERATOR_OWNER_ID}")
            .values(scope_ref=owner, scope_key=f"workspace:{owner}")
        )
        await session.execute(
            update(SettingsOverride)
            .where(
                SettingsOverride.scope.is_(None),
                SettingsOverride.user_id.is_(None),
                SettingsOverride.workspace_id.is_(None),
                SettingsOverride.key.in_(_OWNER_SETTINGS),
            )
            .values(scope="owner", user_id=UUID(owner))
        )
        receipt.adopter_owner_id = owner
        receipt.adopted_at = datetime.now(UTC)
        await session.flush()
    return owner


async def begin_owner_retirement(
    session: AsyncSession,
    actor: SessionIdentity,
    *,
    target_owner_id: str,
) -> None:
    """Fence a distinct owner before staged cleanup; only a fresh upstream admin.

    This does not delete an upstream account or credentials. The future
    cleanup coordinator must pause schedules, stop work, remove private
    credentials and confirm upstream deletion before retiring the identity.
    Failed cleanup keeps the pending fence instead of silently restoring it.
    """
    if not actor.is_admin:
        raise OperatorAdmissionError("auth_invalid")
    actor_owner = await resolve_owner(session, actor)
    if actor_owner == target_owner_id or target_owner_id == OPERATOR_OWNER_ID:
        raise OperatorAdmissionError("auth_invalid")
    row = await session.get(OmnigentAccountIdentity, target_owner_id)
    if row is None or row.retired_at is not None:
        raise OperatorAdmissionError("auth_invalid")
    if row.removal_pending_at is None:
        row.removal_pending_at = datetime.now(UTC)
        await session.flush()
