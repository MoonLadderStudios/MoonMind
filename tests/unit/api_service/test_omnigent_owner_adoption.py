"""Disposable two-owner metadata rehearsal; no credential or live deployment."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api_service.db.models import (
    Base,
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
from api_service.services.omnigent_owner_adoption import (
    adopt_operator_metadata,
    resolve_owner,
)
from api_service.services.omnigent_session_bridge import SessionIdentity
from moonmind.security.operator_admission import OperatorAdmissionError
from moonmind.security.resource_owner import OPERATOR_OWNER_ID

MODELS = (
    OmnigentAccountIdentity,
    OmnigentOwnerAdoption,
    ManagedSecret,
    SecretMutationReceipt,
    SecretInvalidationOutbox,
    ManagedAgentProviderProfile,
    RecurringWorkflowDefinition,
    RepositoryConnectionRecord,
    RepositoryRouteDefault,
    SettingsOverride,
)


@pytest.mark.asyncio
async def test_two_owner_adoption_incarnation_and_admin_authority(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'owners.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync: Base.metadata.create_all(
                sync,
                tables=[m.__table__ for m in MODELS],
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory.begin() as session:
        session.add_all(
            [
                OmnigentOwnerAdoption(id=1),
                SettingsOverride(
                    key="integrations.github.token_ref", value_json="synthetic"
                ),
                SettingsOverride(key="workflow.operation_mode", value_json="sample"),
            ]
        )
    alice = SessionIdentity("alice", 1, True)
    bob = SessionIdentity("bob", 2, True)
    async with factory.begin() as session:
        bob_id = await resolve_owner(session, bob)
        with pytest.raises(OperatorAdmissionError):
            await adopt_operator_metadata(
                session, bob, designated_upstream_id="alice", designated_created_at=1
            )
        alice_id = await adopt_operator_metadata(
            session, alice, designated_upstream_id="alice", designated_created_at=1
        )
        assert alice_id != bob_id
        assert alice_id != OPERATOR_OWNER_ID
        assert (
            await adopt_operator_metadata(
                session, alice, designated_upstream_id="alice", designated_created_at=1
            )
            == alice_id
        )
        assert (
            await resolve_owner(session, SessionIdentity("alice", 1, False)) == alice_id
        )
    async with factory.begin() as session:
        rows = {
            r.key: r for r in (await session.scalars(select(SettingsOverride))).all()
        }
        assert rows["integrations.github.token_ref"].user_id == UUID(alice_id)
        assert rows["integrations.github.token_ref"].scope == "owner"
        assert rows["workflow.operation_mode"].scope is None
        upstream = await session.get(OmnigentAccountIdentity, alice_id)
        upstream.retired_at = datetime.now(UTC)
        await session.flush()
        recreated = await resolve_owner(session, SessionIdentity("alice", 1, True))
        assert recreated != alice_id
        with pytest.raises(OperatorAdmissionError):
            await adopt_operator_metadata(
                session, alice, designated_upstream_id="alice", designated_created_at=1
            )
    await engine.dispose()


@pytest.mark.asyncio
async def test_adoption_collision_rolls_back(tmp_path):
    from sqlalchemy.exc import IntegrityError

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'rollback.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync: Base.metadata.create_all(
                sync,
                tables=[m.__table__ for m in MODELS],
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    alice = SessionIdentity("alice", 1, True)
    async with factory.begin() as session:
        session.add(OmnigentOwnerAdoption(id=1))
        await session.flush()
        alice_id = await resolve_owner(session, alice)
        session.add_all(
            [
                SettingsOverride(
                    key="integrations.github.token_ref", value_json="legacy"
                ),
                SettingsOverride(
                    key="integrations.github.token_ref",
                    value_json="existing",
                    scope="owner",
                    user_id=UUID(alice_id),
                ),
            ]
        )
    async with factory.begin() as session:
        with pytest.raises(IntegrityError):
            await adopt_operator_metadata(
                session, alice, designated_upstream_id="alice", designated_created_at=1
            )
        receipt = await session.get(OmnigentOwnerAdoption, 1)
        assert receipt.adopter_owner_id is None
        rows = (await session.scalars(select(SettingsOverride))).all()
        assert {r.value_json: r.scope for r in rows} == {
            "legacy": None,
            "existing": "owner",
        }
    await engine.dispose()


@pytest.mark.asyncio
async def test_staged_retirement_fences_only_target_owner(tmp_path):
    from api_service.services.omnigent_owner_adoption import begin_owner_retirement

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'retire.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync: Base.metadata.create_all(
                sync,
                tables=[m.__table__ for m in MODELS],
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    admin = SessionIdentity("admin", 1, True)
    member = SessionIdentity("member", 2, False)
    async with factory.begin() as session:
        session.add(OmnigentOwnerAdoption(id=1))
        await session.flush()
        admin_id = await resolve_owner(session, admin)
        member_id = await resolve_owner(session, member)
        with pytest.raises(OperatorAdmissionError):
            await begin_owner_retirement(session, member, target_owner_id=admin_id)
        with pytest.raises(OperatorAdmissionError):
            await begin_owner_retirement(session, admin, target_owner_id=admin_id)
        await begin_owner_retirement(session, admin, target_owner_id=member_id)
    # Pending removal persists through retry and denies the original account.
    async with factory.begin() as session:
        await begin_owner_retirement(session, admin, target_owner_id=member_id)
        assert await resolve_owner(session, admin) == admin_id
        with pytest.raises(OperatorAdmissionError):
            await resolve_owner(session, member)
        row = await session.get(OmnigentAccountIdentity, member_id)
        assert row.removal_pending_at is not None and row.retired_at is None
    await engine.dispose()
