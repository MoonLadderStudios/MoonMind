"""Unit tests for OAuth session API router behavior."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import desc
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.future import select
from sqlalchemy.orm import sessionmaker

from api_service.auth_providers import get_instance_access
from api_service.db import base as db_base
from api_service.db.models import (
    Base,
    ManagedAgentOAuthSession,
    ManagedAgentProviderProfile,
    OAuthSessionStatus,
    ProviderCredentialSource,
    ProviderProfileAuthMethod,
    ProviderProfileAuthState,
    ProviderProfileDisabledReason,
    RuntimeMaterializationMode,
)
from api_service.main import app
from api_service.api.routers.oauth_sessions import (
    _handle_oauth_terminal_ws_message,
    _make_terminal_output_sender,
    oauth_terminal_websocket,
)
from moonmind.workflows.temporal.client import TemporalClientAdapter
from moonmind.workflows.temporal.runtime.terminal_bridge import (
    InMemoryPtyAdapter,
    TerminalBridgeConnection,
)

@pytest.fixture(scope="module")
def _module_db(tmp_path_factory):
    """Create a single SQLite engine and schema for the module."""

    tmp = tmp_path_factory.mktemp("integration_db_oauth")
    db_url = f"sqlite+aiosqlite:///{tmp}/shared.db"

    async def _setup():
        engine = create_async_engine(db_url, future=True)
        session_maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        return engine, session_maker

    async def _teardown(engine):
        await engine.dispose()

    engine, session_maker = asyncio.run(_setup())
    original = (db_base.DATABASE_URL, db_base.engine, db_base.async_session_maker)
    db_base.DATABASE_URL = db_url
    db_base.engine = engine
    db_base.async_session_maker = session_maker
    yield
    db_base.DATABASE_URL, db_base.engine, db_base.async_session_maker = original
    asyncio.run(_teardown(engine))

@pytest.fixture
def client_app(_module_db) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


@pytest.fixture(autouse=True)
def _process_temporal_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install the process adapter that application startup would create."""

    monkeypatch.setattr(
        app.state, "temporal_client_adapter", TemporalClientAdapter(), raising=False
    )


# Fixed explicit test principal for the shared auth boundary (#4125).
# Production no longer mints environment-driven test identities; ownership
# seeds below use this UUID instead of the retired ``id=None`` stub.
TEST_PRINCIPAL_ID = "11111111-2222-4333-8444-555555555555"


@pytest.fixture(autouse=True)
def _default_oauth_test_principal():
    """Install the explicit test principal for OAuth route-logic tests."""
    user = SimpleNamespace(
        id=uuid.UUID(TEST_PRINCIPAL_ID),
        email="oauth-tests@example.com",
        is_active=True,
        is_superuser=True,
    )
    missing = object()
    previous = app.dependency_overrides.get(get_instance_access, missing)
    app.dependency_overrides[get_instance_access] = lambda user=user: user
    try:
        yield user
    finally:
        if previous is missing:
            app.dependency_overrides.pop(get_instance_access, None)
        else:
            app.dependency_overrides[get_instance_access] = previous

def _oauth_payload(profile_id: str) -> dict[str, object]:
    return {
        "runtime_id": "codex_cli",
        "profile_id": profile_id,
        "volume_ref": "codex_auth_volume",
        "account_label": "codex account",
        "max_parallel_runs": 1,
        "cooldown_after_429_seconds": 300,
        "rate_limit_policy": "backoff",
    }


async def _async_result(value):
    return value

@pytest.mark.asyncio
async def test_create_oauth_session_expires_stale_active_before_conflict_check(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale_profile_id = "codex-cli-stale-profile"

    async with db_base.async_session_maker() as session:
        stale = ManagedAgentOAuthSession(
            session_id="oas_staleexisting1",
            runtime_id="codex_cli",
            profile_id=stale_profile_id,
            status=OAuthSessionStatus.PENDING,
            requested_by_user_id="11111111-2222-4333-8444-555555555555",
            created_at=datetime.now(timezone.utc) - timedelta(minutes=80),
        )
        session.add(stale)
        await session.commit()

    async def _noop_start(_session_model, *, temporal_client_adapter):
        return None

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.start_oauth_session_workflow",
        _noop_start,
    )

    async with client_app as client:
        response = await client.post(
            "/api/v1/oauth-sessions",
            json=_oauth_payload(stale_profile_id),
        )

    assert response.status_code == 201
    created = response.json()
    assert created["profile_id"] == stale_profile_id
    assert created["status"] == OAuthSessionStatus.PENDING.value

    async with db_base.async_session_maker() as session:
        stale_row = await session.get(ManagedAgentOAuthSession, "oas_staleexisting1")
        assert stale_row is not None
        assert stale_row.status == OAuthSessionStatus.EXPIRED
        assert stale_row.failure_reason is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", [None, "", " \t\n"])
async def test_create_codex_oauth_session_applies_durable_auth_volume_defaults(
    client_app: AsyncClient,
    _module_db,
    monkeypatch: pytest.MonkeyPatch,
    blank: str | None,
) -> None:
    captured = {}

    async def _capture_start(session_model, *, temporal_client_adapter):
        captured["volume_ref"] = session_model.volume_ref
        captured["volume_mount_path"] = session_model.volume_mount_path
        captured["session_transport"] = session_model.session_transport
        captured["metadata_json"] = session_model.metadata_json

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.start_oauth_session_workflow",
        _capture_start,
    )

    payload = {
        "runtime_id": "codex_cli",
        "profile_id": f"codex-cli-default-volume-{uuid.uuid4()}",
        "account_label": "codex account",
    }
    if blank is not None:
        payload.update(volume_ref=blank, volume_mount_path=blank)
    async with client_app as client:
        response = await client.post("/api/v1/oauth-sessions", json=payload)

    assert response.status_code == 201
    assert response.json()["session_transport"] == "moonmind_pty_ws"
    assert captured["volume_ref"] == "codex_auth_volume"
    assert captured["volume_mount_path"] == "/home/app/.codex"
    assert captured["session_transport"] == "moonmind_pty_ws"
    assert captured["metadata_json"]["provider_id"] == "openai"
    assert captured["metadata_json"]["provider_label"] == "OpenAI"


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", [None, "", " \t\n"])
async def test_create_claude_oauth_session_applies_profile_and_transport_defaults(
    client_app: AsyncClient,
    _module_db,
    monkeypatch: pytest.MonkeyPatch,
    blank: str | None,
) -> None:
    captured = {}
    profile_id = f"claude_anthropic_route_defaults_{uuid.uuid4()}"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id=profile_id,
                runtime_id="claude_code",
                provider_id="anthropic",
                provider_label="Anthropic",
                credential_source=ProviderCredentialSource.OAUTH_VOLUME,
                runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME,
                volume_ref="claude_auth_volume",
                volume_mount_path="/home/app/.claude",
                account_label="Claude Anthropic OAuth",
                clear_env_keys=[
                    "ANTHROPIC_API_KEY",
                    "CLAUDE_API_KEY",
                    "OPENAI_API_KEY",
                ],
            )
        )
        await session.commit()

    async def _capture_start(session_model, *, temporal_client_adapter):
        captured["profile_id"] = session_model.profile_id
        captured["volume_ref"] = session_model.volume_ref
        captured["volume_mount_path"] = session_model.volume_mount_path
        captured["session_transport"] = session_model.session_transport
        captured["metadata_json"] = session_model.metadata_json

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.start_oauth_session_workflow",
        _capture_start,
    )

    payload = {
        "runtime_id": "claude_code",
        "profile_id": profile_id,
        "account_label": "Claude Anthropic OAuth",
    }
    if blank is not None:
        payload.update(volume_ref=blank, volume_mount_path=blank)
    async with client_app as client:
        response = await client.post(
            "/api/v1/oauth-sessions",
            json=payload,
        )

    assert response.status_code == 201
    body = response.json()
    assert body["runtime_id"] == "claude_code"
    assert body["profile_id"] == profile_id
    assert body["session_transport"] == "moonmind_pty_ws"
    assert body["profile_summary"]["profile_id"] == profile_id
    assert body["profile_summary"]["runtime_id"] == "claude_code"
    assert body["profile_summary"]["provider_id"] == "anthropic"
    assert captured["profile_id"] == profile_id
    assert captured["volume_ref"] == "claude_auth_volume"
    assert captured["volume_mount_path"] == "/home/app/.claude"
    assert captured["session_transport"] == "moonmind_pty_ws"
    assert captured["metadata_json"]["provider_id"] == "anthropic"
    assert captured["metadata_json"]["provider_label"] == "Anthropic"


@pytest.mark.asyncio
async def test_create_oauth_session_returns_terminal_transport_refs(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_id = "codex-cli-terminal-refs"

    async def _capture_start(session_model, *, temporal_client_adapter):
        session_model.terminal_session_id = f"term_{session_model.session_id}"
        session_model.terminal_bridge_id = f"br_{session_model.session_id}"
        session_model.session_transport = "moonmind_pty_ws"

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.start_oauth_session_workflow",
        _capture_start,
    )

    async with client_app as client:
        response = await client.post(
            "/api/v1/oauth-sessions",
            json=_oauth_payload(profile_id),
        )

    assert response.status_code == 201
    body = response.json()
    assert body["terminal_session_id"] == f"term_{body['session_id']}"
    assert body["terminal_bridge_id"] == f"br_{body['session_id']}"
    assert body["session_transport"] == "moonmind_pty_ws"

@pytest.mark.asyncio
async def test_create_oauth_session_accepts_explicit_tmate_transport(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = {}

    async def _capture_start(session_model, *, temporal_client_adapter):
        captured["session_transport"] = session_model.session_transport
        session_model.terminal_session_id = "https://tmate.io/t/oas_tmate"
        session_model.terminal_bridge_id = "ssh tmate.io/t/oas_tmate"

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.start_oauth_session_workflow",
        _capture_start,
    )

    payload = _oauth_payload("codex-cli-tmate")
    payload["session_transport"] = "tmate"
    async with client_app as client:
        response = await client.post("/api/v1/oauth-sessions", json=payload)

    assert response.status_code == 201
    body = response.json()
    assert body["session_transport"] == "tmate"
    assert body["terminal_session_id"] == "https://tmate.io/t/oas_tmate"
    assert body["terminal_bridge_id"] == "ssh tmate.io/t/oas_tmate"
    assert captured["session_transport"] == "tmate"

@pytest.mark.asyncio
async def test_create_oauth_session_rejects_unknown_transport(
    client_app: AsyncClient, _module_db
) -> None:
    payload = _oauth_payload("codex-cli-bad-transport")
    payload["session_transport"] = "legacy-shell"

    async with client_app as client:
        response = await client.post("/api/v1/oauth-sessions", json=payload)

    assert response.status_code == 422
    assert "Unsupported OAuth session transport" in response.text

@pytest.mark.asyncio
async def test_reconnect_oauth_session_preserves_terminal_transport(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = {}
    old_session_id = "oas_reconnectpty1"
    profile_id = "codex-cli-reconnect-pty"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=old_session_id,
                runtime_id="codex_cli",
                profile_id=profile_id,
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                session_transport="moonmind_pty_ws",
                status=OAuthSessionStatus.FAILED,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                metadata_json={"provider_id": "openai"},
            )
        )
        await session.commit()

    async def _capture_start(session_model, *, temporal_client_adapter):
        captured["session_transport"] = session_model.session_transport
        captured["session_id"] = session_model.session_id

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.start_oauth_session_workflow",
        _capture_start,
    )

    async with client_app as client:
        response = await client.post(
            f"/api/v1/oauth-sessions/{old_session_id}/reconnect"
        )

    assert response.status_code == 201
    body = response.json()
    assert body["session_id"] != old_session_id
    assert body["session_transport"] == "moonmind_pty_ws"
    assert captured["session_transport"] == "moonmind_pty_ws"

@pytest.mark.asyncio
async def test_oauth_session_response_redacts_secret_like_failure_reason(
    client_app: AsyncClient, _module_db
) -> None:
    session_id = "oas_redactfailure1"
    raw_secret = "sk-test-oauth-secret-value"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="codex_cli",
                profile_id="codex-cli-redact-failure",
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                status=OAuthSessionStatus.FAILED,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                failure_reason=f"token={raw_secret} in /home/app/.codex/auth.json",
            )
        )
        await session.commit()

    async with client_app as client:
        response = await client.get(f"/api/v1/oauth-sessions/{session_id}")

    assert response.status_code == 200
    payload = response.json()
    assert raw_secret not in response.text
    assert "/home/app/.codex/auth.json" not in response.text
    assert payload["failure_reason"] == "token=[REDACTED] in [REDACTED_AUTH_PATH]"

@pytest.mark.asyncio
async def test_oauth_session_response_includes_safe_provider_profile_summary(
    client_app: AsyncClient, _module_db
) -> None:
    session_id = "oas_profilesummary1"
    profile_id = "codex-cli-profile-summary"
    raw_secret = "sk-test-profile-summary-secret"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id=profile_id,
                runtime_id="codex_cli",
                provider_id="openai",
                provider_label="OpenAI",
                credential_source=ProviderCredentialSource.OAUTH_VOLUME,
                runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME,
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                account_label="codex account",
                secret_refs={"provider_api_key": "env://OPENAI_API_KEY"},
                env_template={"OPENAI_API_KEY": raw_secret},
                enabled=True,
                is_default=True,
            )
        )
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="codex_cli",
                profile_id=profile_id,
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                account_label="codex account",
                status=OAuthSessionStatus.FAILED,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                failure_reason=f"token={raw_secret} in /home/app/.codex/auth.json",
            )
        )
        await session.commit()

    async with client_app as client:
        response = await client.get(f"/api/v1/oauth-sessions/{session_id}")

    assert response.status_code == 200
    payload = response.json()
    assert raw_secret not in response.text
    assert "/home/app/.codex/auth.json" not in response.text
    assert payload["failure_reason"] == "token=[REDACTED] in [REDACTED_AUTH_PATH]"
    assert payload["profile_summary"] == {
        "profile_id": profile_id,
        "runtime_id": "codex_cli",
        "provider_id": "openai",
        "provider_label": "OpenAI",
        "credential_source": "oauth_volume",
        "runtime_materialization_mode": "oauth_home",
        "account_label": "codex account",
        "enabled": True,
        "is_default": True,
        "rate_limit_policy": "backoff",
    }
    assert "secret_refs" not in payload["profile_summary"]
    assert "env_template" not in payload["profile_summary"]
    assert "volume_ref" not in payload["profile_summary"]
    assert "volume_mount_path" not in payload["profile_summary"]

@pytest.mark.asyncio
async def test_oauth_session_response_omits_profile_summary_for_other_owner(
    client_app: AsyncClient, _module_db
) -> None:
    # Single-user (#4349): provider profiles are instance resources; legacy
    # ``owner_user_id`` is provenance, never a visibility predicate, so the
    # profile summary is included regardless of the recorded owner.
    session_id = "oas_profilesummary2"
    profile_id = "codex-cli-profile-other-owner"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id=profile_id,
                runtime_id="codex_cli",
                provider_id="openai",
                provider_label="Other Owner",
                credential_source=ProviderCredentialSource.OAUTH_VOLUME,
                runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME,
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                account_label="other owner account",
                owner_user_id=uuid.uuid4(),
            )
        )
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="codex_cli",
                profile_id=profile_id,
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                status=OAuthSessionStatus.SUCCEEDED,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
            )
        )
        await session.commit()

    async with client_app as client:
        response = await client.get(f"/api/v1/oauth-sessions/{session_id}")

    assert response.status_code == 200
    assert response.json()["profile_summary"] is not None
    assert response.json()["profile_summary"]["profile_id"] == profile_id

@pytest.mark.asyncio
async def test_create_codex_oauth_session_uses_configured_volume_defaults(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = {}

    monkeypatch.setenv("CODEX_VOLUME_NAME", "custom_codex_auth")
    monkeypatch.setenv("CODEX_VOLUME_PATH", "/runtime/codex-home")

    async def _capture_start(session_model, *, temporal_client_adapter):
        captured["volume_ref"] = session_model.volume_ref
        captured["volume_mount_path"] = session_model.volume_mount_path

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.start_oauth_session_workflow",
        _capture_start,
    )

    async with client_app as client:
        response = await client.post(
            "/api/v1/oauth-sessions",
            json={
                "runtime_id": "codex_cli",
                "profile_id": "codex-cli-configured-volume",
                "account_label": "codex account",
            },
        )

    assert response.status_code == 201
    assert captured["volume_ref"] == "custom_codex_auth"
    assert captured["volume_mount_path"] == "/runtime/codex-home"

@pytest.mark.asyncio
async def test_create_oauth_session_rejects_profile_owned_by_another_user(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Single-user (#4349): legacy ``owner_user_id`` never gates enrollment.
    # A profile recorded under another owner remains usable instance-wide.
    profile_id = "codex-cli-other-owner"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id=profile_id,
                runtime_id="codex_cli",
                provider_id="openai",
                provider_label="OpenAI",
                credential_source=ProviderCredentialSource.OAUTH_VOLUME,
                runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME,
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                account_label="other owner",
                owner_user_id=uuid.uuid4(),
            )
        )
        await session.commit()

    async def _capture_start(_session_model, *, temporal_client_adapter):
        return None

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.start_oauth_session_workflow",
        _capture_start,
    )

    async with client_app as client:
        response = await client.post(
            "/api/v1/oauth-sessions",
            json=_oauth_payload(profile_id),
        )

    assert response.status_code == 201
    assert response.json()["profile_id"] == profile_id

@pytest.mark.asyncio
async def test_create_oauth_session_resumes_non_stale_active_for_same_user(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_id = "codex-cli-busy-profile"

    async with db_base.async_session_maker() as session:
        active = ManagedAgentOAuthSession(
            session_id="oas_activeexisting1",
            runtime_id="codex_cli",
            profile_id=profile_id,
            status=OAuthSessionStatus.PENDING,
            requested_by_user_id="11111111-2222-4333-8444-555555555555",
            created_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        )
        session.add(active)
        await session.commit()

    async def _unexpected_start(_session_model, *, temporal_client_adapter):
        raise AssertionError("workflow start should not be called when resuming")

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.start_oauth_session_workflow",
        _unexpected_start,
    )
    monkeypatch.setattr(
        "api_service.services.oauth_session_service.get_oauth_session_workflow_status",
        lambda _session_id, *, temporal_client_adapter: _async_result("RUNNING"),
    )

    async with client_app as client:
        response = await client.post(
            "/api/v1/oauth-sessions", json=_oauth_payload(profile_id)
        )

    assert response.status_code == 200
    assert response.json()["session_id"] == "oas_activeexisting1"
    assert response.json()["status"] == OAuthSessionStatus.PENDING.value

    async with db_base.async_session_maker() as session:
        result = await session.execute(
            select(ManagedAgentOAuthSession).where(
                ManagedAgentOAuthSession.profile_id == profile_id
            )
        )
        assert len(result.scalars().all()) == 1


@pytest.mark.asyncio
async def test_create_oauth_session_resumes_newest_active_for_same_user(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_id = "codex-cli-duplicate-active-profile"
    now = datetime.now(timezone.utc)

    async with db_base.async_session_maker() as session:
        session.add_all(
            [
                ManagedAgentOAuthSession(
                    session_id="oas_olderactive001",
                    runtime_id="codex_cli",
                    profile_id=profile_id,
                    status=OAuthSessionStatus.AWAITING_USER,
                    requested_by_user_id="11111111-2222-4333-8444-555555555555",
                    created_at=now - timedelta(minutes=10),
                ),
                ManagedAgentOAuthSession(
                    session_id="oas_neweractive001",
                    runtime_id="codex_cli",
                    profile_id=profile_id,
                    status=OAuthSessionStatus.AWAITING_USER,
                    requested_by_user_id="11111111-2222-4333-8444-555555555555",
                    created_at=now - timedelta(minutes=5),
                ),
            ]
        )
        await session.commit()

    inspected_session_ids: list[str] = []

    async def _running_workflow(session_id: str, *, temporal_client_adapter) -> str:
        inspected_session_ids.append(session_id)
        return "RUNNING"

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.get_oauth_session_workflow_status",
        _running_workflow,
    )

    async with client_app as client:
        response = await client.post(
            "/api/v1/oauth-sessions", json=_oauth_payload(profile_id)
        )

    assert response.status_code == 200
    assert response.json()["session_id"] == "oas_neweractive001"
    assert inspected_session_ids == ["oas_neweractive001"]


@pytest.mark.asyncio
async def test_create_oauth_session_rejects_duplicate_connected_pty(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_id = "codex-cli-connected-profile"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id="oas_connectedactive1",
                runtime_id="codex_cli",
                profile_id=profile_id,
                status=OAuthSessionStatus.AWAITING_USER,
                session_transport="moonmind_pty_ws",
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                connected_at=datetime.now(timezone.utc),
                created_at=datetime.now(timezone.utc) - timedelta(minutes=5),
            )
        )
        await session.commit()

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.get_oauth_session_workflow_status",
        lambda _session_id, *, temporal_client_adapter: _async_result("RUNNING"),
    )

    async with client_app as client:
        response = await client.post(
            "/api/v1/oauth-sessions", json=_oauth_payload(profile_id)
        )

    assert response.status_code == 409
    assert response.json()["detail"] == "OAuth terminal is already connected for this profile."


@pytest.mark.asyncio
async def test_create_oauth_session_returns_503_when_active_status_is_unknown(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_id = "codex-cli-unverifiable-active-profile"
    active_session_id = "oas_unverifiable01"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=active_session_id,
                runtime_id="codex_cli",
                profile_id=profile_id,
                status=OAuthSessionStatus.AWAITING_USER,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                created_at=datetime.now(timezone.utc) - timedelta(minutes=5),
            )
        )
        await session.commit()

    async def _status_unavailable(_session_id: str, *, temporal_client_adapter) -> str | None:
        raise RuntimeError("Failed to inspect OAuth session workflow")

    async def _unexpected_start(_session_model, *, temporal_client_adapter) -> None:
        raise AssertionError("workflow start should not be called")

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.get_oauth_session_workflow_status",
        _status_unavailable,
    )
    monkeypatch.setattr(
        "api_service.services.oauth_session_service.start_oauth_session_workflow",
        _unexpected_start,
    )

    async with client_app as client:
        response = await client.post(
            "/api/v1/oauth-sessions", json=_oauth_payload(profile_id)
        )

    assert response.status_code == 503
    assert (
        response.json()["detail"]
        == "Unable to verify the active OAuth session. Please retry."
    )

    async with db_base.async_session_maker() as session:
        result = await session.execute(
            select(ManagedAgentOAuthSession).where(
                ManagedAgentOAuthSession.profile_id == profile_id
            )
        )
        rows = result.scalars().all()
    assert [row.session_id for row in rows] == [active_session_id]
    assert rows[0].status == OAuthSessionStatus.AWAITING_USER
    assert rows[0].completed_at is None
    assert rows[0].failure_reason is None


@pytest.mark.asyncio
async def test_create_oauth_session_replaces_active_row_without_running_workflow(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_id = "codex-cli-orphaned-active-profile"
    old_session_id = "oas_orphanedactive1"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=old_session_id,
                runtime_id="codex_cli",
                profile_id=profile_id,
                status=OAuthSessionStatus.PENDING,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                created_at=datetime.now(timezone.utc) - timedelta(minutes=5),
            )
        )
        await session.commit()

    started_session_ids: list[str] = []

    async def _capture_start(session_model, *, temporal_client_adapter) -> None:
        started_session_ids.append(session_model.session_id)

    async def _noop_stop(_session_model) -> None:
        return None

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.get_oauth_session_workflow_status",
        lambda _session_id, *, temporal_client_adapter: _async_result(None),
    )
    monkeypatch.setattr(
        "api_service.services.oauth_session_service.start_oauth_session_workflow",
        _capture_start,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._stop_oauth_auth_runner",
        _noop_stop,
    )

    async with client_app as client:
        response = await client.post(
            "/api/v1/oauth-sessions", json=_oauth_payload(profile_id)
        )

    assert response.status_code == 201
    assert response.json()["session_id"] != old_session_id
    assert started_session_ids == [response.json()["session_id"]]

    async with db_base.async_session_maker() as session:
        old_session = await session.get(ManagedAgentOAuthSession, old_session_id)
        assert old_session is not None
        assert old_session.status == OAuthSessionStatus.FAILED
        assert old_session.completed_at is not None
        assert old_session.failure_reason == "OAuth session workflow is not running"


@pytest.mark.asyncio
async def test_create_oauth_session_returns_conflict_for_another_users_active_session(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Single-user (#4349): one operator, one active enrollment per profile
    # credential. A session recorded under a legacy requester resumes for
    # the operator when its workflow is still running.
    profile_id = "codex-cli-other-user-busy-profile"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id="oas_otheruseractive1",
                runtime_id="codex_cli",
                profile_id=profile_id,
                status=OAuthSessionStatus.AWAITING_USER,
                requested_by_user_id="different-user",
                created_at=datetime.now(timezone.utc) - timedelta(minutes=5),
            )
        )
        await session.commit()

    async def _unexpected_start(_session_model, *, temporal_client_adapter):
        raise AssertionError("workflow start should not be called when resuming")

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.start_oauth_session_workflow",
        _unexpected_start,
    )
    monkeypatch.setattr(
        "api_service.services.oauth_session_service.get_oauth_session_workflow_status",
        lambda _session_id, *, temporal_client_adapter: _async_result("RUNNING"),
    )

    async with client_app as client:
        response = await client.post(
            "/api/v1/oauth-sessions", json=_oauth_payload(profile_id)
        )

    assert response.status_code == 200
    assert response.json()["session_id"] == "oas_otheruseractive1"

@pytest.mark.asyncio
async def test_create_oauth_session_marks_failed_when_workflow_start_fails(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_id = "codex-cli-start-failure"

    async def _raise_start(_session_model, *, temporal_client_adapter):
        raise RuntimeError("temporal unavailable")

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.start_oauth_session_workflow",
        _raise_start,
    )

    async with client_app as client:
        response = await client.post(
            "/api/v1/oauth-sessions",
            json=_oauth_payload(profile_id),
        )

    assert response.status_code == 503
    assert response.json()["detail"] == "Failed to start OAuth session workflow. Please retry."

    async with db_base.async_session_maker() as session:
        query = await session.execute(
            select(ManagedAgentOAuthSession)
            .where(ManagedAgentOAuthSession.profile_id == profile_id)
            .order_by(desc(ManagedAgentOAuthSession.created_at))
        )
        failed_row = query.scalars().first()
        assert failed_row is not None
        assert failed_row.status == OAuthSessionStatus.FAILED
        assert failed_row.failure_reason == "Failed to start OAuth session workflow"

@pytest.mark.asyncio
async def test_oauth_terminal_attach_returns_one_time_websocket_token(
    client_app: AsyncClient, _module_db
) -> None:
    session_id = "oas_terminalattach1"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="codex_cli",
                profile_id="codex-cli-terminal-attach",
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                status=OAuthSessionStatus.AWAITING_USER,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                terminal_session_id="term_oas_terminalattach1",
                terminal_bridge_id="br_oas_terminalattach1",
            )
        )
        await session.commit()

    async with client_app as client:
        response = await client.post(
            f"/api/v1/oauth-sessions/{session_id}/terminal/attach"
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["session_id"] == session_id
    assert payload["terminal_session_id"] == "term_oas_terminalattach1"
    assert payload["terminal_bridge_id"] == "br_oas_terminalattach1"
    assert payload["attach_token"]
    assert payload["attach_token"] in payload["websocket_url"]
    assert "docker" not in response.text.lower()

    async with db_base.async_session_maker() as session:
        row = await session.get(ManagedAgentOAuthSession, session_id)
        assert row is not None
        assert row.metadata_json is not None
        assert row.metadata_json["terminal_attach_token_sha256"] != payload["attach_token"]
        assert row.metadata_json["terminal_attach_token_used"] is False


@pytest.mark.asyncio
async def test_oauth_terminal_attach_rejects_existing_pty_connection(
    client_app: AsyncClient, _module_db
) -> None:
    session_id = "oas_terminalconnected1"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="claude_code",
                profile_id="claude-connected-terminal",
                status=OAuthSessionStatus.AWAITING_USER,
                session_transport="moonmind_pty_ws",
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                terminal_session_id="term_oas_terminalconnected1",
                terminal_bridge_id="br_oas_terminalconnected1",
                connected_at=datetime.now(timezone.utc),
            )
        )
        await session.commit()

    async with client_app as client:
        response = await client.post(
            f"/api/v1/oauth-sessions/{session_id}/terminal/attach"
        )

    assert response.status_code == 409
    assert response.json()["detail"] == "OAuth terminal already has an active connection."

@pytest.mark.asyncio
async def test_claude_oauth_terminal_attach_allows_awaiting_user_with_hash_only_token(
    client_app: AsyncClient, _module_db
) -> None:
    session_id = "oas_claudepaste01"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="claude_code",
                profile_id="claude_anthropic_terminal_ceremony",
                volume_ref="claude_auth_volume",
                volume_mount_path="/home/app/.claude",
                status=OAuthSessionStatus.AWAITING_USER,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                terminal_session_id="term_oas_claudepaste01",
                terminal_bridge_id="br_oas_claudepaste01",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            )
        )
        await session.commit()

    async with client_app as client:
        response = await client.post(
            f"/api/v1/oauth-sessions/{session_id}/terminal/attach"
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["session_id"] == session_id
    assert payload["terminal_session_id"] == "term_oas_claudepaste01"
    assert payload["terminal_bridge_id"] == "br_oas_claudepaste01"
    assert payload["attach_token"]
    assert payload["attach_token"] in payload["websocket_url"]

    async with db_base.async_session_maker() as session:
        row = await session.get(ManagedAgentOAuthSession, session_id)
        assert row is not None
        assert row.metadata_json is not None
        assert row.metadata_json["terminal_attach_token_sha256"] != payload["attach_token"]
        assert row.metadata_json["terminal_attach_token_used"] is False
        assert payload["attach_token"] not in str(row.metadata_json)

@pytest.mark.asyncio
async def test_oauth_terminal_attach_rejects_expired_session(
    client_app: AsyncClient, _module_db
) -> None:
    session_id = "oas_terminalexpired1"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="codex_cli",
                profile_id="codex-cli-terminal-expired",
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                status=OAuthSessionStatus.AWAITING_USER,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                terminal_session_id="term_oas_terminalexpired1",
                terminal_bridge_id="br_oas_terminalexpired1",
                expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
            )
        )
        await session.commit()

    async with client_app as client:
        response = await client.post(
            f"/api/v1/oauth-sessions/{session_id}/terminal/attach"
        )

    assert response.status_code == 410
    assert response.json()["detail"] == "OAuth terminal session has expired."

    async with db_base.async_session_maker() as session:
        row = await session.get(ManagedAgentOAuthSession, session_id)
        assert row is not None
        assert row.metadata_json is None

class _FakeWebSocket:
    def __init__(self) -> None:
        self.sent_json: list[dict[str, object]] = []
        self.sent_text: list[str] = []
        self.closed: list[int] = []

    async def send_json(self, payload: dict[str, object]) -> None:
        self.sent_json.append(payload)

    async def send_text(self, payload: str) -> None:
        self.sent_text.append(payload)

    async def close(self, code: int) -> None:
        self.closed.append(code)

class _FailingWritePtyAdapter(InMemoryPtyAdapter):
    async def write_bytes(self, data: bytes) -> None:
        raise BrokenPipeError("auth runner exited")

@pytest.mark.asyncio
async def test_oauth_terminal_message_handler_proxies_to_pty_with_safe_metadata() -> None:
    bridge = TerminalBridgeConnection(
        session_id="oas_terminalwspty1",
        terminal_bridge_id="br_oas_terminalwspty1",
        owner_user_id="11111111-2222-4333-8444-555555555555",
    )
    pty = InMemoryPtyAdapter()
    websocket = _FakeWebSocket()

    should_close, close_reason = await _handle_oauth_terminal_ws_message(
        {"text": '{"type":"input","data":"codex login\\n"}'},
        bridge=bridge,
        pty_adapter=pty,
        websocket=websocket,
    )
    assert should_close is False
    assert close_reason is None
    assert websocket.sent_json[-1] == {"type": "input_ack", "bytes": 12}

    await _handle_oauth_terminal_ws_message(
        {"text": '{"type":"resize","cols":100,"rows":30}'},
        bridge=bridge,
        pty_adapter=pty,
        websocket=websocket,
    )
    await _handle_oauth_terminal_ws_message(
        {"text": '{"type":"heartbeat"}'},
        bridge=bridge,
        pty_adapter=pty,
        websocket=websocket,
    )
    should_close, close_reason = await _handle_oauth_terminal_ws_message(
        {"text": '{"type":"close"}'},
        bridge=bridge,
        pty_adapter=pty,
        websocket=websocket,
    )

    assert should_close is True
    assert close_reason == "client_closed"
    assert pty.written == [b"codex login\n"]
    assert pty.resizes == [(100, 30)]
    assert websocket.closed == [1000]
    metadata = bridge.safe_metadata()
    assert metadata == {
        "terminal_heartbeat_count": 1,
        "terminal_input_event_count": 1,
        "terminal_output_event_count": 0,
        "terminal_last_cols": 100,
        "terminal_last_rows": 30,
    }
    assert "codex login" not in str(metadata)

@pytest.mark.asyncio
async def test_oauth_terminal_message_handler_closes_on_pty_write_failure() -> None:
    bridge = TerminalBridgeConnection(
        session_id="oas_terminalwsbroken1",
        terminal_bridge_id="br_oas_terminalwsbroken1",
        owner_user_id="11111111-2222-4333-8444-555555555555",
    )
    websocket = _FakeWebSocket()

    should_close, close_reason = await _handle_oauth_terminal_ws_message(
        {"text": '{"type":"input","data":"codex login\\n"}'},
        bridge=bridge,
        pty_adapter=_FailingWritePtyAdapter(),
        websocket=websocket,
    )

    assert should_close is True
    assert close_reason == "pty_disconnected"
    assert websocket.sent_json == [
        {"type": "error", "detail": "OAuth terminal PTY disconnected."}
    ]
    assert websocket.closed == [1011]

@pytest.mark.asyncio
async def test_oauth_terminal_output_sender_preserves_split_utf8_sequences() -> None:
    websocket = _FakeWebSocket()
    send_terminal_output = _make_terminal_output_sender(websocket)

    await send_terminal_output("Auth code: ".encode("utf-8") + b"\xe2")
    await send_terminal_output(b"\x82\xac\r\n")

    assert websocket.sent_text == ["Auth code: ", "€\r\n"]

@pytest.mark.asyncio
async def test_oauth_terminal_message_handler_rejects_generic_exec_frame() -> None:
    bridge = TerminalBridgeConnection(
        session_id="oas_terminalwsreject1",
        terminal_bridge_id="br_oas_terminalwsreject1",
        owner_user_id="11111111-2222-4333-8444-555555555555",
    )
    websocket = _FakeWebSocket()

    should_close, close_reason = await _handle_oauth_terminal_ws_message(
        {"text": '{"type":"docker_exec","command":"sh"}'},
        bridge=bridge,
        pty_adapter=InMemoryPtyAdapter(),
        websocket=websocket,
    )

    assert should_close is True
    assert close_reason == "generic Docker exec and task terminal frames are not supported"
    assert websocket.sent_json == [
        {
            "type": "error",
            "detail": "generic Docker exec and task terminal frames are not supported",
        }
    ]
    assert websocket.closed == [4400]

@pytest.mark.asyncio
async def test_finalize_oauth_session_rejects_failed_volume_verification(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = "oas_verifyfailed1"
    profile_id = "codex-cli-failed-verify"
    fallback_profile_id = "codex-cli-failed-verify-fallback"
    synced_runtimes: list[str] = []

    async with db_base.async_session_maker() as session:
        result = await session.execute(
            select(ManagedAgentProviderProfile).where(
                ManagedAgentProviderProfile.runtime_id == "codex_cli"
            )
        )
        for row in result.scalars():
            row.is_default = False
        await session.flush()
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="codex_cli",
                profile_id=profile_id,
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                status=OAuthSessionStatus.AWAITING_USER,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                account_label="codex account",
            )
        )
        session.add(
            ManagedAgentProviderProfile(
                profile_id=profile_id,
                runtime_id="codex_cli",
                provider_id="openai",
                provider_label="OpenAI",
                credential_source=ProviderCredentialSource.OAUTH_VOLUME,
                runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME,
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                enabled=True,
                is_default=True,
                priority=10_100,
                auth_state=ProviderProfileAuthState.CONNECTED,
            )
        )
        session.add(
            ManagedAgentProviderProfile(
                profile_id=fallback_profile_id,
                runtime_id="codex_cli",
                provider_id="openai",
                provider_label="OpenAI",
                credential_source=ProviderCredentialSource.SECRET_REF,
                runtime_materialization_mode=RuntimeMaterializationMode.API_KEY_ENV,
                secret_refs={"openai_api_key": "env://OPENAI_API_KEY"},
                # #3821: backend-derived isolation policy for
                # codex_cli/openai/api_key.
                clear_env_keys=[
                    "OPENAI_BASE_URL",
                    "OPENAI_ORG_ID",
                    "OPENAI_PROJECT",
                    "MINIMAX_API_KEY",
                ],
                max_parallel_runs=1,
                cooldown_after_429_seconds=300,
                enabled=True,
                is_default=False,
                priority=10_000,
                auth_state=ProviderProfileAuthState.CONNECTED,
                last_auth_method=ProviderProfileAuthMethod.SECRET_REF,
            )
        )
        await session.commit()

    stopped = {}
    failed_signal = {}

    async def _failed_verify(**_kwargs):
        return {"verified": False, "reason": "no_credentials_found"}

    async def _capture_stop(session_obj):
        stopped["session_id"] = session_obj.session_id
        stopped["container_name"] = session_obj.container_name

    async def _capture_fail_signal(session_id, reason, *, temporal_client_adapter):
        failed_signal["session_id"] = session_id
        failed_signal["reason"] = reason

    async def _fake_sync(*, session: AsyncSession, runtime_id: str, temporal_client_adapter) -> None:
        synced_runtimes.append(runtime_id)

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.providers.volume_verifiers.verify_volume_credentials",
        _failed_verify,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._stop_oauth_auth_runner",
        _capture_stop,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._fail_oauth_session_workflow",
        _capture_fail_signal,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions.sync_provider_profile_manager",
        _fake_sync,
    )

    async with db_base.async_session_maker() as session:
        row = await session.get(ManagedAgentOAuthSession, session_id)
        assert row is not None
        row.container_name = "moonmind_auth_oas_verifyfailed1"
        await session.commit()

    async with client_app as client:
        response = await client.post(f"/api/v1/oauth-sessions/{session_id}/finalize")

    assert response.status_code == 400
    assert response.json()["detail"] == "Volume verification failed: no_credentials_found"

    async with db_base.async_session_maker() as session:
        row = await session.get(ManagedAgentOAuthSession, session_id)
        assert row is not None
        assert row.status == OAuthSessionStatus.FAILED
        assert row.failure_reason == "Volume verification failed: no_credentials_found"
        profile = await session.get(ManagedAgentProviderProfile, profile_id)
        assert profile is not None
        assert profile.enabled is False
        assert profile.is_default is False
        assert profile.auth_state == ProviderProfileAuthState.VALIDATION_FAILED
        assert profile.disabled_reason == ProviderProfileDisabledReason.AUTH_INVALID
        fallback = await session.get(ManagedAgentProviderProfile, fallback_profile_id)
        assert fallback is not None
        assert fallback.is_default is True
    assert stopped == {
        "session_id": session_id,
        "container_name": "moonmind_auth_oas_verifyfailed1",
    }
    assert failed_signal == {
        "session_id": session_id,
        "reason": "Volume verification failed: no_credentials_found",
    }
    assert synced_runtimes == ["codex_cli"]

@pytest.mark.asyncio
async def test_finalize_oauth_session_registers_oauth_home_codex_profile(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = "oas_registercodex1"
    profile_id = "codex-cli-register-oauth"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="codex_cli",
                profile_id=profile_id,
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                status=OAuthSessionStatus.AWAITING_USER,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                account_label="codex account",
                metadata_json={
                    "provider_id": "openai",
                    "provider_label": "OpenAI",
                    "max_parallel_runs": 2,
                    "cooldown_after_429_seconds": 300,
                    "rate_limit_policy": "backoff",
                },
            )
        )
        await session.commit()

    stopped = {}
    completed_signal = {}

    async def _successful_verify(**kwargs):
        assert kwargs["runtime_id"] == "codex_cli"
        assert kwargs["volume_ref"] == "codex_auth_volume"
        assert kwargs["volume_mount_path"] == "/home/app/.codex"
        return {"verified": True, "found": ["auth.json"], "missing": []}

    async def _noop_sync(**_kwargs):
        return None

    async def _capture_stop(session_obj):
        stopped["session_id"] = session_obj.session_id
        stopped["container_name"] = session_obj.container_name

    async def _capture_complete_signal(signal_session_id, *, temporal_client_adapter):
        completed_signal["session_id"] = signal_session_id

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.providers.volume_verifiers.verify_volume_credentials",
        _successful_verify,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions.sync_provider_profile_manager",
        _noop_sync,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._stop_oauth_auth_runner",
        _capture_stop,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._complete_oauth_session_workflow",
        _capture_complete_signal,
    )

    async with db_base.async_session_maker() as session:
        row = await session.get(ManagedAgentOAuthSession, session_id)
        assert row is not None
        row.container_name = "moonmind_auth_oas_registercodex1"
        await session.commit()

    async with client_app as client:
        response = await client.post(f"/api/v1/oauth-sessions/{session_id}/finalize")

    assert response.status_code == 200

    async with db_base.async_session_maker() as session:
        profile = await session.get(ManagedAgentProviderProfile, profile_id)
        assert profile is not None
        assert profile.runtime_id == "codex_cli"
        assert profile.provider_id == "openai"
        assert profile.provider_label == "OpenAI"
        assert profile.credential_source == ProviderCredentialSource.OAUTH_VOLUME
        assert (
            profile.runtime_materialization_mode
            == RuntimeMaterializationMode.OAUTH_HOME
        )
        assert profile.volume_ref == "codex_auth_volume"
        assert profile.volume_mount_path == "/home/app/.codex"
        assert profile.max_parallel_runs == 1
    assert stopped == {
        "session_id": session_id,
        "container_name": "moonmind_auth_oas_registercodex1",
    }
    assert completed_signal == {"session_id": session_id}

@pytest.mark.asyncio
async def test_finalize_oauth_session_returns_projection_after_verifying_and_registering_states(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = "oas_finalizeprojection1"
    profile_id = "codex-cli-finalize-projection"
    observed_statuses: list[OAuthSessionStatus] = []

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="codex_cli",
                profile_id=profile_id,
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                status=OAuthSessionStatus.AWAITING_USER,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                account_label="codex account",
                metadata_json={
                    "provider_id": "openai",
                    "provider_label": "OpenAI",
                    "max_parallel_runs": 1,
                    "cooldown_after_429_seconds": 300,
                    "rate_limit_policy": "backoff",
                },
            )
        )
        await session.commit()

    async def _successful_verify(**_kwargs):
        async with db_base.async_session_maker() as session:
            row = await session.get(ManagedAgentOAuthSession, session_id)
            assert row is not None
            observed_statuses.append(row.status)
        return {"verified": True}

    async def _capture_sync(*, session: AsyncSession, runtime_id: str, temporal_client_adapter):
        row = await session.get(ManagedAgentOAuthSession, session_id)
        assert row is not None
        observed_statuses.append(row.status)
        assert runtime_id == "codex_cli"

    async def _noop_stop(_session_obj):
        return None

    async def _noop_complete(_session_id, *, temporal_client_adapter):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.providers.volume_verifiers.verify_volume_credentials",
        _successful_verify,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions.sync_provider_profile_manager",
        _capture_sync,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._stop_oauth_auth_runner",
        _noop_stop,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._complete_oauth_session_workflow",
        _noop_complete,
    )

    async with client_app as client:
        response = await client.post(
            f"/api/v1/oauth-sessions/{session_id}/finalize",
            json={"profile_id": "malicious-override"},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["session_id"] == session_id
    assert payload["profile_id"] == profile_id
    assert payload["status"] == OAuthSessionStatus.REGISTERING_PROFILE.value
    assert payload["profile_summary"] == {
        "profile_id": profile_id,
        "runtime_id": "codex_cli",
        "provider_id": "openai",
        "provider_label": "OpenAI",
        "credential_source": "oauth_volume",
        "runtime_materialization_mode": "oauth_home",
        "account_label": "codex account",
        "enabled": True,
        "is_default": False,
        "rate_limit_policy": "backoff",
    }
    assert observed_statuses == [
        OAuthSessionStatus.VERIFYING,
        OAuthSessionStatus.REGISTERING_PROFILE,
    ]
    async with db_base.async_session_maker() as session:
        profile = await session.get(ManagedAgentProviderProfile, profile_id)
        assert profile is not None
        assert profile.enabled is True
        assert profile.auth_state == ProviderProfileAuthState.CONNECTED
        assert profile.disabled_reason is None
        assert profile.last_auth_method == ProviderProfileAuthMethod.OAUTH_VOLUME
        assert profile.first_authenticated_at is not None
        assert profile.last_validated_at is not None
        pending_session = await session.get(ManagedAgentOAuthSession, session_id)
        assert pending_session is not None
        assert pending_session.completed_at is None

@pytest.mark.asyncio
async def test_finalize_oauth_session_is_idempotent_for_succeeded_session(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = "oas_finalizesucceeded1"
    profile_id = "codex-cli-finalize-succeeded"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id=profile_id,
                runtime_id="codex_cli",
                provider_id="openai",
                provider_label="OpenAI",
                credential_source=ProviderCredentialSource.OAUTH_VOLUME,
                runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME,
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                account_label="codex account",
                owner_user_id=None,
                enabled=True,
                auth_state=ProviderProfileAuthState.CONNECTED,
                disabled_reason=None,
                last_auth_method=ProviderProfileAuthMethod.OAUTH_VOLUME,
            )
        )
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="codex_cli",
                profile_id=profile_id,
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                status=OAuthSessionStatus.SUCCEEDED,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                account_label="codex account",
            )
        )
        await session.commit()

    async def _unexpected_verify(**_kwargs):
        raise AssertionError("succeeded finalize must not verify again")

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.providers.volume_verifiers.verify_volume_credentials",
        _unexpected_verify,
    )

    async with client_app as client:
        response = await client.post(f"/api/v1/oauth-sessions/{session_id}/finalize")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == OAuthSessionStatus.SUCCEEDED.value
    assert payload["profile_summary"]["profile_id"] == profile_id

@pytest.mark.asyncio
@pytest.mark.parametrize("signal_unavailable", [False, True])
async def test_finalize_oauth_session_is_idempotent_for_registering_profile_session(
    client_app: AsyncClient,
    _module_db,
    monkeypatch: pytest.MonkeyPatch,
    signal_unavailable: bool,
) -> None:
    session_id = f"oas_finalizeregistering{int(signal_unavailable)}"
    profile_id = f"codex-cli-finalize-registering-{int(signal_unavailable)}"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="codex_cli",
                profile_id=profile_id,
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                status=OAuthSessionStatus.REGISTERING_PROFILE,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                account_label="codex account",
                metadata_json={
                    "provider_id": "openai",
                    "provider_label": "OpenAI",
                    "rate_limit_policy": "backoff",
                },
            )
        )
        await session.commit()

    async def _unexpected_verify(**_kwargs):
        raise AssertionError("registering_profile finalize must not verify again")

    async def _noop_sync(**_kwargs):
        return None

    async def _noop_stop(_session_obj):
        return None

    signal_attempts = 0

    async def _complete(_session_id, *, temporal_client_adapter):
        nonlocal signal_attempts
        signal_attempts += 1
        if signal_unavailable and signal_attempts == 1:
            raise RuntimeError("Temporal unavailable")
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.providers.volume_verifiers.verify_volume_credentials",
        _unexpected_verify,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions.sync_provider_profile_manager",
        _noop_sync,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._stop_oauth_auth_runner",
        _noop_stop,
    )
    monkeypatch.setattr(
        "api_service.services.oauth_session_service.complete_oauth_session_workflow",
        _complete,
    )

    async with client_app as client:
        response = await client.post(f"/api/v1/oauth-sessions/{session_id}/finalize")
        if signal_unavailable:
            assert response.status_code == 503
            assert "Retry Finalize" in response.json()["detail"]
            response = await client.post(f"/api/v1/oauth-sessions/{session_id}/finalize")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == OAuthSessionStatus.REGISTERING_PROFILE.value
    assert payload["profile_summary"]["profile_id"] == profile_id

    async with db_base.async_session_maker() as session:
        profiles = (
            await session.execute(
                select(ManagedAgentProviderProfile).where(
                    ManagedAgentProviderProfile.profile_id == profile_id
                )
            )
        ).scalars().all()
        assert len(profiles) == 1
    assert signal_attempts == (2 if signal_unavailable else 1)

@pytest.mark.asyncio
async def test_finalize_oauth_session_rejects_expired_and_superseded_without_profile_mutation(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    expired_session_id = "oas_finalizeexpired1"
    superseded_session_id = "oas_finalizesuperseded1"
    profile_id = "codex-cli-finalize-superseded"

    async with db_base.async_session_maker() as session:
        session.add_all(
            [
                ManagedAgentOAuthSession(
                    session_id=expired_session_id,
                    runtime_id="codex_cli",
                    profile_id="codex-cli-finalize-expired",
                    volume_ref="codex_auth_volume",
                    volume_mount_path="/home/app/.codex",
                    status=OAuthSessionStatus.AWAITING_USER,
                    requested_by_user_id="11111111-2222-4333-8444-555555555555",
                    expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
                ),
                ManagedAgentOAuthSession(
                    session_id=superseded_session_id,
                    runtime_id="codex_cli",
                    profile_id=profile_id,
                    volume_ref="codex_auth_volume",
                    volume_mount_path="/home/app/.codex",
                    status=OAuthSessionStatus.AWAITING_USER,
                    requested_by_user_id="11111111-2222-4333-8444-555555555555",
                    created_at=datetime.now(timezone.utc) - timedelta(minutes=5),
                ),
                ManagedAgentOAuthSession(
                    session_id="oas_finalizenewer1",
                    runtime_id="codex_cli",
                    profile_id=profile_id,
                    volume_ref="codex_auth_volume",
                    volume_mount_path="/home/app/.codex",
                    status=OAuthSessionStatus.BRIDGE_READY,
                    requested_by_user_id="11111111-2222-4333-8444-555555555555",
                    created_at=datetime.now(timezone.utc),
                ),
            ]
        )
        await session.commit()

    async def _unexpected_verify(**_kwargs):
        raise AssertionError("invalid finalize must not verify volume")

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.providers.volume_verifiers.verify_volume_credentials",
        _unexpected_verify,
    )

    async with client_app as client:
        expired_response = await client.post(
            f"/api/v1/oauth-sessions/{expired_session_id}/finalize"
        )
        superseded_response = await client.post(
            f"/api/v1/oauth-sessions/{superseded_session_id}/finalize"
        )

    assert expired_response.status_code == 410
    assert superseded_response.status_code == 409

    async with db_base.async_session_maker() as session:
        assert await session.get(ManagedAgentProviderProfile, profile_id) is None
        assert (
            await session.get(ManagedAgentProviderProfile, "codex-cli-finalize-expired")
            is None
        )

@pytest.mark.asyncio
async def test_finalize_oauth_session_registers_claude_oauth_profile(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = "oas_registerclaude1"
    profile_id = "claude_anthropic"
    verify_seen_existing_profile = None
    synced_runtimes: list[str] = []

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="claude_code",
                profile_id=profile_id,
                volume_ref="claude_auth_volume",
                volume_mount_path="/home/app/.claude",
                status=OAuthSessionStatus.AWAITING_USER,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                account_label="Claude Anthropic OAuth",
                metadata_json={
                    "provider_id": "anthropic",
                    "provider_label": "Anthropic",
                    "max_parallel_runs": 3,
                    "cooldown_after_429_seconds": 900,
                    "rate_limit_policy": "backoff",
                },
            )
        )
        await session.commit()

    async def _successful_verify(**kwargs):
        nonlocal verify_seen_existing_profile
        assert kwargs["runtime_id"] == "claude_code"
        assert kwargs["volume_ref"] == "claude_auth_volume"
        assert kwargs["volume_mount_path"] == "/home/app/.claude"
        async with db_base.async_session_maker() as session:
            verify_seen_existing_profile = await session.get(
                ManagedAgentProviderProfile, profile_id
            )
        return {
            "verified": True,
            "status": "verified",
            "reason": "ok",
            "credentials_found_count": 1,
            "credentials_missing_count": 1,
        }

    async def _capture_sync(*, session: AsyncSession, runtime_id: str, temporal_client_adapter):
        synced_runtimes.append(runtime_id)

    async def _noop_stop(_session_obj):
        return None

    async def _noop_complete(_session_id, *, temporal_client_adapter):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.providers.volume_verifiers.verify_volume_credentials",
        _successful_verify,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions.sync_provider_profile_manager",
        _capture_sync,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._stop_oauth_auth_runner",
        _noop_stop,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._complete_oauth_session_workflow",
        _noop_complete,
    )

    async with client_app as client:
        response = await client.post(f"/api/v1/oauth-sessions/{session_id}/finalize")

    assert response.status_code == 200
    assert response.json()["status"] == OAuthSessionStatus.REGISTERING_PROFILE.value
    assert response.json()["profile_summary"]["profile_id"] == profile_id
    assert verify_seen_existing_profile is None

    async with db_base.async_session_maker() as session:
        row = await session.get(ManagedAgentOAuthSession, session_id)
        profile = await session.get(ManagedAgentProviderProfile, profile_id)
        assert row is not None
        assert row.status == OAuthSessionStatus.REGISTERING_PROFILE
        assert profile is not None
        assert profile.runtime_id == "claude_code"
        assert profile.provider_id == "anthropic"
        assert profile.provider_label == "Anthropic"
        assert profile.credential_source == ProviderCredentialSource.OAUTH_VOLUME
        assert (
            profile.runtime_materialization_mode
            == RuntimeMaterializationMode.OAUTH_HOME
        )
        assert profile.volume_ref == "claude_auth_volume"
        assert profile.volume_mount_path == "/home/app/.claude"
        assert profile.max_parallel_runs == 1
        assert "credentials" not in repr(profile.__dict__)
        # #3821: clear_env_keys now persists backend-derived key *names*
        # (e.g. ANTHROPIC_AUTH_TOKEN) as safe launch-isolation metadata.
        # The no-secret-values assertion must ignore those key names.
        _profile_repr_no_keys = repr(
            {
                k: v
                for k, v in profile.__dict__.items()
                if k not in ("clear_env_keys", "_sa_instance_state")
            }
        ).lower()
        assert "token" not in _profile_repr_no_keys
    assert synced_runtimes == ["claude_code"]

@pytest.mark.asyncio
async def test_finalize_oauth_session_rejects_other_users_claude_session_before_verify(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Single-user (#4349): sessions are credential-scoped, not requester
    # scoped. Finalize proceeds to volume verification for a legacy
    # requester; a failed verification still fails the session closed.
    session_id = "oas_claudeotheruser1"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="claude_code",
                profile_id="claude_anthropic_other_user",
                volume_ref="claude_auth_volume",
                volume_mount_path="/home/app/.claude",
                status=OAuthSessionStatus.AWAITING_USER,
                requested_by_user_id="different-user",
                account_label="Claude Anthropic OAuth",
            )
        )
        await session.commit()

    async def _failed_verify(**_kwargs):
        return {"verified": False, "reason": "test-verification-failed"}

    async def _noop_fail(_session_id, _reason, *, temporal_client_adapter):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.providers.volume_verifiers.verify_volume_credentials",
        _failed_verify,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._fail_oauth_session_workflow",
        _noop_fail,
    )

    async with client_app as client:
        response = await client.post(f"/api/v1/oauth-sessions/{session_id}/finalize")

    assert response.status_code == 400
    assert "test-verification-failed" in response.json()["detail"]

    async with db_base.async_session_maker() as session:
        row = await session.get(ManagedAgentOAuthSession, session_id)
        assert row is not None
        assert row.status == OAuthSessionStatus.FAILED

@pytest.mark.asyncio
async def test_create_claude_oauth_session_rejects_other_users_profile_id(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Single-user (#4349): legacy ``owner_user_id`` never gates enrollment.
    profile_id = "claude_anthropic_owned_elsewhere"
    owner_id = uuid.uuid4()

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id=profile_id,
                runtime_id="claude_code",
                provider_id="anthropic",
                provider_label="Anthropic",
                owner_user_id=owner_id,
                credential_source=ProviderCredentialSource.OAUTH_VOLUME,
                runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME,
                volume_ref="claude_auth_volume",
                volume_mount_path="/home/app/.claude",
                enabled=True,
            )
        )
        await session.commit()

    async def _capture_start(_session_model, *, temporal_client_adapter):
        return None

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.start_oauth_session_workflow",
        _capture_start,
    )

    async with client_app as client:
        response = await client.post(
            "/api/v1/oauth-sessions",
            json={
                "runtime_id": "claude_code",
                "profile_id": profile_id,
                "account_label": "Claude Anthropic OAuth",
            },
        )

    assert response.status_code == 201
    assert response.json()["profile_id"] == profile_id

@pytest.mark.asyncio
async def test_cancel_oauth_session_rejects_other_users_claude_session(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Single-user (#4349): cancel operates on the credential session,
    # regardless of the legacy recorded requester.
    session_id = "oas_claudecancelother1"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="claude_code",
                profile_id="claude_anthropic_cancel_other_user",
                volume_ref="claude_auth_volume",
                volume_mount_path="/home/app/.claude",
                status=OAuthSessionStatus.AWAITING_USER,
                requested_by_user_id="different-user",
                account_label="Claude Anthropic OAuth",
            )
        )
        await session.commit()

    cancelled = {}

    async def _capture_cancel(_session_id: str, *, temporal_client_adapter) -> None:
        cancelled["session_id"] = _session_id

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.cancel_oauth_session_workflow",
        _capture_cancel,
    )

    async with client_app as client:
        response = await client.post(f"/api/v1/oauth-sessions/{session_id}/cancel")

    assert response.status_code == 200
    assert cancelled["session_id"] == session_id

    async with db_base.async_session_maker() as session:
        row = await session.get(ManagedAgentOAuthSession, session_id)
        assert row is not None
        assert row.status == OAuthSessionStatus.CANCELLED

@pytest.mark.asyncio
async def test_reconnect_oauth_session_rejects_other_users_claude_session(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Single-user (#4349): reconnect operates on the credential session,
    # regardless of the legacy recorded requester.
    session_id = "oas_claudereconnectother1"
    profile_id = "claude_anthropic_reconnect_other_user"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="claude_code",
                profile_id=profile_id,
                volume_ref="claude_auth_volume",
                volume_mount_path="/home/app/.claude",
                status=OAuthSessionStatus.FAILED,
                requested_by_user_id="different-user",
                account_label="Claude Anthropic OAuth",
                metadata_json={"provider_id": "anthropic", "provider_label": "Anthropic"},
            )
        )
        await session.commit()

    async def _capture_start(_session_model, *, temporal_client_adapter) -> None:
        return None

    monkeypatch.setattr(
        "api_service.services.oauth_session_service.start_oauth_session_workflow",
        _capture_start,
    )

    async with client_app as client:
        response = await client.post(f"/api/v1/oauth-sessions/{session_id}/reconnect")

    assert response.status_code == 201

    async with db_base.async_session_maker() as session:
        query = await session.execute(
            select(ManagedAgentOAuthSession).where(
                ManagedAgentOAuthSession.profile_id == profile_id
            )
        )
        rows = query.scalars().all()
        assert len(rows) == 2
        assert session_id in {r.session_id for r in rows}

@pytest.mark.asyncio
async def test_claude_oauth_terminal_websocket_rejects_replayed_attach_token(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = "oas_claudewsreplay1"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="claude_code",
                profile_id="claude_anthropic_ws_replay",
                volume_ref="claude_auth_volume",
                volume_mount_path="/home/app/.claude",
                status=OAuthSessionStatus.AWAITING_USER,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                terminal_session_id="term_oas_claudewsreplay1",
                terminal_bridge_id="br_oas_claudewsreplay1",
                container_name="moonmind_auth_oas_claudewsreplay1",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            )
        )
        await session.commit()

    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._oauth_terminal_pty_adapter_factory",
        lambda **_kwargs: InMemoryPtyAdapter(),
    )

    async with client_app as client:
        attach_response = await client.post(
            f"/api/v1/oauth-sessions/{session_id}/terminal/attach"
        )

    assert attach_response.status_code == 200
    token = attach_response.json()["attach_token"]

    async with db_base.async_session_maker() as session:
        row = await session.get(ManagedAgentOAuthSession, session_id)
        assert row is not None
        assert row.metadata_json is not None
        row.metadata_json = {
            **row.metadata_json,
            "terminal_attach_token_used": True,
        }
        await session.commit()

    class _CloseOnlyWebSocket:
        def __init__(self) -> None:
            self.closed: list[int] = []
            self.accepted = False

        async def close(self, code: int) -> None:
            self.closed.append(code)

        async def accept(self) -> None:
            self.accepted = True
            raise AssertionError("replayed tokens must fail before websocket accept")

    websocket = _CloseOnlyWebSocket()
    await oauth_terminal_websocket(websocket, session_id, token)

    assert websocket.closed == [4403]
    assert websocket.accepted is False


@pytest.mark.asyncio
async def test_oauth_terminal_websocket_rejects_connection_established_after_attach(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = "oas_claudewsalreadyconnected1"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="claude_code",
                profile_id="claude_anthropic_ws_connected",
                status=OAuthSessionStatus.AWAITING_USER,
                session_transport="moonmind_pty_ws",
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                terminal_session_id="term_oas_claudewsalreadyconnected1",
                terminal_bridge_id="br_oas_claudewsalreadyconnected1",
                container_name="moonmind_auth_oas_claudewsalreadyconnected1",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            )
        )
        await session.commit()

    async with client_app as client:
        attach_response = await client.post(
            f"/api/v1/oauth-sessions/{session_id}/terminal/attach"
        )

    assert attach_response.status_code == 200
    token = attach_response.json()["attach_token"]

    async with db_base.async_session_maker() as session:
        row = await session.get(ManagedAgentOAuthSession, session_id)
        assert row is not None
        row.connected_at = datetime.now(timezone.utc)
        await session.commit()

    def _unexpected_pty_adapter(**_kwargs):
        raise AssertionError("a second PTY process must not be created")

    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._oauth_terminal_pty_adapter_factory",
        _unexpected_pty_adapter,
    )

    class _CloseOnlyWebSocket:
        def __init__(self) -> None:
            self.closed: list[int] = []
            self.accepted = False

        async def close(self, code: int) -> None:
            self.closed.append(code)

        async def accept(self) -> None:
            self.accepted = True
            raise AssertionError("duplicate connections must fail before accept")

    websocket = _CloseOnlyWebSocket()
    await oauth_terminal_websocket(websocket, session_id, token)

    assert websocket.closed == [4403]
    assert websocket.accepted is False


class _RunningLoginPtyAdapter(InMemoryPtyAdapter):
    """A provider login process that keeps running until the test ends it."""

    def __init__(self) -> None:
        super().__init__()
        self._pending_output: asyncio.Queue[bytes | None] = asyncio.Queue()

    def emit(self, chunk: bytes | None) -> None:
        self._pending_output.put_nowait(chunk)

    async def output_chunks(self):
        while (chunk := await self._pending_output.get()) is not None:
            yield chunk


class _BrowserWebSocket(_FakeWebSocket):
    def __init__(self) -> None:
        super().__init__()
        self.incoming: asyncio.Queue[dict[str, object]] = asyncio.Queue()

    async def accept(self) -> None:
        return None

    async def receive(self) -> dict[str, object]:
        return await self.incoming.get()


async def _wait_for_terminal_text(websocket: _BrowserWebSocket, expected: str) -> None:
    for _ in range(200):
        if expected in "".join(websocket.sent_text):
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"terminal output never contained {expected!r}")


@pytest.mark.asyncio
async def test_claude_oauth_terminal_reconnect_reaches_the_running_login(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A phone that drops the socket while signing in keeps its pending login.

    The returned code only works for the ``claude auth login`` process that
    printed the URL, so reconnecting must not start another login process.
    """
    session_id = "oas_claudewsreconnect1"
    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="claude_code",
                profile_id="claude_anthropic_ws_reconnect",
                status=OAuthSessionStatus.AWAITING_USER,
                session_transport="moonmind_pty_ws",
                requested_by_user_id=TEST_PRINCIPAL_ID,
                terminal_session_id=f"term_{session_id}",
                terminal_bridge_id=f"br_{session_id}",
                container_name=f"moonmind_auth_{session_id}",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            )
        )
        await session.commit()

    created: list[_RunningLoginPtyAdapter] = []

    def _create_login_pty(**_kwargs) -> _RunningLoginPtyAdapter:
        adapter = _RunningLoginPtyAdapter()
        created.append(adapter)
        return adapter

    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._oauth_terminal_pty_adapter_factory",
        _create_login_pty,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.terminal_bridge._retained_login_ptys", {}
    )

    async def _attach_token() -> str:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            response = await client.post(
                f"/api/v1/oauth-sessions/{session_id}/terminal/attach"
            )
        assert response.status_code == 200
        return response.json()["attach_token"]

    login_prompt = (
        "visit: https://claude.com/cai/oauth/authorize?state=first\r\n"
        "Paste code here if prompted > "
    )
    first_browser = _BrowserWebSocket()
    first_connection = asyncio.create_task(
        oauth_terminal_websocket(first_browser, session_id, await _attach_token())
    )
    try:
        for _ in range(200):
            if created:
                break
            await asyncio.sleep(0.01)
        assert len(created) == 1
        login = created[0]
        login.emit(login_prompt.encode("utf-8"))
        await _wait_for_terminal_text(first_browser, "Paste code here")

        # The phone leaves for the sign-in tab and its socket drops.
        first_browser.incoming.put_nowait({"type": "websocket.disconnect"})
        await asyncio.wait_for(first_connection, timeout=5)
        assert login.closed is False

        second_browser = _BrowserWebSocket()
        second_connection = asyncio.create_task(
            oauth_terminal_websocket(second_browser, session_id, await _attach_token())
        )
        await _wait_for_terminal_text(second_browser, "Paste code here")
        second_browser.incoming.put_nowait(
            {
                "type": "websocket.receive",
                "text": '{"type":"input","data":"code#first\\r"}',
            }
        )
        for _ in range(200):
            if login.written:
                break
            await asyncio.sleep(0.01)

        assert len(created) == 1
        assert login.written == [b"code#first\r"]
        assert "".join(second_browser.sent_text) == login_prompt

        second_browser.incoming.put_nowait({"type": "websocket.disconnect"})
        await asyncio.wait_for(second_connection, timeout=5)
    finally:
        for adapter in created:
            adapter.emit(None)
        await asyncio.sleep(0.05)
        first_connection.cancel()


@pytest.mark.asyncio
async def test_finalize_failed_verification_disables_existing_profile(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed OAuth verification must leave the visible profile disabled.

    The generic finalize path (used by Codex/Gemini OAuth, not just the
    Claude-only validate endpoint) must mark the profile
    auth_state=validation_failed / disabled_reason=auth_invalid, not only fail
    the OAuth session.
    """
    session_id = "oas_failverify_disable1"
    profile_id = "codex-cli-failverify-disable"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id=profile_id,
                runtime_id="codex_cli",
                provider_id="openai",
                credential_source=ProviderCredentialSource.OAUTH_VOLUME,
                runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME,
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                enabled=True,
                auth_state=ProviderProfileAuthState.CONNECTED,
            )
        )
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="codex_cli",
                profile_id=profile_id,
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                status=OAuthSessionStatus.AWAITING_USER,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                account_label="codex account",
            )
        )
        await session.commit()

    async def _failed_verify(**_kwargs):
        return {"verified": False, "reason": "no_credentials_found"}

    async def _noop_stop(_session_obj):
        return None

    async def _noop_fail(_session_id, _reason, *, temporal_client_adapter):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.providers.volume_verifiers.verify_volume_credentials",
        _failed_verify,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._stop_oauth_auth_runner",
        _noop_stop,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._fail_oauth_session_workflow",
        _noop_fail,
    )

    async with client_app as client:
        response = await client.post(f"/api/v1/oauth-sessions/{session_id}/finalize")

    assert response.status_code == 400

    async with db_base.async_session_maker() as session:
        oauth_session = await session.get(ManagedAgentOAuthSession, session_id)
        assert oauth_session is not None
        assert oauth_session.status == OAuthSessionStatus.FAILED

        profile = await session.get(ManagedAgentProviderProfile, profile_id)
        assert profile is not None
        assert profile.enabled is False
        assert profile.auth_state == ProviderProfileAuthState.VALIDATION_FAILED
        assert (
            profile.disabled_reason.value
            if profile.disabled_reason
            else None
        ) == "auth_invalid"
        readiness = (profile.command_behavior or {}).get("auth_readiness", {})
        assert readiness.get("connected") is False
        assert readiness.get("failure_reason") == "no_credentials_found"


@pytest.mark.asyncio
async def test_finalize_success_stamps_oauth_home_overrides_and_readiness(
    client_app: AsyncClient, _module_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OAuth-after-setup profiles persist documented home_path_overrides."""
    session_id = "oas_claude_homeoverrides1"
    profile_id = "claude-code-home-overrides"

    async with db_base.async_session_maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="claude_code",
                profile_id=profile_id,
                volume_ref="claude_auth_volume",
                volume_mount_path="/home/app/.claude",
                status=OAuthSessionStatus.AWAITING_USER,
                requested_by_user_id="11111111-2222-4333-8444-555555555555",
                account_label="claude account",
                metadata_json={
                    "provider_id": "anthropic",
                    "provider_label": "Anthropic",
                },
            )
        )
        await session.commit()

    async def _successful_verify(**_kwargs):
        return {"verified": True}

    async def _noop_sync(**_kwargs):
        return None

    async def _noop_stop(_session_obj):
        return None

    async def _noop_complete(_session_id, *, temporal_client_adapter):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.providers.volume_verifiers.verify_volume_credentials",
        _successful_verify,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions.sync_provider_profile_manager",
        _noop_sync,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._stop_oauth_auth_runner",
        _noop_stop,
    )
    monkeypatch.setattr(
        "api_service.api.routers.oauth_sessions._complete_oauth_session_workflow",
        _noop_complete,
    )

    async with client_app as client:
        response = await client.post(f"/api/v1/oauth-sessions/{session_id}/finalize")

    assert response.status_code == 200

    async with db_base.async_session_maker() as session:
        profile = await session.get(ManagedAgentProviderProfile, profile_id)
        assert profile is not None
        assert profile.auth_state == ProviderProfileAuthState.CONNECTED
        assert profile.home_path_overrides == {
            "CLAUDE_HOME": "/home/app/.claude",
            "CLAUDE_CONFIG_DIR": "/home/app/.claude",
        }
        behavior = profile.command_behavior or {}
        assert behavior.get("auth_strategy") == "claude_credential_methods"
        assert behavior.get("auth_status_label") == "Claude OAuth ready"
        assert behavior.get("auth_readiness", {}).get("connected") is True
