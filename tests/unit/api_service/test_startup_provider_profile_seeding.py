"""API startup seeds provider profiles exactly once.

MoonLadderStudios/MoonMind#5500: startup seeded twice, once directly and once
again inside the ProviderProfileManager starter.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service import main as api_main
from api_service.db import base as db_base
from api_service.db.models import Base
from api_service.services import provider_account_usage, provider_profile_seeding
from moonmind.workflows.temporal.client import TemporalClientAdapter


@pytest.mark.asyncio
async def test_startup_runs_provider_profile_seeding_once(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/startup.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(
        db_base,
        "async_session_maker",
        sessionmaker(engine, class_=AsyncSession, expire_on_commit=False),
    )

    seed = AsyncMock(return_value=[])
    # Count calls made through either name, so a second caller anywhere in
    # startup, including the real ProviderProfileManager starter, is seen.
    monkeypatch.setattr(api_main, "seed_provider_profiles", seed)
    monkeypatch.setattr(provider_profile_seeding, "seed_provider_profiles", seed)

    # Keep unrelated startup integrations hermetic; the ProviderProfileManager
    # starter runs for real and finds no profiles, so it calls no Temporal API.
    # Startup's adapter comes up connected so startup reaches it.
    monkeypatch.setattr(
        api_main,
        "TemporalClientAdapter",
        lambda: TemporalClientAdapter(client=object()),
    )
    monkeypatch.setattr(
        api_main.app.state, "temporal_client_adapter", None, raising=False
    )
    monkeypatch.setattr(provider_account_usage, "_dispatcher", None)
    for name in (
        "_initialize_operator_admission",
        "_sync_preset_seed_catalog",
        "_sync_env_managed_secrets",
        "_sweep_secret_invalidation_outbox",
        "ensure_managed_session_reconcile_schedule_started",
        "ensure_managed_runtime_workspace_cleanup_schedule_started",
        "ensure_omnigent_oauth_host_janitor_schedule_started",
        "ensure_recurring_workflow_schedules_reconciled",
    ):
        monkeypatch.setattr(api_main, name, AsyncMock())
    monkeypatch.setattr(
        api_main,
        "_run_guarded_single_user_upgrade",
        AsyncMock(return_value={"published": True}),
    )
    monkeypatch.setattr(
        api_main, "_register_settings_change_subscribers", lambda *_args: None
    )

    try:
        await api_main.startup_event()
    finally:
        await engine.dispose()

    seed.assert_awaited_once_with()
