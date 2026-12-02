"""MM-713 local-first Settings smoke test.

Drives the local-first walkthrough described in
`docs/Security/SettingsLocalFirstBringUp.md` end-to-end against a freshly
created sqlite database and the real `api_service.main.app`. The test runs
under the required `integration_ci` suite so any regression in the minimum
local-first path is caught on every PR.

The smoke test intentionally exercises only:

1. The empty-state catalog (no overrides yet).
2. Managed-secret creation.
3. A SecretRef-backed Settings override.
4. The cross-check via the secret-usage API.
5. Reset returning to inheritance.

Anything beyond the smallest path through the Settings system is covered
by other suites (see §9 of the walkthrough doc).
"""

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
    ManagedSecret,
    SecretStatus,
    SettingsAuditEvent,
    SettingsOverride,
)
from api_service.main import app
from moonmind.security.operator_admission import OperatorAdmission

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.integration,
    pytest.mark.integration_ci,
]

SETTINGS_USER_DEP = get_instance_access

# The SecretRef that the local-first operator creates. The plaintext that
# we POST never appears in any later response or persisted row.
LOCAL_SECRET_SLUG = "github-pat-local"
LOCAL_SECRET_REF = f"db://{LOCAL_SECRET_SLUG}"
PLACEHOLDER_PLAINTEXT = "ghp_local_first_plaintext_only_in_request"
TOKEN_KEY = "integrations.github.token_ref"


@pytest_asyncio.fixture
async def local_first_db(tmp_path):
    """Freshly bootstrapped sqlite session — emulates a clean local deploy."""

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/settings-local-first-smoke.db"
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    original = db_base.async_session_maker
    db_base.async_session_maker = session_maker

    app.dependency_overrides[SETTINGS_USER_DEP] = lambda: OperatorAdmission(
        via="loopback"
    )
    try:
        yield session_maker
    finally:
        app.dependency_overrides.pop(SETTINGS_USER_DEP, None)
        db_base.async_session_maker = original
        await engine.dispose()


async def test_local_first_walkthrough_runs_end_to_end(local_first_db):
    """Walkthrough §1–§5 must succeed against a clean local install."""

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # --- §1 Empty-state catalog read (SettingsSystem.md §5.1, §10, §29.8) ---
        catalog = await client.get(
            "/api/v1/settings/catalog",
            params={"section": "user-workspace"},
        )
        assert catalog.status_code == 200
        catalog_body = catalog.json()
        # On a clean install, the SecretRef descriptor lives in Providers
        # & Secrets; the user-workspace catalog need not expose it. Confirm
        # that *no* descriptor leaks plaintext-shaped keys regardless.
        for descriptors in catalog_body["categories"].values():
            for descriptor in descriptors:
                assert "plaintext" not in descriptor
                assert "ciphertext" not in descriptor
                assert "resolved_value" not in descriptor
                assert descriptor["source"] in {
                    "default",
                    "config_file",
                    "environment",
                }
                assert descriptor["source_explanation"]

        inherited = await client.get("/api/v1/settings/effective")
        assert inherited.status_code == 200, inherited.text
        inherited_body = inherited.json()["values"][TOKEN_KEY]

        # --- §2 Managed secret creation (§14.1, §22.2) ---
        created = await client.post(
            "/api/v1/secrets",
            json={"slug": LOCAL_SECRET_SLUG, "plaintext": PLACEHOLDER_PLAINTEXT},
        )
        assert created.status_code == 201, created.text
        created_body = created.json()
        assert created_body["slug"] == LOCAL_SECRET_SLUG
        assert created_body["secretRef"] == LOCAL_SECRET_REF
        # The plaintext we sent must never come back in the response body.
        assert PLACEHOLDER_PLAINTEXT not in created.text

        # --- §3 SecretRef-backed override (§5.3, §10.4, §29.5, §29.6) ---
        bound = await client.patch(
            "/api/v1/settings",
            json={
                "changes": {TOKEN_KEY: LOCAL_SECRET_REF},
                "expected_versions": {TOKEN_KEY: 1},
                "reason": "Local-first smoke wiring",
            },
        )
        assert bound.status_code == 200, bound.text
        bound_body = bound.json()
        token_value = bound_body["values"][TOKEN_KEY]
        # A SecretRef descriptor backed by a resolvable `db://` reference is
        # canonicalized to `secret_ref` per SettingsSystem.md §7.6. Plain
        # `instance_override` is the source for a SecretRef descriptor with
        # a non-`db://` reference (e.g. `env://`). Either is valid evidence
        # that the override row was recorded; the invariant in §29.8 is that
        # *a* source is always reported.
        assert token_value["source"] in {"secret_ref", "instance_override"}
        assert token_value["value"] == LOCAL_SECRET_REF
        change_events = bound_body["change_events"]
        assert any(
            event["event_type"] == "setting_changed" and event["key"] == TOKEN_KEY
            for event in change_events
        )
        # The plaintext never crosses the settings boundary.
        assert PLACEHOLDER_PLAINTEXT not in bound.text

        # --- §4 Cross-check via secret usage view (§14.4) ---
        usage = await client.get(f"/api/v1/secrets/{LOCAL_SECRET_SLUG}/usage")
        assert usage.status_code == 200, usage.text
        usage_body = usage.json()
        assert usage_body["secretRef"] == LOCAL_SECRET_REF
        assert any(
            consumer["settingKey"] == TOKEN_KEY
            and consumer["objectName"] == f"Instance setting {TOKEN_KEY}"
            and consumer["consumerType"] == "setting_override"
            for consumer in usage_body["usages"]
        )
        assert PLACEHOLDER_PLAINTEXT not in usage.text

        # --- §5 Reset returns to inheritance (§5.4, §29.9) ---
        reset = await client.delete(f"/api/v1/settings/{TOKEN_KEY}")
        assert reset.status_code == 200, reset.text
        reset_body = reset.json()
        # After reset the SecretRef descriptor falls back to inherited values
        # (default/config/environment) — never to a SecretRef-typed source.
        assert reset_body["source"] in {"default", "config_file", "environment"}
        assert reset_body["source"] != "secret_ref"
        assert reset_body["source"] == inherited_body["source"]
        assert reset_body["value"] == inherited_body["value"]
        assert reset_body["value_version"] > token_value["value_version"]

        # An editor loaded before reset must not silently recreate the binding.
        stale = await client.patch(
            "/api/v1/settings",
            json={
                "changes": {TOKEN_KEY: LOCAL_SECRET_REF},
                "expected_versions": {TOKEN_KEY: token_value["value_version"]},
            },
        )
        assert stale.status_code == 409, stale.text
        assert stale.json()["error"] == "version_conflict"
        after_stale = await client.get("/api/v1/settings/effective")
        assert after_stale.status_code == 200, after_stale.text
        for field in ("value", "source", "value_version"):
            assert after_stale.json()["values"][TOKEN_KEY][field] == reset_body[field]

        reset_usage = await client.get(f"/api/v1/secrets/{LOCAL_SECRET_SLUG}/usage")
        assert reset_usage.status_code == 200, reset_usage.text
        assert not any(
            consumer["settingKey"] == TOKEN_KEY
            for consumer in reset_usage.json()["usages"]
        )
        assert PLACEHOLDER_PLAINTEXT not in reset_usage.text

    # --- Persistence-level guarantees (§22.1, §22.8, §29.4) ---
    async with local_first_db() as session:
        leftover = (
            await session.execute(
                select(SettingsOverride).where(SettingsOverride.key == TOKEN_KEY)
            )
        ).scalars().all()
        # Reset removes the value but retains its generation, without changing
        # inherited defaults or resurrecting the secret reference after conflict.
        assert len(leftover) == 1
        assert leftover[0].is_reset is True
        assert leftover[0].value_json is None
        assert leftover[0].value_version == reset_body["value_version"]

        audit_rows = (
            await session.execute(
                select(SettingsAuditEvent)
                .where(SettingsAuditEvent.key == TOKEN_KEY)
                .order_by(SettingsAuditEvent.created_at)
            )
        ).scalars().all()
        assert audit_rows, "Settings changes must be audited."
        assert {"settings.override.updated", "settings.override.reset"} <= {
            row.event_type for row in audit_rows
        }
        for row in audit_rows:
            # Audit policy for `integrations.github.token_ref` declares
            # `redact=True`. SecretRef descriptors are allowed to keep the
            # reference value for usage-trace reasons, but never plaintext.
            assert row.redacted is True
            for payload in (row.old_value_json, row.new_value_json):
                if payload is not None:
                    assert PLACEHOLDER_PLAINTEXT not in str(payload)

        secret_rows = (
            await session.execute(
                select(ManagedSecret).where(ManagedSecret.slug == LOCAL_SECRET_SLUG)
            )
        ).scalars().all()
        assert len(secret_rows) == 1
        assert secret_rows[0].status == SecretStatus.ACTIVE


async def test_local_first_catalog_loads_with_no_persisted_overrides(local_first_db):
    """An operator with an empty database must be able to read the catalog
    for every section without errors — the local-first baseline (§3 goal 10).
    """

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        for section in ("user-workspace", "providers-secrets", "operations"):
            response = await client.get(
                "/api/v1/settings/catalog", params={"section": section}
            )
            assert response.status_code == 200, response.text
            categories = response.json()["categories"]
            # Even on a fresh install every catalog section returns at
            # least one descriptor or an empty container — but never an
            # error or a plaintext leak.
            assert isinstance(categories, dict)
            for descriptors in categories.values():
                for descriptor in descriptors:
                    assert "plaintext" not in descriptor
                    assert "ciphertext" not in descriptor
                    assert descriptor.get("source_explanation")
