"""Seed the well-known provider profiles at API startup.

API startup calls :func:`seed_provider_profiles` once, before the first Omnigent
bootstrap reconciliation, because the seeded defaults are input to it. One-off
repairs of rows written by earlier releases belong in Alembic data migrations,
not here, so they do not repeat on every boot.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from moonmind.provider_profiles.oauth_policy import is_codex_oauth_profile
from moonmind.security.resource_owner import OPERATOR_OWNER_ID

logger = logging.getLogger(__name__)

OPENCODE_OPENROUTER_PROFILE_ID = "opencode-openrouter"


def _codex_minimax_m27_file_templates() -> list[dict[str, object]]:
    from moonmind.provider_profiles.codex_configuration import minimax_file_templates

    return minimax_file_templates()


async def seed_provider_profiles() -> list[str]:
    """Seed well-known provider profiles that are missing from the DB.

    Each profile is checked individually by ``profile_id`` so that:
    - On a fresh install all defaults are created.
    - When ``MINIMAX_API_KEY`` is added to the environment after the initial
      seed, the ``claude_minimax`` profile is inserted.
    - Existing profiles have their missing `default_model` values backfilled.

    Returns the list of ``runtime_id`` values for profiles that were actually
    inserted, or an empty list when nothing was seeded.
    """
    from sqlalchemy import select

    from api_service.db.base import get_async_session_context
    from api_service.db.models import (
        ManagedAgentProviderProfile,
        ManagedAgentRateLimitPolicy,
        ProviderCapacityScope,
        ProviderCredentialSource,
        ProviderProfileAuthMethod,
        ProviderProfileAuthState,
        ProviderProfileDisabledReason,
        RuntimeMaterializationMode,
    )
    from api_service.services.provider_profile_service import (
        normalize_runtime_default_profile,
    )

    if os.environ.get("MOONMIND_SKIP_PROVIDER_PROFILE_SEED", "").lower() in (
        "1",
        "true",
        "yes",
    ):
        logger.info(
            "Provider profile auto-seeding disabled via MOONMIND_SKIP_PROVIDER_PROFILE_SEED."
        )
        return []

    # First-party setup profiles are visible but disabled until OAuth setup
    # succeeds or an API key is added. API-key profiles are inserted only when
    # the corresponding env key is configured.
    def _seed_clear_env_keys(
        *,
        runtime_id: str,
        provider_id: str,
        authentication_method: str,
        credential_source: str,
        runtime_materialization_mode: str,
        fallback: list[str],
    ) -> list[str]:
        """Resolve seed clear_env_keys from the isolation authority.

        Falls back to the curated static list only when the strategy table
        has no entry; the fallback must still match the authority (covered
        by test_provider_profile_auto_seed assertions).
        """
        try:
            from moonmind.provider_profiles.isolation_policy import (
                derive_isolation_policy as _derive_seed_policy,
            )

            _derived = _derive_seed_policy(
                runtime_id=runtime_id,
                provider_id=provider_id,
                authentication_method=authentication_method,
                credential_source=credential_source,
                runtime_materialization_mode=runtime_materialization_mode,
            )
            if _derived is not None:
                return list(_derived.keys)
        except Exception:
            logger.warning(
                "provider_profile_seed_isolation_derive_failed runtime=%s provider=%s",
                runtime_id,
                provider_id,
                exc_info=True,
            )
        return list(fallback)
    def _make_first_party_oauth_command_behavior() -> dict[str, Any]:
        return {
            "supported_auth_methods": ["oauth_volume", "secret_ref"],
            "auth_actions": ["connect_oauth", "use_api_key"],
            "auth_status_label": "Not connected",
            "auth_readiness": {
                "connected": False,
                "launch_ready": False,
            },
        }

    def _make_first_party_api_key_missing_command_behavior(
        env_key: str,
    ) -> dict[str, Any]:
        return {
            "supported_auth_methods": ["secret_ref"],
            "auth_actions": ["use_api_key"],
            "auth_strategy": "api_key_env",
            "auth_state": "not_configured",
            "auth_status_label": f"{env_key} is not configured",
            "auth_readiness": {
                "connected": False,
                "backing_secret_exists": False,
                "launch_ready": False,
                "failure_reason": f"{env_key} is not configured.",
            },
        }

    def _make_first_party_api_command_behavior(ready_label: str) -> dict[str, Any]:
        return {
            "supported_auth_methods": ["secret_ref"],
            "auth_actions": ["use_api_key"],
            "auth_strategy": "api_key_env",
            "auth_state": "connected",
            "auth_status_label": ready_label,
            "auth_readiness": {
                "connected": True,
                "backing_secret_exists": True,
                "launch_ready": True,
            },
        }

    def _make_credentialless_opencode_command_behavior() -> dict[str, Any]:
        return {
            "auth_strategy": "none",
            "auth_state": "connected",
            "auth_actions": [],
            "auth_status_label": "No API key required",
            "auth_readiness": {
                "connected": True,
                "backing_secret_exists": False,
                "launch_ready": True,
            },
        }

    from moonmind.provider_profiles.model_families import (
        first_party_family_tier_template,
    )
    from moonmind.provider_profiles.model_tiers import (
        is_single_runtime_default_model_effort_tier,
    )

    def _first_party_tier_policy(runtime_id: str, provider_id: str) -> dict[str, Any]:
        template = first_party_family_tier_template(runtime_id, provider_id)
        assert template is not None
        return {"model_tiers": template[0], "default_model_tier": template[1]}

    # Well-known runtime defaults matching docker-compose.yaml conventions.
    _DEFAULT_PROFILES = [
        {
            "profile_id": "codex_openai_oauth",
            "runtime_id": "codex_cli",
            "is_default": False,
            "provider_id": "openai",
            "provider_label": "OpenAI",
            "default_model": None,
            **_first_party_tier_policy("codex_cli", "openai"),
            "credential_source": ProviderCredentialSource.NONE,
            "runtime_materialization_mode": RuntimeMaterializationMode.API_KEY_ENV,
            "volume_ref": None,
            "volume_mount_path": None,
            "account_label": "Codex OpenAI OAuth",
            "enabled": False,
            "auth_state": ProviderProfileAuthState.OAUTH_PENDING,
            "disabled_reason": ProviderProfileDisabledReason.MISSING_CREDENTIALS,
            "tags": ["oauth", "first-party"],
            "command_behavior": _make_first_party_oauth_command_behavior(),
        },
        {
            "profile_id": "claude_anthropic_oauth",
            "runtime_id": "claude_code",
            "is_default": False,
            "provider_id": "anthropic",
            "provider_label": "Anthropic",
            "default_model": None,
            **_first_party_tier_policy("claude_code", "anthropic"),
            "credential_source": ProviderCredentialSource.NONE,
            "runtime_materialization_mode": RuntimeMaterializationMode.API_KEY_ENV,
            "volume_ref": None,
            "volume_mount_path": None,
            "account_label": "Claude Anthropic OAuth",
            "enabled": False,
            "auth_state": ProviderProfileAuthState.OAUTH_PENDING,
            "disabled_reason": ProviderProfileDisabledReason.MISSING_CREDENTIALS,
            "tags": ["oauth", "first-party"],
            "command_behavior": _make_first_party_oauth_command_behavior(),
        },
    ]

    if os.environ.get("OPENAI_API_KEY"):
        _DEFAULT_PROFILES.append(
            {
                "profile_id": "codex_openai_api",
                "runtime_id": "codex_cli",
                "is_default": False,
                "provider_id": "openai",
                "provider_label": "OpenAI",
                "default_model": None,
                **_first_party_tier_policy("codex_cli", "openai"),
                "credential_source": ProviderCredentialSource.SECRET_REF,
                "runtime_materialization_mode": RuntimeMaterializationMode.API_KEY_ENV,
                "secret_refs": {
                    "openai_api_key": "env://OPENAI_API_KEY",
                },
                "clear_env_keys": [
                    "OPENAI_BASE_URL",
                    "OPENAI_ORG_ID",
                    "OPENAI_PROJECT",
                    "MINIMAX_API_KEY",
                ],
                "env_template": {
                    "OPENAI_API_KEY": {
                        "from_secret_ref": "openai_api_key",
                    },
                },
                "volume_ref": None,
                "volume_mount_path": None,
                "account_label": "Codex OpenAI API",
                "enabled": True,
                "auth_state": ProviderProfileAuthState.CONNECTED,
                "disabled_reason": None,
                "tags": ["api-key", "first-party"],
                "command_behavior": _make_first_party_api_command_behavior(
                    "OpenAI API key ready"
                ),
                "last_auth_method": ProviderProfileAuthMethod.SECRET_REF,
            }
        )

    if os.environ.get("ANTHROPIC_API_KEY"):
        _DEFAULT_PROFILES.append(
            {
                "profile_id": "claude_anthropic_api",
                "runtime_id": "claude_code",
                "is_default": False,
                "provider_id": "anthropic",
                "provider_label": "Anthropic",
                "default_model": None,
                **_first_party_tier_policy("claude_code", "anthropic"),
                "credential_source": ProviderCredentialSource.SECRET_REF,
                "runtime_materialization_mode": RuntimeMaterializationMode.API_KEY_ENV,
                "secret_refs": {
                    "anthropic_api_key": "env://ANTHROPIC_API_KEY",
                },
                "clear_env_keys": [
                    "ANTHROPIC_AUTH_TOKEN",
                    "ANTHROPIC_BASE_URL",
                    "CLAUDE_API_KEY",
                    "OPENAI_API_KEY",
                ],
                "env_template": {
                    "ANTHROPIC_API_KEY": {
                        "from_secret_ref": "anthropic_api_key",
                    },
                },
                "volume_ref": None,
                "volume_mount_path": None,
                "account_label": "Claude Anthropic API",
                "enabled": True,
                "auth_state": ProviderProfileAuthState.CONNECTED,
                "disabled_reason": None,
                "tags": ["api-key", "first-party"],
                "command_behavior": _make_first_party_api_command_behavior(
                    "Anthropic API key ready"
                ),
                "last_auth_method": ProviderProfileAuthMethod.SECRET_REF,
            }
        )

    # Conditionally include MiniMax profile when the API key is available.
    if os.environ.get("MINIMAX_API_KEY"):
        _DEFAULT_PROFILES.append(
            {
                "profile_id": "claude_minimax",
                "runtime_id": "claude_code",
                "is_default": False,
                "provider_id": "minimax",
                "provider_label": "MiniMax",
                "default_model": "MiniMax-M2.7",
                "credential_source": ProviderCredentialSource.SECRET_REF,
                "runtime_materialization_mode": RuntimeMaterializationMode.ENV_BUNDLE,
                "secret_refs": {"provider_api_key": "env://MINIMAX_API_KEY"},
                "clear_env_keys": _seed_clear_env_keys(
                    runtime_id="claude_code",
                    provider_id="minimax",
                    authentication_method="api_key",
                    credential_source="secret_ref",
                    runtime_materialization_mode="env_bundle",
                    fallback=[
                        "ANTHROPIC_API_KEY",
                        "ANTHROPIC_AUTH_TOKEN",
                        "ANTHROPIC_BASE_URL",
                        "MINIMAX_API_KEY",
                    ],
                ),
                "env_template": {
                    "ANTHROPIC_BASE_URL": "https://api.minimax.io/anthropic",
                    "ANTHROPIC_AUTH_TOKEN": {
                        "from_secret_ref": "provider_api_key",
                    },
                    "ANTHROPIC_MODEL": "MiniMax-M2.7",
                    "ANTHROPIC_SMALL_FAST_MODEL": "MiniMax-M2.7",
                    "ANTHROPIC_DEFAULT_SONNET_MODEL": "MiniMax-M2.7",
                    "ANTHROPIC_DEFAULT_OPUS_MODEL": "MiniMax-M2.7",
                    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "MiniMax-M2.7",
                    "API_TIMEOUT_MS": "3000000",
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                },
                "volume_ref": None,
                "volume_mount_path": None,
                "account_label": "Claude Code via MiniMax (auto-seeded)",
                "enabled": True,
                "auth_state": ProviderProfileAuthState.CONNECTED,
                "disabled_reason": None,
                "last_auth_method": ProviderProfileAuthMethod.SECRET_REF,
            }
        )
        _DEFAULT_PROFILES.append(
            {
                "profile_id": "codex_minimax_m27",
                "runtime_id": "codex_cli",
                "is_default": False,
                "provider_id": "minimax",
                "provider_label": "MiniMax",
                "default_model": "codex-MiniMax-M2.7",
                "model_overrides": {
                    "codex_profile_name": "m27",
                },
                "credential_source": ProviderCredentialSource.SECRET_REF,
                "runtime_materialization_mode": RuntimeMaterializationMode.COMPOSITE,
                "secret_refs": {
                    "provider_api_key": "env://MINIMAX_API_KEY",
                },
                "clear_env_keys": _seed_clear_env_keys(
                    runtime_id="codex_cli",
                    provider_id="minimax",
                    authentication_method="api_key",
                    credential_source="secret_ref",
                    runtime_materialization_mode="composite",
                    fallback=[
                        "MINIMAX_API_KEY",
                        "OPENAI_API_KEY",
                        "OPENAI_BASE_URL",
                    ],
                ),
                "env_template": {
                    "MINIMAX_API_KEY": {
                        "from_secret_ref": "provider_api_key",
                    },
                },
                "file_templates": _codex_minimax_m27_file_templates(),
                "home_path_overrides": {
                    "CODEX_HOME": "{{runtime_support_dir}}/codex-home",
                },
                "command_behavior": {
                    "suppress_default_model_flag": True,
                },
                "max_parallel_runs": 4,
                "cooldown_after_429_seconds": 600,
                "rate_limit_policy": ManagedAgentRateLimitPolicy.BACKOFF,
                "max_lease_duration_seconds": 7200,
                "volume_ref": None,
                "volume_mount_path": None,
                "account_label": "Codex CLI via MiniMax (auto-seeded)",
                "enabled": True,
                "auth_state": ProviderProfileAuthState.CONNECTED,
                "disabled_reason": None,
                "last_auth_method": ProviderProfileAuthMethod.SECRET_REF,
            }
        )

    # MoonLadderStudios/MoonMind#4538: OPENROUTER_API_KEY seeds an OpenCode
    # profile executed through Omnigent, reusing the generic OpenCode API-key
    # strategy (``opencode_api_key`` role, composite materialization,
    # backend-owned isolation). The profile stays model-neutral
    # (``default_model=None``) so the configured OpenCode default is inherited
    # at launch; no Qwen/Codex model or Codex launch fields are seeded here.
    # Missing, empty, and whitespace-only keys are treated as absent, and the
    # existing OpenCode/Omnigent disable controls stay authoritative.
    from moonmind.omnigent.settings import (
        generic_host_enabled as _openrouter_generic_host_enabled,
    )
    from moonmind.omnigent.settings import (
        opencode_support_enabled as _openrouter_opencode_enabled,
    )

    _openrouter_api_key_present = bool(
        str(os.environ.get("OPENROUTER_API_KEY") or "").strip()
    )
    _openrouter_gates_enabled = bool(
        _openrouter_opencode_enabled() and _openrouter_generic_host_enabled()
    )
    if _openrouter_api_key_present and _openrouter_gates_enabled:
        _DEFAULT_PROFILES.append(
            {
                "profile_id": OPENCODE_OPENROUTER_PROFILE_ID,
                "runtime_id": "opencode",
                "is_default": False,
                "provider_id": "openrouter",
                "provider_label": "OpenRouter",
                # Model-neutral: inherit the configured OpenCode default for
                # the execution context Omnigent actually launches (see
                # model_resolver). Never copy a default into this seed.
                "default_model": None,
                "credential_source": ProviderCredentialSource.SECRET_REF,
                "runtime_materialization_mode": RuntimeMaterializationMode.COMPOSITE,
                "secret_refs": {
                    "opencode_api_key": "env://OPENROUTER_API_KEY",
                },
                "clear_env_keys": _seed_clear_env_keys(
                    runtime_id="opencode",
                    provider_id="openrouter",
                    authentication_method="api_key",
                    credential_source="secret_ref",
                    runtime_materialization_mode="composite",
                    fallback=[
                        "OPENCODE_AUTH_CONTENT",
                        "OPENCODE_CONFIG",
                        "OPENCODE_CONFIG_CONTENT",
                        "OPENAI_API_KEY",
                        "ANTHROPIC_API_KEY",
                    ],
                ),
                "env_template": {
                    "OPENROUTER_API_KEY": {
                        "from_secret_ref": "opencode_api_key",
                    },
                },
                "volume_ref": None,
                "volume_mount_path": None,
                "account_label": "OpenCode via OpenRouter",
                # Pending until the pinned-runtime validation path promotes
                # this row: key presence alone never claims launch readiness.
                # ``provider_profile_launch_ready()`` stays False (auth_state
                # != CONNECTED and auth_readiness.launch_ready False) until
                # revalidation observes catalog evidence and promotes the row
                # to CONNECTED.
                "enabled": True,
                "auth_state": ProviderProfileAuthState.API_KEY_PENDING,
                "disabled_reason": None,
                "tags": ["api-key", "opencode", "openrouter"],
                "command_behavior": {
                    "supported_auth_methods": ["secret_ref"],
                    "auth_actions": ["use_api_key"],
                    "auth_strategy": "api_key_env",
                    "auth_state": "api_key_pending",
                    "auth_status_label": "Validating OpenRouter credential",
                    "auth_readiness": {
                        "connected": False,
                        "backing_secret_exists": True,
                        "launch_ready": False,
                        "failure_reason": (
                            "Awaiting pinned-runtime validation."
                        ),
                    },
                },
                "last_auth_method": ProviderProfileAuthMethod.SECRET_REF,
            }
        )

    # OpenCode Zen Contributor Free — credentialless, launch-ready default.
    # Respects the same kill-switches as the generic Omnigent host plane so
    # `MOONMIND_OMNIGENT_OPENCODE_ENABLED=false` or `MOONMIND_OMNIGENT_GENERIC_HOST_ENABLED=false`
    # suppresses the default. OpenCode's built-in Contributor Free route does
    # not require an API key; deployment credentials remain scoped to the
    # separate opencode-go profile and must never be attached here implicitly.
    from moonmind.omnigent.bootstrap.opencode import (
        ZEN_FREE_MODEL_DISPLAY,
        ZEN_FREE_QUALIFIED,
    )
    from moonmind.omnigent.settings import (
        generic_host_enabled,
        opencode_support_enabled,
    )

    opencode_defaults_enabled = opencode_support_enabled() and generic_host_enabled()
    if opencode_defaults_enabled:
        _DEFAULT_PROFILES.append(
            {
                "profile_id": "opencode-zen-free",
                "runtime_id": "opencode",
                # MoonLadderStudios/MoonMind#3877: the credentialless Zen seed
                # declares the OpenCode runtime default instead of inheriting it
                # only while it happens to be the sole launch-ready profile. An
                # explicit operator disable or an explicit default selection
                # stays authoritative; deployment key enrollment does not.
                "is_default": True,
                "provider_id": "opencode",
                "provider_label": "OpenCode Zen",
                "default_model": ZEN_FREE_QUALIFIED,
                "default_effort": "xhigh",
                "model_tiers": [
                    {
                        "label": ZEN_FREE_MODEL_DISPLAY,
                        "model": ZEN_FREE_QUALIFIED,
                        "effort": "xhigh",
                        "parameters": {},
                        "annotations": {},
                    }
                ],
                "default_model_tier": 1,
                "credential_source": ProviderCredentialSource.NONE,
                "runtime_materialization_mode": RuntimeMaterializationMode.COMPOSITE,
                "secret_refs": {},
                "clear_env_keys": [
                    "OPENCODE_API_KEY",
                    "OPENCODE_AUTH_CONTENT",
                    "OPENCODE_CONFIG",
                    "OPENCODE_CONFIG_CONTENT",
                    "OPENAI_API_KEY",
                    "ANTHROPIC_API_KEY",
                ],
                "env_template": {},
                "volume_ref": None,
                "volume_mount_path": None,
                "account_label": "OpenCode Zen Contributor Free",
                "enabled": True,
                "auth_state": ProviderProfileAuthState.CONNECTED,
                "disabled_reason": None,
                "tags": ["credentialless", "free", "opencode", "zen"],
                "command_behavior": _make_credentialless_opencode_command_behavior(),
                "last_auth_method": None,
            }
        )

    seeded: list[str] = []
    try:
        async with get_async_session_context() as session:
            from sqlalchemy import update

            existing_result = await session.execute(
                select(
                    ManagedAgentProviderProfile.profile_id,
                    ManagedAgentProviderProfile.runtime_id,
                    ManagedAgentProviderProfile.provider_id,
                    ManagedAgentProviderProfile.provider_label,
                    ManagedAgentProviderProfile.account_label,
                    ManagedAgentProviderProfile.default_model,
                    ManagedAgentProviderProfile.default_effort,
                    ManagedAgentProviderProfile.model_tiers,
                    ManagedAgentProviderProfile.default_model_tier,
                    ManagedAgentProviderProfile.model_overrides,
                    ManagedAgentProviderProfile.tags,
                    ManagedAgentProviderProfile.priority,
                    ManagedAgentProviderProfile.clear_env_keys,
                    ManagedAgentProviderProfile.file_templates,
                    ManagedAgentProviderProfile.home_path_overrides,
                    ManagedAgentProviderProfile.credential_source,
                    ManagedAgentProviderProfile.runtime_materialization_mode,
                    ManagedAgentProviderProfile.secret_refs,
                    ManagedAgentProviderProfile.env_template,
                    ManagedAgentProviderProfile.enabled,
                    ManagedAgentProviderProfile.is_default,
                    ManagedAgentProviderProfile.default_selected_by_operator,
                    ManagedAgentProviderProfile.auth_state,
                    ManagedAgentProviderProfile.disabled_reason,
                    ManagedAgentProviderProfile.command_behavior,
                    ManagedAgentProviderProfile.last_auth_method,
                    ManagedAgentProviderProfile.model_catalog_evidence_json,
                    ManagedAgentProviderProfile.volume_ref,
                    ManagedAgentProviderProfile.volume_mount_path,
                    ManagedAgentProviderProfile.max_parallel_runs,
                    ManagedAgentProviderProfile.cooldown_after_429_seconds,
                    ManagedAgentProviderProfile.rate_limit_policy,
                    ManagedAgentProviderProfile.max_lease_duration_seconds,
                ).where(ManagedAgentProviderProfile.owner_id == OPERATOR_OWNER_ID)
            )
            existing_rows = existing_result.all()
            existing_by_id = {
                row.profile_id: {
                    "runtime_id": row.runtime_id,
                    "provider_id": row.provider_id,
                    "provider_label": row.provider_label,
                    "account_label": row.account_label,
                    "default_model": row.default_model,
                    "default_effort": row.default_effort,
                    "model_tiers": row.model_tiers,
                    "default_model_tier": row.default_model_tier,
                    "model_overrides": row.model_overrides,
                    "tags": row.tags,
                    "priority": row.priority,
                    "clear_env_keys": row.clear_env_keys,
                    "file_templates": row.file_templates,
                    "home_path_overrides": row.home_path_overrides,
                    "credential_source": row.credential_source,
                    "runtime_materialization_mode": row.runtime_materialization_mode,
                    "secret_refs": row.secret_refs,
                    "env_template": row.env_template,
                    "enabled": row.enabled,
                    "is_default": row.is_default,
                    "default_selected_by_operator": row.default_selected_by_operator,
                    "auth_state": row.auth_state,
                    "disabled_reason": row.disabled_reason,
                    "command_behavior": row.command_behavior,
                    "last_auth_method": row.last_auth_method,
                    "model_catalog_evidence_json": row.model_catalog_evidence_json,
                    "volume_ref": row.volume_ref,
                    "volume_mount_path": row.volume_mount_path,
                    "max_parallel_runs": row.max_parallel_runs,
                    "cooldown_after_429_seconds": row.cooldown_after_429_seconds,
                    "rate_limit_policy": row.rate_limit_policy,
                    "max_lease_duration_seconds": row.max_lease_duration_seconds,
                }
                for row in existing_rows
            }
            existing_ids: set[str] = set(existing_by_id)

            needs_commit = False

            first_party_env_api_profiles = {
                "codex_openai_api": "OPENAI_API_KEY",
                "claude_anthropic_api": "ANTHROPIC_API_KEY",
            }
            default_profile_by_id = {
                profile_def["profile_id"]: profile_def
                for profile_def in _DEFAULT_PROFILES
            }
            touched_runtime_ids: set[str] = set()
            # MoonLadderStudios/MoonMind#3877: automatic runtime-default
            # preferences applied when the single-default invariant is settled
            # below. Seeding owns the desired default; normalize_runtime_default_profile
            # owns the invariant and refuses to overrule an explicit operator
            # selection.
            runtime_default_preferences: dict[str, str] = {}

            # Codex owns and mutates its OAuth home (including refresh-token
            # state), so every existing OAuth-backed Codex profile must remain
            # on the single shared capacity lane.  Reconcile legacy rows at
            # startup as well as validating new API writes; otherwise an old
            # max_parallel_runs value can bypass the invariant indefinitely.
            for profile_id, current in existing_by_id.items():
                if (
                    is_codex_oauth_profile(
                        runtime_id=current.get("runtime_id"),
                        credential_source=current.get("credential_source"),
                        materialization_mode=current.get(
                            "runtime_materialization_mode"
                        ),
                    )
                    and current.get("max_parallel_runs") != 1
                ):
                    await session.execute(
                        update(ManagedAgentProviderProfile)
                        .where(ManagedAgentProviderProfile.profile_id == profile_id)
                        .values(max_parallel_runs=1)
                    )
                    current["max_parallel_runs"] = 1
                    needs_commit = True

            for profile_id, env_key in first_party_env_api_profiles.items():
                current = existing_by_id.get(profile_id)
                if current is None:
                    continue
                configured = bool(os.environ.get(env_key))
                profile_def = default_profile_by_id.get(profile_id)
                updates: dict[str, Any] = {}
                if configured and profile_def is not None:
                    desired_values = {
                        "credential_source": profile_def["credential_source"],
                        "runtime_materialization_mode": profile_def[
                            "runtime_materialization_mode"
                        ],
                        "secret_refs": profile_def.get("secret_refs"),
                        "env_template": profile_def.get("env_template"),
                        "clear_env_keys": profile_def.get("clear_env_keys"),
                        "enabled": True,
                        "auth_state": ProviderProfileAuthState.CONNECTED,
                        "disabled_reason": None,
                        "command_behavior": profile_def.get("command_behavior"),
                        "last_auth_method": ProviderProfileAuthMethod.SECRET_REF,
                    }
                    updates = {
                        key: value
                        for key, value in desired_values.items()
                        if current.get(key) != value
                    }
                elif not configured:
                    secret_refs = current.get("secret_refs") or {}
                    env_ref = f"env://{env_key}"
                    uses_env_ref = any(
                        str(value or "").strip() == env_ref
                        for value in secret_refs.values()
                    )
                    if uses_env_ref:
                        desired_values = {
                            "enabled": False,
                            "auth_state": ProviderProfileAuthState.NOT_CONFIGURED,
                            "disabled_reason": (
                                ProviderProfileDisabledReason.MISSING_CREDENTIALS
                            ),
                            "command_behavior": _make_first_party_api_key_missing_command_behavior(
                                env_key
                            ),
                        }
                        updates = {
                            key: value
                            for key, value in desired_values.items()
                            if current.get(key) != value
                        }
                if updates:
                    await session.execute(
                        update(ManagedAgentProviderProfile)
                        .where(ManagedAgentProviderProfile.profile_id == profile_id)
                        .values(**updates)
                    )
                    existing_by_id[profile_id].update(updates)
                    needs_commit = True

            # Reconcile prior OpenCode Zen seeds to the credentialless free
            # route. Preserve an explicit operator disable, but never inherit
            # the deployment's OPENCODE_API_KEY: that credential belongs to a
            # separately selected opencode-go profile.
            zen_profile_id = "opencode-zen-free"
            zen_current = existing_by_id.get(zen_profile_id)
            zen_operator_disabled = (
                zen_current is not None
                and getattr(
                    zen_current.get("disabled_reason"),
                    "value",
                    zen_current.get("disabled_reason"),
                )
                == ProviderProfileDisabledReason.USER_DISABLED.value
            )
            if zen_profile_id in default_profile_by_id and not zen_operator_disabled:
                # MoonLadderStudios/MoonMind#3877: the Zen default is declared on
                # every start, not only on INSERT. Deployments upgraded from the
                # release where a configured OPENCODE_API_KEY transferred
                # runtime-default authority to opencode-go-default still carry
                # that persisted assignment, and neither documented release
                # condition (an explicit operator disable, or an explicit
                # default selection) occurred. Reclaiming it here is the one
                # boundary that repairs those rows; an explicit operator
                # selection recorded on another profile still wins.
                zen_runtime_id = str(
                    default_profile_by_id[zen_profile_id]["runtime_id"]
                )
                runtime_default_preferences[zen_runtime_id] = zen_profile_id
                touched_runtime_ids.add(zen_runtime_id)
            if zen_current is not None and zen_profile_id in default_profile_by_id:
                zen_definition = default_profile_by_id[zen_profile_id]
                zen_desired = {
                    "provider_id": zen_definition["provider_id"],
                    "provider_label": zen_definition["provider_label"],
                    "account_label": zen_definition["account_label"],
                    "default_model": zen_definition["default_model"],
                    "default_effort": zen_definition["default_effort"],
                    "model_tiers": zen_definition["model_tiers"],
                    "default_model_tier": zen_definition["default_model_tier"],
                    "credential_source": ProviderCredentialSource.NONE,
                    "runtime_materialization_mode": RuntimeMaterializationMode.COMPOSITE,
                    "secret_refs": {},
                    "clear_env_keys": zen_definition["clear_env_keys"],
                    "env_template": {},
                    "tags": zen_definition["tags"],
                    "last_auth_method": None,
                }
                if zen_operator_disabled:
                    behavior = dict(zen_current.get("command_behavior") or {})
                    readiness = dict(behavior.get("auth_readiness") or {})
                    readiness.update(
                        {
                            "connected": True,
                            "backing_secret_exists": False,
                            "launch_ready": False,
                        }
                    )
                    behavior.update(
                        {
                            "auth_strategy": "none",
                            "auth_state": "connected",
                            "auth_actions": [],
                            "auth_status_label": "Disabled by operator",
                            "auth_readiness": readiness,
                        }
                    )
                    zen_desired["command_behavior"] = behavior
                else:
                    zen_desired.update(
                        {
                            "enabled": True,
                            "auth_state": ProviderProfileAuthState.CONNECTED,
                            "disabled_reason": None,
                            "command_behavior": _make_credentialless_opencode_command_behavior(),
                        }
                    )
                zen_updates: dict[str, Any] = {
                    key: value
                    for key, value in zen_desired.items()
                    if zen_current.get(key) != value
                }
                if zen_updates:
                    previous_source = getattr(
                        zen_current.get("credential_source"),
                        "value",
                        zen_current.get("credential_source"),
                    )
                    if previous_source != ProviderCredentialSource.NONE.value:
                        zen_updates["model_catalog_evidence_json"] = None
                    await session.execute(
                        update(ManagedAgentProviderProfile)
                        .where(ManagedAgentProviderProfile.profile_id == zen_profile_id)
                        .values(**zen_updates)
                    )
                    existing_by_id[zen_profile_id].update(zen_updates)
                    touched_runtime_ids.add(str(zen_current["runtime_id"]))
                    needs_commit = True

            # Upgrade first-party seeds whose tier policy is still exactly the
            # one Runtime default tier the earlier seed (or the provenance
            # backfill) wrote, with no legacy defaults. Any edited value keeps
            # the row operator-authored. The upgraded array no longer matches
            # this shape, so repeated starts are no-ops.
            for profile_id in (
                "codex_openai_oauth",
                "claude_anthropic_oauth",
                "codex_openai_api",
                "claude_anthropic_api",
            ):
                current = existing_by_id.get(profile_id)
                if current is None:
                    continue
                template = first_party_family_tier_template(
                    current.get("runtime_id"), current.get("provider_id")
                )
                if template is None:
                    continue
                untouched_seed_policy = (
                    not str(current.get("default_model") or "").strip()
                    and not str(current.get("default_effort") or "").strip()
                    and current.get("default_model_tier") in (None, 1)
                    and is_single_runtime_default_model_effort_tier(
                        current.get("model_tiers")
                    )
                )
                if not untouched_seed_policy:
                    continue
                tier_updates = {
                    "model_tiers": template[0],
                    "default_model_tier": template[1],
                }
                await session.execute(
                    update(ManagedAgentProviderProfile)
                    .where(ManagedAgentProviderProfile.profile_id == profile_id)
                    .values(**tier_updates)
                )
                current.update(tier_updates)
                needs_commit = True
                logger.info(
                    "Applied first-party model family tiers to untouched seed %s",
                    profile_id,
                )

            to_insert = [
                p for p in _DEFAULT_PROFILES if p["profile_id"] not in existing_ids
            ]

            for profile_def in _DEFAULT_PROFILES:
                profile_id = profile_def["profile_id"]
                desired_default_model = profile_def.get("default_model")
                if profile_id in existing_by_id:
                    current_model = existing_by_id[profile_id]["default_model"]
                    # Only backfill a blank model when the seed declares an
                    # explicit desired model (non-None). Model-neutral seeds
                    # such as ``opencode-openrouter`` intentionally declare
                    # None so inheritance keeps working; never clear or
                    # overwrite user-set values here.
                    current_model_text = str(current_model or "").strip()
                    should_reconcile_default_model = (
                        desired_default_model is not None
                        and not current_model_text
                    )
                    if should_reconcile_default_model:
                        stmt = (
                            update(ManagedAgentProviderProfile)
                            .where(ManagedAgentProviderProfile.profile_id == profile_id)
                            .values(default_model=desired_default_model)
                        )
                        await session.execute(stmt)
                        needs_commit = True
                    desired_clear_env_keys = profile_def.get("clear_env_keys")
                    if desired_clear_env_keys:
                        current_clear_env_keys = list(
                            existing_by_id[profile_id]["clear_env_keys"] or []
                        )
                        reconciled_clear_env_keys = list(current_clear_env_keys)
                        for env_key in desired_clear_env_keys:
                            if env_key not in reconciled_clear_env_keys:
                                reconciled_clear_env_keys.append(env_key)
                        if reconciled_clear_env_keys != current_clear_env_keys:
                            stmt = (
                                update(ManagedAgentProviderProfile)
                                .where(
                                    ManagedAgentProviderProfile.profile_id == profile_id
                                )
                                .values(clear_env_keys=reconciled_clear_env_keys)
                            )
                            await session.execute(stmt)
                            needs_commit = True
            if not to_insert:
                if needs_commit or runtime_default_preferences:
                    await session.flush()
                    for runtime_id in sorted(touched_runtime_ids):
                        await normalize_runtime_default_profile(
                            session=session,
                            runtime_id=runtime_id,
                            preferred_profile_id=runtime_default_preferences.get(
                                runtime_id
                            ),
                        )
                    await session.commit()
                return []

            logger.info(
                "Auto-seeding %d missing provider profile(s)",
                len(to_insert),
            )

            # ux_provider_profiles_runtime_default is a partial unique index, so
            # a seed that declares is_default cannot be INSERTed while another
            # row of the same runtime still holds it. normalize_runtime_default_profile
            # owns the invariant: insert unclaimed and let the runtime-default
            # preference settle who ends up holding it.
            runtimes_with_persisted_default = {
                str(row["runtime_id"])
                for row in existing_by_id.values()
                if row.get("is_default")
            }

            for profile_def in to_insert:
                profile = ManagedAgentProviderProfile(
                    profile_id=profile_def["profile_id"],
                    runtime_id=profile_def["runtime_id"],
                    provider_id=profile_def["provider_id"],
                    provider_label=profile_def.get("provider_label"),
                    default_model=profile_def.get("default_model"),
                    default_effort=profile_def.get("default_effort"),
                    model_tiers=profile_def.get("model_tiers"),
                    default_model_tier=profile_def.get("default_model_tier", 1),
                    model_overrides=profile_def.get("model_overrides"),
                    credential_source=profile_def["credential_source"],
                    runtime_materialization_mode=profile_def[
                        "runtime_materialization_mode"
                    ],
                    volume_ref=profile_def.get("volume_ref"),
                    volume_mount_path=profile_def.get("volume_mount_path"),
                    account_label=profile_def.get("account_label"),
                    secret_refs=profile_def.get("secret_refs"),
                    clear_env_keys=profile_def.get("clear_env_keys"),
                    env_template=profile_def.get("env_template"),
                    file_templates=profile_def.get("file_templates"),
                    home_path_overrides=profile_def.get("home_path_overrides"),
                    command_behavior=profile_def.get("command_behavior"),
                    tags=profile_def.get("tags"),
                    max_parallel_runs=profile_def.get("max_parallel_runs", 1),
                    cooldown_after_429_seconds=profile_def.get(
                        "cooldown_after_429_seconds", 900
                    ),
                    rate_limit_policy=profile_def.get(
                        "rate_limit_policy",
                        ManagedAgentRateLimitPolicy.BACKOFF,
                    ),
                    enabled=bool(profile_def.get("enabled", False)),
                    is_default=(
                        bool(profile_def.get("is_default", False))
                        and str(profile_def["runtime_id"])
                        not in runtimes_with_persisted_default
                    ),
                    max_lease_duration_seconds=profile_def.get(
                        "max_lease_duration_seconds", 7200
                    ),
                    auth_state=profile_def.get(
                        "auth_state", ProviderProfileAuthState.NOT_CONFIGURED
                    ),
                    disabled_reason=profile_def.get(
                        "disabled_reason",
                        ProviderProfileDisabledReason.MISSING_CREDENTIALS,
                    ),
                    first_authenticated_at=profile_def.get("first_authenticated_at"),
                    last_validated_at=profile_def.get("last_validated_at"),
                    last_auth_method=profile_def.get("last_auth_method"),
                )
                _seed_scope_ref = f"provider-profile:{profile_def['profile_id']}"
                if await session.get(ProviderCapacityScope, _seed_scope_ref) is None:
                    session.add(
                        ProviderCapacityScope(
                            scope_ref=_seed_scope_ref,
                            runtime_id=profile_def["runtime_id"],
                            provider_class=str(profile_def.get("provider_id") or "unknown"),
                            configured_limit=int(profile_def.get("max_parallel_runs", 1) or 1),
                            effective_limit=int(profile_def.get("max_parallel_runs", 1) or 1),
                        )
                    )
                session.add(profile)
                runtime_id = profile_def["runtime_id"]
                touched_runtime_ids.add(runtime_id)
                seeded.append(runtime_id)

            await session.flush()
            for runtime_id in sorted(touched_runtime_ids):
                await normalize_runtime_default_profile(
                    session=session,
                    runtime_id=runtime_id,
                    preferred_profile_id=runtime_default_preferences.get(runtime_id),
                )

            await session.commit()
            logger.info(
                "Committed %d auto-seeded managed-agent provider profile row(s).",
                len(seeded),
            )
    except Exception as e:
        logger.error("Failed to auto-seed provider profiles: %s", e, exc_info=True)

    return seeded
