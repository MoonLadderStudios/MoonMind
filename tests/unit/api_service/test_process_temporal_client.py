"""The API process opens one Temporal connection (MoonLadderStudios/MoonMind#5499).

Startup used to connect once per startup step, and routes and services built
their own adapters, so requests paid connection setup and a Temporal outage
at boot cost one connect timeout per step. These tests count
``temporalio.client.Client.connect`` across the real application.
"""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from temporalio.client import Client

from api_service import main as api_main
from api_service.auth_providers import get_instance_access
from api_service.db import base as db_base
from api_service.db.models import Base, ManagedAgentOAuthSession
from api_service.services import provider_account_usage
from moonmind.config.settings import settings
from moonmind.security.operator_admission import OperatorAdmission
from moonmind.workflows.temporal.client import (
    ALLOW_LIVE_TEMPORAL_IN_TESTS_ENV,
    TemporalClientAdapter,
)

pytestmark = pytest.mark.asyncio

# Startup steps that need neither Temporal nor this test's database content.
_UNRELATED_STARTUP_STEPS = (
    "_initialize_operator_admission",
    "_sync_preset_seed_catalog",
    "seed_provider_profiles",
    "_sync_env_managed_secrets",
    "_sweep_secret_invalidation_outbox",
)


@pytest_asyncio.fixture
async def api_process(monkeypatch, tmp_path):
    """The production app with a SQLite database; startup creates its adapter."""

    # TestClient serves the app on its own event loop, so connections are not
    # pooled across loops.
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/api.db", poolclass=NullPool
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(db_base, "async_session_maker", sessions)
    for name in _UNRELATED_STARTUP_STEPS:
        monkeypatch.setattr(api_main, name, AsyncMock())
    monkeypatch.setattr(
        api_main,
        "_run_guarded_single_user_upgrade",
        AsyncMock(return_value={"published": True}),
    )
    monkeypatch.setattr(
        api_main, "_register_settings_change_subscribers", lambda *_args: None
    )
    monkeypatch.setenv("OMNIGENT_ENABLED", "false")
    # Client.connect is replaced below, so no live server is contacted.
    monkeypatch.setenv(ALLOW_LIVE_TEMPORAL_IN_TESTS_ENV, "1")
    # Startup installs the process adapter on the module-level app and the
    # process usage dispatcher; monkeypatch removes both afterwards.
    monkeypatch.setattr(provider_account_usage, "_dispatcher", None)
    monkeypatch.setattr(
        api_main.app.state, "temporal_client_adapter", None, raising=False
    )
    try:
        yield sessions
    finally:
        await engine.dispose()


def _count_connects(monkeypatch, *, result=None, error=None, hang=False):
    calls: list[str] = []

    async def connect(cls, target_host, **kwargs):
        calls.append(target_host)
        if hang:
            await asyncio.Event().wait()
        if error is not None:
            raise error
        return result

    monkeypatch.setattr(Client, "connect", classmethod(connect))
    return calls


async def test_startup_and_requests_open_exactly_one_temporal_connection(
    monkeypatch, api_process
):
    async with api_process() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id="oas_connect_count",
                runtime_id="codex_cli",
                profile_id="codex-oauth",
            )
        )
        await session.commit()

    connects = _count_connects(monkeypatch, result=MagicMock(namespace="default"))
    adapters_used: list[TemporalClientAdapter] = []
    get_client = TemporalClientAdapter.get_client

    async def record_get_client(self):
        adapters_used.append(self)
        return await get_client(self)

    monkeypatch.setattr(TemporalClientAdapter, "get_client", record_get_client)

    api_main.app.dependency_overrides[get_instance_access] = lambda: OperatorAdmission(
        via="process-temporal-client-test"
    )
    try:
        with TestClient(api_main.app, raise_server_exceptions=False) as client:
            used_at_startup = len(adapters_used)
            requests = [
                # Executions router dependency (formerly its own cached adapter).
                ("GET", "/api/executions", None),
                # A per-request TemporalExecutionService. Pausing asks running
                # workflows to pause; reading the pause state stays in the
                # database.
                (
                    "POST",
                    "/api/system/worker-pause",
                    {
                        "action": "pause",
                        "reason": "Count Temporal connections",
                        "confirmation": "Pause workers",
                        "idempotencyKey": "connect-count-pause",
                    },
                ),
                # A service function that built its own adapter on each call.
                ("POST", "/api/v1/oauth-sessions/oas_connect_count/cancel", None),
            ]
            requests_reaching_temporal = 0
            for method, path, body in requests:
                before = len(adapters_used)
                client.request(method, path, json=body)
                requests_reaching_temporal += len(adapters_used) > before
    finally:
        api_main.app.dependency_overrides.pop(get_instance_access, None)

    assert len(connects) == 1, connects
    assert used_at_startup > 1
    assert requests_reaching_temporal == len(requests)
    # Every startup step and request used the one adapter startup created.
    assert {id(adapter) for adapter in adapters_used} == {
        id(api_main.app.state.temporal_client_adapter)
    }


async def test_unreachable_temporal_costs_one_connect_attempt_per_cycle(
    monkeypatch, api_process, caplog
):
    connects = _count_connects(
        monkeypatch, error=RuntimeError("Failed client connect: Connection refused")
    )
    caplog.set_level(logging.WARNING)

    await api_main.startup_event()

    assert len(connects) == 1
    diagnostics = [
        record.getMessage()
        for record in caplog.records
        if "Temporal is unreachable" in record.getMessage()
    ]
    assert diagnostics == [
        f"Temporal is unreachable at {settings.temporal.address} "
        f"(namespace {settings.temporal.namespace}): RuntimeError: Failed client "
        "connect: Connection refused. Skipped startup Temporal setup "
        "(ProviderProfileManager workflows, managed session reconcile, workspace "
        "cleanup and recurring schedule repair); the schedule observer retries "
        "host janitor and GitHub claim recovery registration every 30 s."
    ]
    assert api_main.app.state.omnigent_host_janitor_schedule_ready is False
    assert api_main.app.state.github_claim_recovery_schedule_ready is False

    cycles = []

    async def sleep(delay):
        cycles.append(len(connects))
        if len(cycles) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(api_main.asyncio, "sleep", sleep)
    caplog.clear()

    with pytest.raises(asyncio.CancelledError):
        await api_main._observe_manual_schedule_requests(
            api_main.app.state.temporal_client_adapter
        )

    assert cycles == [2, 3, 4]
    assert [
        record.getMessage().split(". ", 1)[1]
        for record in caplog.records
        if "Temporal is unreachable" in record.getMessage()
    ] == [
        "Deferred schedule registration and manual run observation retry in 30 s."
    ] * 3


async def test_unanswered_temporal_connect_is_bounded_at_startup(
    monkeypatch, api_process, caplog
):
    from api_service import temporal_client

    connects = _count_connects(monkeypatch, hang=True)
    monkeypatch.setattr(temporal_client, "TEMPORAL_CONNECT_TIMEOUT_SECONDS", 0.05)
    caplog.set_level(logging.WARNING)

    await asyncio.wait_for(api_main.startup_event(), timeout=10)

    assert len(connects) == 1
    assert "no answer within 0.05 s" in caplog.text
