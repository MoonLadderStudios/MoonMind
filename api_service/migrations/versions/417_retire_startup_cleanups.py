"""Run three finished startup cleanups once, at upgrade.

MoonLadderStudios/MoonMind#5500. API startup used to repeat these on every
boot, although each one can only change rows written by an earlier release:

* Retire the untouched stock Codex/OpenRouter seed
  ``codex_openrouter_qwen36_plus`` (MoonLadderStudios/MoonMind#4538): disable
  it for implicit selection and keep its configuration. A row that differs
  from the stock seed in any way the operator could have chosen is kept as is.
* Move the bootstrap-owned ``opencode-go-default`` profile off the retired
  ``opencode-go/muse-spark-1.2-contributor`` model. Only a sole tier that
  bootstrap wrote is replaced; custom or multi-tier policies are kept. The
  stale revalidation failure is cleared because its fingerprint omits the
  model, so it would otherwise suppress probes of the new model. Startup only
  applied this while OpenCode was enabled; the upgrade applies it regardless,
  which is the state that profile reached as soon as OpenCode was enabled.
* Deactivate the deployment-owned seed rows of presets whose YAML was
  removed, including seeds still in the legacy global scope that the
  single-user conversion has not yet cleared. Seed sync never deletes rows,
  so without this the retired presets stay offered. Operator presets with
  the same slug stay active.

Each predicate matches the rows the startup code it replaces would have
changed. Re-running the upgrade is harmless: changed rows no longer match.
Downgrade restores nothing, because the earlier state was the defect these
cleanups repair.

Revision ID: 417_retire_startup_cleanups
Revises: 416_retire_unused_tables
"""

from __future__ import annotations

import logging
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "417_retire_startup_cleanups"
down_revision = "416_retire_unused_tables"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_PROFILES = sa.table(
    "managed_agent_provider_profiles",
    sa.column("profile_id", sa.String()),
    sa.column("runtime_id", sa.String()),
    sa.column("provider_id", sa.String()),
    sa.column("account_label", sa.String()),
    sa.column("default_model", sa.String()),
    sa.column("default_effort", sa.String()),
    sa.column("model_tiers", sa.JSON()),
    sa.column("default_model_tier", sa.Integer()),
    sa.column("model_overrides", sa.JSON()),
    sa.column("secret_refs", sa.JSON()),
    sa.column("home_path_overrides", sa.JSON()),
    sa.column("command_behavior", sa.JSON()),
    sa.column("file_templates", sa.JSON()),
    sa.column("enabled", sa.Boolean()),
    sa.column("is_default", sa.Boolean()),
    sa.column("default_selected_by_operator", sa.Boolean()),
    sa.column("auth_state", sa.String()),
    sa.column("disabled_reason", sa.String()),
)

_PRESETS = sa.table(
    "presets",
    sa.column("slug", sa.String()),
    sa.column("scope_type", sa.String()),
    sa.column("created_by", sa.String()),
    sa.column("seed_source", sa.String()),
    sa.column("is_active", sa.Boolean()),
    sa.column("updated_at", sa.DateTime(timezone=True)),
)

_CODEX_OPENROUTER_PROFILE_ID = "codex_openrouter_qwen36_plus"
_CODEX_OPENROUTER_MODELS = frozenset({"qwen/qwen3.6-plus", "qwen/qwen3.6-plus:free"})

_GO_PROFILE_ID = "opencode-go-default"
_LEGACY_GO_MODEL = "opencode-go/muse-spark-1.2-contributor"
_CURRENT_GO_MODEL = "opencode-go/muse-spark-1.3-contributor"
_CURRENT_GO_DISPLAY = "Muse Spark 1.3 Contributor"
_BOOTSTRAP_GO_LABELS = frozenset(
    {"", "Runtime default", "Muse Spark 1.2 Contributor", _CURRENT_GO_DISPLAY}
)

_RETIRED_PRESET_SLUGS = (
    "pentest-recon",
    "speckit-orchestrate",
    "moonspec-orchestrate",
    "jira-orchestrate",
    "jira-breakdown-orchestrate",
    "github-issue-orchestrate",
    "github-issue-breakdown-orchestrate",
    "document-update-orchestrate",
)


def _is_untouched_codex_openrouter_seed(row: dict[str, Any]) -> bool:
    if row["runtime_id"] != "codex_cli" or row["provider_id"] != "openrouter":
        return False
    if row["account_label"] != "Codex CLI via OpenRouter (auto-seeded)":
        return False
    if str(row["default_model"] or "").strip() not in _CODEX_OPENROUTER_MODELS:
        return False
    if row["default_effort"] is not None:
        return False
    tiers = row["model_tiers"]
    if tiers not in (None, []):
        # A row inserted without tiers holds one derived tier: blank Runtime
        # default, or Legacy default mirroring the seeded model.
        if not (
            isinstance(tiers, list)
            and len(tiers) == 1
            and isinstance(tiers[0], dict)
            and str(tiers[0].get("model") or "").strip()
            in {"", *_CODEX_OPENROUTER_MODELS}
            and not str(tiers[0].get("effort") or "").strip()
            and not tiers[0].get("parameters")
            and not tiers[0].get("annotations")
        ):
            return False
    if row["model_overrides"] not in (None, {}):
        return False
    if row["secret_refs"] != {"provider_api_key": "env://OPENROUTER_API_KEY"}:
        return False
    if row["home_path_overrides"] != {
        "CODEX_HOME": "{{runtime_support_dir}}/codex-home"
    }:
        return False
    if row["command_behavior"] != {"suppress_default_model_flag": True}:
        return False
    templates = row["file_templates"]
    if not isinstance(templates, list) or not templates:
        return False
    first = templates[0] if isinstance(templates[0], dict) else {}
    content = first.get("content_template")
    providers = content.get("model_providers") if isinstance(content, dict) else None
    openrouter = providers.get("openrouter") if isinstance(providers, dict) else None
    if not isinstance(openrouter, dict):
        return False
    if openrouter.get("env_key") != "OPENROUTER_API_KEY":
        return False
    if row["disabled_reason"] in ("user_disabled", "policy_disabled"):
        return False
    return (
        row["is_default"] is not True
        and row["default_selected_by_operator"] is not True
    )


def _bootstrap_owned_go_tiers(row: dict[str, Any]) -> bool:
    tiers = list(row["model_tiers"] or [])
    if not tiers:
        return True
    if len(tiers) != 1 or not isinstance(tiers[0], dict):
        return False
    tier = tiers[0]
    effort = str(tier.get("effort") or "").strip()
    return (
        str(tier.get("model") or "").strip() in {"", _LEGACY_GO_MODEL}
        and str(tier.get("label") or "").strip() in _BOOTSTRAP_GO_LABELS
        and (not effort or effort == str(row["default_effort"] or "xhigh"))
        and tier.get("parameters") in (None, {})
        and tier.get("annotations") in (None, {})
    )


def _retire_codex_openrouter_seed(connection) -> None:
    row = (
        connection.execute(
            sa.select(_PROFILES).where(
                _PROFILES.c.profile_id == _CODEX_OPENROUTER_PROFILE_ID
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return
    if not _is_untouched_codex_openrouter_seed(dict(row)):
        logger.warning(
            "Kept customized provider profile %s; review it manually.",
            _CODEX_OPENROUTER_PROFILE_ID,
        )
        return
    connection.execute(
        _PROFILES.update()
        .where(_PROFILES.c.profile_id == _CODEX_OPENROUTER_PROFILE_ID)
        .values(
            enabled=False,
            is_default=False,
            auth_state="not_configured",
            disabled_reason="missing_credentials",
        )
    )


def _upgrade_opencode_go_model(connection) -> None:
    row = (
        connection.execute(
            sa.select(_PROFILES).where(_PROFILES.c.profile_id == _GO_PROFILE_ID)
        )
        .mappings()
        .first()
    )
    if row is None or str(row["default_model"] or "").strip() != _LEGACY_GO_MODEL:
        return
    if not _bootstrap_owned_go_tiers(dict(row)):
        return
    behavior = dict(row["command_behavior"] or {})
    behavior.pop("runtime_revalidation_failure", None)
    values: dict[str, Any] = {
        "default_model": _CURRENT_GO_MODEL,
        "model_tiers": [
            {
                "label": _CURRENT_GO_DISPLAY,
                "model": _CURRENT_GO_MODEL,
                "effort": str(row["default_effort"] or "xhigh"),
                "parameters": {},
                "annotations": {},
            }
        ],
        "default_model_tier": 1,
    }
    if behavior != (row["command_behavior"] or {}):
        values["command_behavior"] = behavior
    connection.execute(
        _PROFILES.update()
        .where(_PROFILES.c.profile_id == _GO_PROFILE_ID)
        .values(**values)
    )


def _deactivate_retired_preset_seeds(connection) -> None:
    # A deployment seed has no creator and recorded seed provenance; an
    # operator preset can share the slug and is never deactivated here.
    # Seeds keep the legacy global scope until the guarded single-user
    # conversion runs at startup. It clears the scope without touching
    # is_active, so those rows must be retired here too.
    connection.execute(
        _PRESETS.update()
        .where(
            _PRESETS.c.slug.in_(_RETIRED_PRESET_SLUGS),
            sa.or_(
                _PRESETS.c.scope_type.is_(None),
                sa.cast(_PRESETS.c.scope_type, sa.String()) == "global",
            ),
            _PRESETS.c.is_active.is_(True),
            _PRESETS.c.created_by.is_(None),
            sa.func.trim(sa.func.coalesce(_PRESETS.c.seed_source, "")) != "",
        )
        .values(is_active=False, updated_at=sa.func.now())
    )


def upgrade() -> None:
    connection = op.get_bind()
    _retire_codex_openrouter_seed(connection)
    _upgrade_opencode_go_model(connection)
    _deactivate_retired_preset_seeds(connection)


def downgrade() -> None:
    pass
