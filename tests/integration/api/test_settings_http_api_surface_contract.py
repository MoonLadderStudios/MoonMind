from __future__ import annotations


import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api_service.auth_providers import get_instance_access
from api_service.db import base as db_base
from api_service.db.models import (
    Base,
    ManagedAgentProviderProfile,
    ProviderCredentialSource,
    SettingsAuditEvent,
    SettingsOverride,
)
from api_service.main import app
from moonmind.security.operator_admission import OperatorAdmission

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]

SETTINGS_USER_DEP = get_instance_access


@pytest_asyncio.fixture
async def settings_http_api_db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/settings-http.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    original = db_base.async_session_maker
    db_base.async_session_maker = session_maker
    # Admitted operator: no person, account row or synthetic subject.
    app.dependency_overrides[SETTINGS_USER_DEP] = lambda: OperatorAdmission(
        via="loopback"
    )
    try:
        yield session_maker
    finally:
        app.dependency_overrides.pop(SETTINGS_USER_DEP, None)
        db_base.async_session_maker = original
        await engine.dispose()


async def _row_counts(session_maker) -> tuple[int, int]:
    async with session_maker() as session:
        overrides = (await session.execute(select(SettingsOverride))).scalars().all()
        audits = (await session.execute(select(SettingsAuditEvent))).scalars().all()
    return len(overrides), len(audits)


async def test_mm657_catalog_contract_exposes_all_documented_sections(
    settings_http_api_db,
):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        provider = await client.get(
            "/api/v1/settings/catalog",
            params={"section": "providers-secrets"},
        )
        user_workspace = await client.get(
            "/api/v1/settings/catalog",
            params={"section": "user-workspace"},
        )
        operations = await client.get(
            "/api/v1/settings/catalog",
            params={"section": "operations"},
        )

    assert provider.status_code == 200
    assert provider.json()["section"] == "providers-secrets"
    assert provider.json()["categories"]
    assert user_workspace.status_code == 200
    assert user_workspace.json()["section"] == "user-workspace"
    assert user_workspace.json()["categories"]
    assert operations.status_code == 200
    assert operations.json()["section"] == "operations"
    assert operations.json()["categories"]


async def test_mm657_validate_and_preview_do_not_commit_or_audit(
    settings_http_api_db, monkeypatch
):
    # The shipped catalog has no worker_reload setting; preview one of our own.
    from api_service.api.routers import settings as settings_router
    from api_service.services.settings_catalog import (
        _REGISTRY,
        SettingRegistryEntry,
        SettingsCatalogService,
    )

    reload_entry = SettingRegistryEntry(
        key="test.worker_reload_mode",
        title="Worker Reload Mode",
        category="Test",
        section="user-workspace",
        value_type="enum",
        ui="select",
        default_value="permissive",
        apply_mode="worker_reload",
        requires_reload=True,
        options=(("permissive", "Permissive"), ("allowlist", "Allowlist")),
        applies_to=("workflow_runtime",),
        order=99,
    )

    def _factory(*args, **kwargs):
        kwargs.setdefault("registry", (*_REGISTRY, reload_entry))
        return SettingsCatalogService(*args, **kwargs)

    monkeypatch.setattr(settings_router, "SettingsCatalogService", _factory)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        validate = await client.post(
            "/api/v1/settings/validate",
            json={
                "changes": {"workflow.default_publish_mode": "branch"},
                "expected_versions": {"workflow.default_publish_mode": 1},
            },
        )
        preview = await client.post(
            "/api/v1/settings/preview",
            json={
                "changes": {"test.worker_reload_mode": "allowlist"},
                "expected_versions": {"test.worker_reload_mode": 1},
            },
        )
        publish_mode = await client.get(
            "/api/v1/settings/effective/workflow.default_publish_mode",
        )
        reload_setting = await client.get(
            "/api/v1/settings/effective/test.worker_reload_mode",
        )

    assert validate.status_code == 200
    assert validate.json()["accepted"] is True
    assert preview.status_code == 200
    assert preview.json()["accepted"] is True
    assert preview.json()["diffs"][0]["after"]["value"] == "allowlist"
    assert preview.json()["reload_requirements"][0]["key"] == "test.worker_reload_mode"
    assert publish_mode.json()["value"] != "branch"
    assert reload_setting.json()["value"] != "allowlist"
    assert await _row_counts(settings_http_api_db) == (0, 0)


async def test_mm657_all_api_families_are_contract_covered(settings_http_api_db):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        catalog = await client.get("/api/v1/settings/catalog")
        effective_all = await client.get("/api/v1/settings/effective")
        effective_one = await client.get(
            "/api/v1/settings/effective/workflow.default_publish_mode"
        )
        validate = await client.post(
            "/api/v1/settings/validate",
            json={
                "changes": {"workflow.default_publish_mode": "branch"},
                "expected_versions": {"workflow.default_publish_mode": 1},
            },
        )
        preview = await client.post(
            "/api/v1/settings/preview",
            json={
                "changes": {"workflow.default_publish_mode": "branch"},
                "expected_versions": {"workflow.default_publish_mode": 1},
            },
        )
        update = await client.patch(
            "/api/v1/settings",
            json={
                "changes": {"workflow.default_publish_mode": "branch"},
                "expected_versions": {"workflow.default_publish_mode": 1},
            },
        )
        reset = await client.delete(
            "/api/v1/settings/workflow.default_publish_mode"
        )
        audit = await client.get("/api/v1/settings/audit")

    assert catalog.status_code == 200
    assert effective_all.status_code == 200
    assert effective_one.status_code == 200
    assert validate.status_code == 200
    assert preview.status_code == 200
    assert update.status_code == 200
    assert reset.status_code == 200
    assert audit.status_code == 200
    assert audit.json()["items"]


async def test_mm659_failed_write_produces_redacted_audit_event(
    settings_http_api_db,
):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        rejected = await client.patch(
            "/api/v1/settings",
            headers={"x-request-id": "mm659-failed-write"},
            json={
                "changes": {"integrations.github.token_ref": "ghp_raw_plaintext"},
                "expected_versions": {"integrations.github.token_ref": 1},
                "reason": "configure integration token",
            },
        )
        audit = await client.get(
            "/api/v1/settings/audit",
            params={"key": "integrations.github.token_ref"},
        )

    assert rejected.status_code == 400
    assert "ghp_raw_plaintext" not in rejected.text
    assert audit.status_code == 200
    item = audit.json()["items"][0]
    assert item["event_type"] == "settings.override.rejected"
    assert item["validation_outcome"] == "rejected"
    assert item["request_id"] == "mm659-failed-write"
    assert item["redacted"] is True
    assert item["new_value"] is None
    assert "ghp_raw_plaintext" not in audit.text


async def test_mm657_validate_preview_structured_errors_and_redaction(
    settings_http_api_db,
):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        denied = await client.post(
            "/api/v1/settings/preview",
            json={
                "changes": {"workflow.default_publish_mode": "branch"},
            },
        )

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        missing_ref = await client.post(
            "/api/v1/settings/preview",
            json={
                "changes": {"integrations.github.token_ref": "db://missing-token"},
                "expected_versions": {"integrations.github.token_ref": 1},
            },
        )
        invalid_key = await client.post(
            "/api/v1/settings/validate",
            json={
                "changes": {"workflow.github_token": "env://TOKEN"},
                "expected_versions": {"workflow.github_token": 1},
            },
        )
        secret_ref = await client.patch(
            "/api/v1/settings",
            json={
                "changes": {"integrations.github.token_ref": "db://missing-token"},
                "expected_versions": {"integrations.github.token_ref": 1},
            },
        )
        provider_profile = await client.patch(
            "/api/v1/settings",
            json={
                "changes": {"workflow.default_provider_profile_ref": "missing-profile"},
                "expected_versions": {"workflow.default_provider_profile_ref": 1},
            },
        )
        requires_confirmation = await client.patch(
            "/api/v1/settings",
            json={
                "changes": {"workflow.operation_mode": "maintenance"},
                "expected_versions": {"workflow.operation_mode": 1},
            },
        )

    assert denied.status_code == 200
    assert denied.json()["accepted"] is True
    assert missing_ref.status_code == 200
    assert missing_ref.json()["accepted"] is False
    assert missing_ref.json()["issues_by_key"]["integrations.github.token_ref"][0][
        "code"
    ] == "secret_ref_unresolved"
    assert missing_ref.json()["diffs"][0]["redacted"] is True
    assert "missing-token" not in missing_ref.text
    assert invalid_key.status_code == 404
    assert invalid_key.json()["error"] == "setting_not_exposed"
    assert secret_ref.status_code == 400
    assert secret_ref.json()["error"] == "secret_ref_not_resolvable"
    assert "missing-token" not in secret_ref.text
    assert provider_profile.status_code == 400
    assert provider_profile.json()["error"] == "provider_profile_not_found"
    assert requires_confirmation.status_code == 428
    assert requires_confirmation.json()["error"] == "requires_confirmation"


async def test_mm664_restored_reference_diagnostics_surface_broken_resources(
    settings_http_api_db,
):
    async with settings_http_api_db() as session:
        session.add_all(
            [
                SettingsOverride(
                    key="integrations.github.token_ref",
                    value_json="db://restored-missing-secret",
                    value_version=7,
                ),
                SettingsOverride(
                    key="workflow.default_provider_profile_ref",
                    value_json="restored-missing-profile",
                    value_version=3,
                ),
            ]
        )
        await session.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        missing_refs = await client.get(
            "/api/v1/settings/diagnostics",
        )

    assert missing_refs.status_code == 200
    missing_values = missing_refs.json()["values"]
    github_diagnostics = missing_values["integrations.github.token_ref"][
        "diagnostics"
    ]
    profile_diagnostics = missing_values["workflow.default_provider_profile_ref"][
        "diagnostics"
    ]
    assert github_diagnostics[0]["code"] == "unresolved_secret_ref"
    assert github_diagnostics[0]["details"]["status"] == "missing"
    assert profile_diagnostics[0]["code"] == "provider_profile_not_found"
    assert "restored-secret-plaintext" not in missing_refs.text

    async with settings_http_api_db() as session:
        override = (
            await session.execute(
                select(SettingsOverride).where(
                    SettingsOverride.scope.is_(None),
                    SettingsOverride.key == "workflow.default_provider_profile_ref",
                )
            )
        ).scalar_one()
        override.value_json = "restored-oauth-profile"
        session.add(
            ManagedAgentProviderProfile(
                profile_id="restored-oauth-profile",
                runtime_id="codex",
                provider_id="openai",
                credential_source=ProviderCredentialSource.OAUTH_VOLUME,
                enabled=True,
                volume_ref=None,
            )
        )
        await session.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        oauth_gap = await client.get(
            "/api/v1/settings/diagnostics",
            params={
                "key": "workflow.default_provider_profile_ref",
            },
        )

    assert oauth_gap.status_code == 200
    oauth_profile = oauth_gap.json()["values"]["workflow.default_provider_profile_ref"]
    assert oauth_profile["diagnostics"][0]["code"] == (
        "provider_profile_oauth_volume_missing"
    )
    assert oauth_profile["diagnostics"][0]["details"] == {
        "profile_id": "restored-oauth-profile",
        "credential_source": "oauth_volume",
        "launch_blocker": True,
        "blocks": ["launch", "readiness"],
    }


async def test_new_work_defaults_save_reload_conflict_and_reset(settings_http_api_db):
    keys = ("workflow.default_runtime", "workflow.default_provider_profile_ref")
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        proposal = {
            "changes": {keys[0]: "claude_code", keys[1]: None},
            "expected_versions": {key: 1 for key in keys},
            "reason": "Updated from Providers & Secrets.",
        }
        validated = await client.post("/api/v1/settings/validate", json=proposal)
        assert validated.status_code == 200
        assert validated.json()["accepted"] is True
        preview = await client.post("/api/v1/settings/preview", json=proposal)
        assert preview.status_code == 200
        assert all(
            row["after"]["activation_state"] == "active"
            for row in preview.json()["diffs"]
        )
        saved = await client.patch("/api/v1/settings", json=proposal)
        assert saved.status_code == 200
        for key in keys:
            value = saved.json()["values"][key]
            assert value["activation_state"] == "active"
            assert value["active"] is True
            assert value["pending_value"] is None
            assert value["apply_mode"] in {"next_workflow", "next_launch"}

        updated = await client.patch(
            "/api/v1/settings",
            json={
                "changes": {keys[0]: "codex_cli"},
                "expected_versions": {
                    keys[0]: saved.json()["values"][keys[0]]["value_version"]
                },
            },
        )
        assert updated.status_code == 200
        stale = await client.patch("/api/v1/settings", json=proposal)
        assert stale.status_code == 409
        assert stale.json()["error"] == "version_conflict"
        catalog = await client.get("/api/v1/settings/catalog?section=user-workspace")
        assert catalog.status_code == 200
        rows = {
            row["key"]: row
            for group in catalog.json()["categories"].values()
            for row in group
        }
        assert rows[keys[0]]["effective_value"] == "codex_cli"
        assert rows[keys[1]]["effective_value"] is None
        for key in keys:
            effective = await client.get(f"/api/v1/settings/effective/{key}")
            assert effective.status_code == 200
            assert (
                effective.json()["activation_state"]
                == rows[key]["activation_state"]
                == "active"
            )
            assert effective.json()["pending_value"] is None
            reset = await client.delete(f"/api/v1/settings/{key}")
            assert reset.status_code == 200
            assert reset.json()["source"] != "instance_override"
        audit = await client.get("/api/v1/settings/audit", params={"key": keys[0]})
        assert any(
            event["reason"] == proposal["reason"] for event in audit.json()["items"]
        )
