"""PostgreSQL upgrade of a single-operator database to one owner per resource.

Replays ``alembic upgrade`` over rows the previous revision stored, then reads
them back through the services that use them.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
import pytest_asyncio
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy_utils import StringEncryptedType

from api_service.core.encryption import get_encryption_key
from api_service.services.recurring_workflows_service import RecurringWorkflowsService
from api_service.services.repository_connections import RepositoryConnectionService
from api_service.services.secrets import SecretsService
from moonmind.security.resource_owner import OPERATOR_OWNER_ID, owner_scope

pytestmark = [pytest.mark.integration, pytest.mark.integration_ci]

PREVIOUS = "425_recurring_input_copies"
PERSON = uuid4()
CONNECTION = "team-github"
REPOSITORY = "example/project"


def _insert(connection, table: str, **values) -> None:
    reflected = sa.Table(table, sa.MetaData(), autoload_with=connection)
    connection.execute(reflected.insert().values(**values))


def _seed(connection) -> dict:
    """What a deployment holds before anything has an owner."""

    encrypted = sa.type_coerce(
        "stored-value", StringEncryptedType(sa.Text, get_encryption_key)
    )
    _insert(
        connection,
        "managed_secrets",
        id=uuid4(),
        slug="github-main",
        ciphertext=encrypted,
        status="active",
        details={},
    )
    _insert(
        connection,
        "secret_mutation_receipts",
        request_id="create-1",
        slug="github-main",
        operation="create",
        credential_revision=1,
        policy_revision=1,
        outcome="created",
    )
    for profile_id, person in (("claude-main", None), ("claude-person", PERSON)):
        _insert(
            connection,
            "managed_agent_provider_profiles",
            profile_id=profile_id,
            capacity_scope_ref=f"provider-profile:{profile_id}",
            runtime_id="claude_code",
            provider_id="anthropic",
            is_default=person is None,
            enabled=True,
            owner_user_id=person,
        )
    _insert(
        connection,
        "repository_connection_records",
        connection_id=CONNECTION,
        display_name="Team GitHub",
        provider="git",
        hosting_service="github",
        endpoint_normalized="https://github.com",
        endpoint_ref="https://github.com",
        github_owner="example",
        allowed_operations=["read", "write", "branch_write"],
        client_policy={
            "pinnedVersion": "2.0",
            "toolBundleRef": "repository-client:git-system",
            "executableSha256": "unobserved",
        },
        credential_config={
            "source": "secret_ref",
            "credentialRef": {"provider": "db", "key": "github-main", "extra": {}},
        },
        owner_ref="system:deployment",
        scope_type="system",
        allowed_principal_refs=[],
    )
    _insert(
        connection,
        "repository_route_defaults",
        id=uuid4(),
        scope_type="system",
        scope_key="system",
        endpoint_normalized="https://github.com",
        repo_key=REPOSITORY,
        capability_bundle="read",
        connection_id=CONNECTION,
        policy_revision=1,
        request_id="default-1",
    )
    schedules = {}
    for name, person in (("instance", None), ("account-era", PERSON)):
        schedules[name] = uuid4()
        _insert(
            connection,
            "recurring_workflow_definitions",
            id=schedules[name],
            name=name,
            enabled=True,
            schedule_type="cron",
            cron="0 6 * * *",
            timezone="UTC",
            owner_user_id=person,
            scope_type="personal",
            target={"kind": "workflow"},
            policy={},
            version=1,
        )
    _insert(
        connection,
        "settings_overrides",
        id=uuid4(),
        key="workflow.default_provider_profile_ref",
        value_json="claude-main",
    )
    return schedules


@pytest.fixture
def migrated(control_plane_postgres_url, monkeypatch):
    url = sa.make_url(control_plane_postgres_url).set(drivername="postgresql+psycopg2")
    for name, value in (
        ("HOST", url.host),
        ("PORT", url.port),
        ("USER", url.username),
        ("PASSWORD", url.password or ""),
        ("DB", url.database),
    ):
        monkeypatch.setenv(f"POSTGRES_{name}", str(value))
    config = Config()
    config.set_main_option("script_location", "api_service/migrations")
    command.upgrade(config, PREVIOUS)
    engine = sa.create_engine(url)
    try:
        with engine.begin() as connection:
            schedules = _seed(connection)
        command.upgrade(config, "426_resource_owners")
        yield engine, schedules, config
    finally:
        engine.dispose()


@pytest_asyncio.fixture
async def session(migrated):
    engine, _schedules, config = migrated
    # The historical ownership assertions intentionally inspect revision 426.
    # Only this fixture uses current service models; advance the seeded records
    # through subsequent migrations before querying them via the current ORM.
    command.upgrade(config, "head")
    async_engine = create_async_engine(engine.url.set(drivername="postgresql+asyncpg"))
    try:
        async with async_sessionmaker(async_engine, expire_on_commit=False)() as opened:
            yield opened
    finally:
        await async_engine.dispose()


def test_every_existing_row_belongs_to_the_operator(migrated):
    engine, schedules, _config = migrated
    with engine.connect() as connection:
        for table in (
            "managed_secrets",
            "secret_mutation_receipts",
            "managed_agent_provider_profiles",
            "recurring_workflow_definitions",
        ):
            owners = set(
                connection.exec_driver_sql(f"SELECT owner_id FROM {table}").scalars()
            )
            assert owners == {OPERATOR_OWNER_ID}, table
        # Who an account-era row named stays readable; it decides nothing.
        assert (
            connection.execute(
                sa.text(
                    "SELECT owner_user_id FROM recurring_workflow_definitions "
                    "WHERE id = :id"
                ),
                {"id": schedules["account-era"]},
            ).scalar_one()
            == PERSON
        )
        assert (
            connection.exec_driver_sql(
                "SELECT value_json FROM settings_overrides "
                "WHERE key = 'workflow.default_provider_profile_ref'"
            ).scalar_one()
            == "claude-main"
        )


@pytest.mark.asyncio
async def test_existing_credentials_and_schedules_stay_usable(migrated, session):
    _engine, schedules, _config = migrated

    assert await SecretsService.get_secret(session, "github-main") == "stored-value"

    connections = RepositoryConnectionService(session)
    candidates = await connections.launch_candidates(
        f"https://github.com/{REPOSITORY}.git",
        principal_ref=OPERATOR_OWNER_ID,
        principal_scope=owner_scope(OPERATOR_OWNER_ID),
    )
    assert [item.connection.id for item in candidates] == [CONNECTION]
    # Plans frozen before the upgrade recorded the instance-wide scope.
    for principal in ("system", OPERATOR_OWNER_ID, str(PERSON)):
        frozen = await connections.get_connection(
            CONNECTION, principal_ref=principal, principal_scope=("system", None)
        )
        assert frozen is not None and frozen.id == CONNECTION

    listed = await RecurringWorkflowsService(
        session, owner_id=OPERATOR_OWNER_ID
    ).list_definitions()
    assert {row.id for row in listed} == set(schedules.values())
    # Existing schedules have not experienced a readiness wait.
    assert all(row.provider_readiness_wait is None for row in listed)


def _values(connection, table: str) -> dict:
    reflected = sa.Table(table, sa.MetaData(), autoload_with=connection)
    return dict(connection.execute(sa.select(reflected)).mappings().first())


@pytest.mark.parametrize(
    "table,identity",
    [
        ("managed_secrets", {"id": uuid4}),
        ("managed_agent_provider_profiles", {"profile_id": lambda: f"p-{uuid4()}"}),
        ("repository_connection_records", {"connection_id": lambda: f"c-{uuid4()}"}),
    ],
)
def test_names_and_defaults_are_unique_per_owner(migrated, table, identity):
    engine, _schedules, _config = migrated
    owner_column = (
        "owner_ref" if table == "repository_connection_records" else "owner_id"
    )
    with engine.begin() as connection:
        row = _values(connection, table)
        row.update({column: make() for column, make in identity.items()})
        _insert(connection, table, **{**row, owner_column: str(uuid4())})
    row.update({column: make() for column, make in identity.items()})
    with pytest.raises(IntegrityError), engine.begin() as connection:
        _insert(connection, table, **row)


def test_upgrade_cannot_be_reversed(migrated):
    _engine, _schedules, config = migrated
    with pytest.raises(RuntimeError, match="forward-only"):
        command.downgrade(config, PREVIOUS)
