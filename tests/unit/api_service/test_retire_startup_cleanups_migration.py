"""Finished startup cleanups run once as a data migration.

MoonLadderStudios/MoonMind#5500: the Codex/OpenRouter stock-seed retirement,
the OpenCode Go legacy-model upgrade and the retired preset deactivation used
to repeat on every API start. Each test starts from a database that still
holds the legacy row shape, written the way the earlier seeders wrote it, and
asserts the row's state after the upgrade. Operator-owned rows stay as they
were.
"""

from __future__ import annotations

import importlib
from unittest.mock import patch
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.orm import Session

from api_service.db.models import (
    Base,
    ManagedAgentProviderProfile,
    ManagedAgentRateLimitPolicy,
    Preset,
    PresetScopeType,
    ProviderCredentialSource,
    ProviderProfileAuthState,
    ProviderProfileDisabledReason,
    RuntimeMaterializationMode,
)

MIGRATION = "api_service.migrations.versions.417_retire_startup_cleanups"

RETIRED_PRESET_SLUGS = (
    "pentest-recon",
    "speckit-orchestrate",
    "moonspec-orchestrate",
    "jira-orchestrate",
    "jira-breakdown-orchestrate",
    "github-issue-orchestrate",
    "github-issue-breakdown-orchestrate",
    "document-update-orchestrate",
)


@pytest.fixture
def engine(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path}/migration.db")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


def _upgrade(engine) -> None:
    migration = importlib.import_module(MIGRATION)
    with engine.begin() as connection, patch.object(
        migration, "op", Operations(MigrationContext.configure(connection))
    ):
        migration.upgrade()


def _profile(engine, profile_id: str) -> ManagedAgentProviderProfile:
    with Session(engine) as session:
        profile = session.get(ManagedAgentProviderProfile, profile_id)
        assert profile is not None
        session.expunge(profile)
        return profile


def test_migration_chains_onto_the_single_alembic_head():
    migration = importlib.import_module(MIGRATION)
    assert migration.down_revision == "416_retire_unused_tables"
    assert len(migration.revision) <= 32
    config = Config("api_service/migrations/alembic.ini")
    config.set_main_option("script_location", "api_service/migrations")
    script = ScriptDirectory.from_config(config)
    # Later migrations may extend the chain past this revision.
    heads = script.get_heads()
    assert len(heads) == 1
    assert migration.revision in {
        revision.revision for revision in script.walk_revisions(head=heads[0])
    }


# --- Codex/OpenRouter stock seed (MoonLadderStudios/MoonMind#4538) ---------


def _codex_openrouter_seed(**overrides) -> ManagedAgentProviderProfile:
    """The ``codex_openrouter_qwen36_plus`` row as the earlier seeder wrote it."""

    values = dict(
        profile_id="codex_openrouter_qwen36_plus",
        runtime_id="codex_cli",
        provider_id="openrouter",
        provider_label="OpenRouter",
        default_model="qwen/qwen3.6-plus",
        credential_source=ProviderCredentialSource.SECRET_REF,
        runtime_materialization_mode=RuntimeMaterializationMode.COMPOSITE,
        secret_refs={"provider_api_key": "env://OPENROUTER_API_KEY"},
        env_template={"OPENROUTER_API_KEY": {"from_secret_ref": "provider_api_key"}},
        file_templates=[
            {
                "path": "{{runtime_support_dir}}/codex-home/config.toml",
                "format": "toml",
                "merge_strategy": "replace",
                "content_template": {
                    "model_provider": "openrouter",
                    "model_providers": {
                        "openrouter": {
                            "name": "OpenRouter",
                            "env_key": "OPENROUTER_API_KEY",
                        }
                    },
                },
                "permissions": "0600",
            }
        ],
        home_path_overrides={"CODEX_HOME": "{{runtime_support_dir}}/codex-home"},
        command_behavior={"suppress_default_model_flag": True},
        account_label="Codex CLI via OpenRouter (auto-seeded)",
        enabled=True,
        is_default=False,
        auth_state=ProviderProfileAuthState.CONNECTED,
        max_parallel_runs=4,
        cooldown_after_429_seconds=300,
        rate_limit_policy=ManagedAgentRateLimitPolicy.BACKOFF,
        max_lease_duration_seconds=7200,
    )
    values.update(overrides)
    return ManagedAgentProviderProfile(**values)


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        # Rows written before tiers existed carry the blank backfilled tier.
        {
            "model_tiers": [
                {
                    "label": "Runtime default",
                    "model": None,
                    "effort": None,
                    "parameters": {},
                    "annotations": {},
                }
            ]
        },
        {"default_model": "qwen/qwen3.6-plus:free"},
    ],
)
def test_upgrade_retires_the_untouched_codex_openrouter_seed(engine, overrides):
    with Session(engine) as session:
        session.add(_codex_openrouter_seed(**overrides))
        session.commit()

    _upgrade(engine)

    retired = _profile(engine, "codex_openrouter_qwen36_plus")
    assert retired.enabled is False
    assert retired.is_default is False
    assert retired.auth_state == ProviderProfileAuthState.NOT_CONFIGURED
    assert retired.disabled_reason == ProviderProfileDisabledReason.MISSING_CREDENTIALS
    # Retirement only stops implicit selection; the row's configuration stays.
    assert retired.runtime_id == "codex_cli"
    assert retired.default_model == overrides.get("default_model", "qwen/qwen3.6-plus")
    assert retired.secret_refs == {"provider_api_key": "env://OPENROUTER_API_KEY"}


@pytest.mark.parametrize(
    "overrides",
    [
        {"default_model": "openrouter/acme-custom"},
        {"default_effort": "high"},
        {"account_label": "My OpenRouter"},
        {"secret_refs": {"provider_api_key": "db://operator-key"}},
        {"model_overrides": {"codex_profile_name": "custom"}},
        {
            "file_templates": [
                {
                    "path": "{{runtime_support_dir}}/codex-home/config.toml",
                    "content_template": {"model": "custom"},
                }
            ]
        },
        {
            "model_tiers": [
                {
                    "label": "Fast",
                    "model": "qwen/qwen3.6-plus",
                    "effort": "low",
                    "parameters": {},
                    "annotations": {},
                }
            ]
        },
        {"is_default": True},
        {"default_selected_by_operator": True},
        {
            "enabled": False,
            "disabled_reason": ProviderProfileDisabledReason.USER_DISABLED,
        },
        {"disabled_reason": ProviderProfileDisabledReason.POLICY_DISABLED},
    ],
)
def test_upgrade_preserves_a_customized_codex_openrouter_profile(engine, overrides):
    with Session(engine) as session:
        session.add(_codex_openrouter_seed(**overrides))
        session.commit()
    before = _profile(engine, "codex_openrouter_qwen36_plus")

    _upgrade(engine)

    after = _profile(engine, "codex_openrouter_qwen36_plus")
    for column in ManagedAgentProviderProfile.__table__.columns:
        assert getattr(after, column.key) == getattr(before, column.key), column.key


# --- OpenCode Go legacy default model ---------------------------------------

LEGACY_GO_MODEL = "opencode-go/muse-spark-1.2-contributor"
CURRENT_GO_MODEL = "opencode-go/muse-spark-1.3-contributor"


def _opencode_go_profile(**overrides) -> ManagedAgentProviderProfile:
    values = dict(
        profile_id="opencode-go-default",
        runtime_id="opencode",
        provider_id="opencode-go",
        provider_label="OpenCode Go",
        default_model=LEGACY_GO_MODEL,
        default_effort="xhigh",
        credential_source=ProviderCredentialSource.SECRET_REF,
        runtime_materialization_mode=RuntimeMaterializationMode.COMPOSITE,
        secret_refs={"opencode_api_key": "env://OPENCODE_API_KEY"},
        account_label="OpenCode Go",
        enabled=True,
        is_default=False,
        auth_state=ProviderProfileAuthState.CONNECTED,
        command_behavior={
            "auth_state": "connected",
            "runtime_revalidation_failure": {"attempts": 3, "model": LEGACY_GO_MODEL},
        },
    )
    values.update(overrides)
    return ManagedAgentProviderProfile(**values)


@pytest.mark.parametrize(
    "legacy_tier",
    [
        # Created before bootstrap populated the tier contract.
        {
            "label": "Runtime default",
            "model": None,
            "effort": "xhigh",
            "parameters": {},
            "annotations": {},
        },
        {
            "label": "Muse Spark 1.2 Contributor",
            "model": LEGACY_GO_MODEL,
            "effort": "xhigh",
            "parameters": {},
            "annotations": {},
        },
    ],
)
def test_upgrade_moves_the_bootstrap_owned_opencode_go_profile_to_the_current_model(
    engine, legacy_tier
):
    with Session(engine) as session:
        session.add(_opencode_go_profile(model_tiers=[legacy_tier]))
        session.commit()

    _upgrade(engine)

    migrated = _profile(engine, "opencode-go-default")
    assert migrated.default_model == CURRENT_GO_MODEL
    assert migrated.model_tiers == [
        {
            "label": "Muse Spark 1.3 Contributor",
            "model": CURRENT_GO_MODEL,
            "effort": "xhigh",
            "parameters": {},
            "annotations": {},
        }
    ]
    assert migrated.default_model_tier == 1
    # The revalidation fingerprint omits the model, so a failure recorded for
    # the old model must not suppress probes of the new one.
    assert migrated.command_behavior == {"auth_state": "connected"}
    assert migrated.enabled is True
    assert migrated.secret_refs == {"opencode_api_key": "env://OPENCODE_API_KEY"}


@pytest.mark.parametrize(
    "overrides",
    [
        {
            "model_tiers": [
                {
                    "label": "Custom",
                    "model": "opencode-go/operator-model",
                    "effort": "high",
                    "parameters": {},
                    "annotations": {},
                }
            ]
        },
        {
            "model_tiers": [
                {
                    "label": "Muse Spark 1.2 Contributor",
                    "model": LEGACY_GO_MODEL,
                    "effort": "low",
                    "parameters": {},
                    "annotations": {},
                }
            ]
        },
        {
            "model_tiers": [
                {
                    "label": "Runtime default",
                    "model": None,
                    "effort": "xhigh",
                    "parameters": {"temperature": 0.2},
                    "annotations": {},
                }
            ]
        },
        {
            "model_tiers": [
                {
                    "label": "Runtime default",
                    "model": None,
                    "effort": "xhigh",
                    "parameters": {},
                    "annotations": {},
                },
                {
                    "label": "Second",
                    "model": LEGACY_GO_MODEL,
                    "effort": "xhigh",
                    "parameters": {},
                    "annotations": {},
                },
            ]
        },
        # Another profile, or the Go profile on an operator-chosen model.
        {"profile_id": "operator-go", "account_label": "Operator Go"},
        {"default_model": "opencode-go/operator-model"},
    ],
)
def test_upgrade_preserves_operator_authored_opencode_go_policy(engine, overrides):
    with Session(engine) as session:
        session.add(_opencode_go_profile(**overrides))
        session.commit()
    profile_id = overrides.get("profile_id", "opencode-go-default")
    before = _profile(engine, profile_id)

    _upgrade(engine)

    after = _profile(engine, profile_id)
    for column in ManagedAgentProviderProfile.__table__.columns:
        assert getattr(after, column.key) == getattr(before, column.key), column.key


# --- Retired preset seeds ---------------------------------------------------


def _preset(slug: str, **overrides) -> Preset:
    values = dict(
        slug=slug,
        scope_type=None,
        scope_ref=None,
        title="Retired Preset",
        description="Legacy preset",
        seed_source="previous-install/retired-preset.yaml",
        tags=[],
        required_capabilities=[],
        is_active=True,
    )
    values.update(overrides)
    return Preset(**values)


def _presets(engine) -> dict[str, bool]:
    with Session(engine) as session:
        return {
            preset.slug: preset.is_active
            for preset in session.scalars(sa.select(Preset))
        }


@pytest.mark.parametrize("slug", RETIRED_PRESET_SLUGS)
def test_upgrade_deactivates_each_retired_deployment_owned_preset(engine, slug):
    with Session(engine) as session:
        session.add(_preset(slug))
        session.add(
            _preset("jira-implement", seed_source="presets/jira-implement.yaml")
        )
        session.commit()

    _upgrade(engine)

    assert _presets(engine) == {slug: False, "jira-implement": True}


@pytest.mark.parametrize("slug", RETIRED_PRESET_SLUGS)
def test_upgrade_deactivates_retired_seeds_awaiting_single_user_conversion(
    engine, slug
):
    # Before the guarded single-user conversion, deployment seeds keep the
    # legacy global scope. The conversion later clears the scope without
    # touching is_active, and nothing after it deactivates retired seeds.
    with Session(engine) as session:
        session.add(_preset(slug, scope_type=PresetScopeType.GLOBAL))
        session.commit()

    _upgrade(engine)

    assert _presets(engine) == {slug: False}


@pytest.mark.parametrize("slug", RETIRED_PRESET_SLUGS)
@pytest.mark.parametrize(
    "overrides",
    [
        {"seed_source": None},
        {"seed_source": ""},
        {"seed_source": "  "},
        {"created_by": uuid4()},
        {"created_by": uuid4(), "seed_source": None},
        {"scope_type": PresetScopeType.PERSONAL, "scope_ref": "operator"},
        {"scope_type": PresetScopeType.GLOBAL, "created_by": uuid4()},
        {"scope_type": PresetScopeType.GLOBAL, "seed_source": None},
    ],
)
def test_upgrade_keeps_operator_presets_with_a_retired_slug_active(
    engine, slug, overrides
):
    with Session(engine) as session:
        session.add(_preset(slug, **overrides))
        session.commit()

    _upgrade(engine)

    assert _presets(engine) == {slug: True}


def test_upgrade_is_harmless_to_repeat(engine):
    with Session(engine) as session:
        session.add(_codex_openrouter_seed())
        session.add(
            _opencode_go_profile(
                model_tiers=[
                    {
                        "label": "Runtime default",
                        "model": None,
                        "effort": "xhigh",
                        "parameters": {},
                        "annotations": {},
                    }
                ]
            )
        )
        session.add(_preset("speckit-orchestrate"))
        session.commit()

    _upgrade(engine)
    first = (
        _profile(engine, "codex_openrouter_qwen36_plus").auth_state,
        _profile(engine, "opencode-go-default").model_tiers,
        _presets(engine),
    )
    _upgrade(engine)

    assert (
        _profile(engine, "codex_openrouter_qwen36_plus").auth_state,
        _profile(engine, "opencode-go-default").model_tiers,
        _presets(engine),
    ) == first
