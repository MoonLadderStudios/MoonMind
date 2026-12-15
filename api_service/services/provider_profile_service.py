from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import case
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from api_service.db.models import (
    ManagedAgentProviderProfile,
    ManagedSecret,
    ProviderProfileAuthState,
    ProviderProfileDisabledReason,
)
from api_service.services.provider_profile_readiness import (
    provider_profile_readiness_reason,
    provider_profile_launch_ready,
)
from moonmind.provider_profiles.model_tiers import coerce_model_effort_tier_policy
from moonmind.provider_profiles.oauth_policy import oauth_home_path_keys
from moonmind.security.resource_owner import OPERATOR_OWNER_ID, recorded_owner_id
from moonmind.utils.logging import redact_profile_file_templates, redact_sensitive_payload
from moonmind.workflows.provider_failures import (
    ProviderFailureEvent,
    build_provider_failure_event,
    provider_failure_event_from_metadata,
)

if TYPE_CHECKING:
    from moonmind.workflows.temporal.client import TemporalClientAdapter

logger = logging.getLogger(__name__)


def record_provider_probe_observation(
    profile: ManagedAgentProviderProfile,
    *,
    event: ProviderFailureEvent,
    observed_at: datetime,
) -> None:
    """Record probe evidence without changing credential or launch authority."""
    behavior = dict(profile.command_behavior or {})
    readiness = dict(behavior.get("auth_readiness") or {})
    previous = provider_failure_event_from_metadata(readiness.get("providerFailure"))
    readiness["observation"] = event.observation
    readiness["last_observed_at"] = observed_at.isoformat()
    # Failure to observe a previously rejected credential is not recovery.
    if not (
        previous is not None
        and previous.observation == "confirmed"
        and previous.provider_error_class in {"auth", "credential_scope"}
        and event.provider_error_class not in {"auth", "credential_scope"}
    ):
        readiness["providerFailure"] = event.to_metadata()
    behavior["auth_readiness"] = readiness
    profile.command_behavior = behavior

def guided_oauth_volume_ref(*, runtime_id: str, profile_id: str) -> str:
    """Return a stable opaque volume name owned by one guided OAuth profile."""

    digest = hashlib.sha256(
        f"{runtime_id.strip()}\0{profile_id.strip()}".encode("utf-8")
    ).hexdigest()[:24]
    return f"moonmind_oauth_{digest}"


async def owned_credential_volume(
    session: AsyncSession,
    *,
    owner_id: str,
    runtime_id: str,
    profile_id: str,
    requested: str | None,
    default: str | None = None,
) -> str | None:
    """Volume a profile's OAuth credentials live in; None if it is not its owner's.

    A volume belongs to its profile's owner. Deployment volumes, including
    each runtime's shared default, are the operator's, so anyone else's profile
    keeps its sign-in in the volume reserved for that profile.
    """

    if owner_id != OPERATOR_OWNER_ID:
        reserved = guided_oauth_volume_ref(
            runtime_id=runtime_id, profile_id=profile_id
        )
        return reserved if requested in (None, "", reserved) else None
    volume_ref = requested or default
    holders = await session.execute(
        select(ManagedAgentProviderProfile.owner_id).where(
            ManagedAgentProviderProfile.volume_ref == volume_ref,
            ManagedAgentProviderProfile.owner_id != OPERATOR_OWNER_ID,
        )
    )
    return None if volume_ref and holders.first() is not None else volume_ref


async def normalize_runtime_default_profile(
    *,
    session: AsyncSession,
    runtime_id: str,
    preferred_profile_id: str | None = None,
    operator_selected: bool = False,
    owner_id: str = OPERATOR_OWNER_ID,
) -> str | None:
    """Ensure an owner has exactly one default provider profile for a runtime.

    This is the single authority boundary for runtime-default ownership.

    ``preferred_profile_id`` names the profile that should hold the default.
    ``operator_selected`` says where that preference came from
    (MoonLadderStudios/MoonMind#3877):

    * ``True`` — an operator explicitly selected the profile. The selection is
      stamped on the row as ``default_selected_by_operator`` and outranks every
      later automatic preference.
    * ``False`` — an automatic preference such as startup seeding. It settles an
      unclaimed default but never takes one away from a launchable profile the
      operator selected explicitly.

    The stamp is cleared from any profile that loses the default, so at most one
    row per owner and runtime carries it.
    """

    normalized_runtime_id = str(runtime_id or "").strip()
    if not normalized_runtime_id:
        raise ValueError("runtime_id is required")

    stmt = (
        select(ManagedAgentProviderProfile)
        .where(
            ManagedAgentProviderProfile.owner_id == owner_id,
            ManagedAgentProviderProfile.runtime_id == normalized_runtime_id,
        )
        .order_by(
            case((ManagedAgentProviderProfile.enabled.is_(True), 1), else_=0).desc(),
            case((ManagedAgentProviderProfile.is_default.is_(True), 1), else_=0).desc(),
            ManagedAgentProviderProfile.priority.desc(),
            ManagedAgentProviderProfile.profile_id.asc(),
        )
    )
    result = await session.execute(stmt)
    rows = list(result.scalars().all())
    if not rows:
        return None

    managed_secret_statuses = await _managed_secret_statuses_for_profiles(
        session=session,
        rows=rows,
    )
    launchable_rows = [
        row
        for row in rows
        if provider_profile_launch_ready(
            row,
            managed_secret_statuses=managed_secret_statuses,
        )
    ]
    if not launchable_rows:
        # No profile can hold the default right now. An explicit operator
        # selection is not revoked by transient unlaunchability, so
        # ``default_selected_by_operator`` survives and reclaims the default
        # once the profile is launchable again.
        rows_to_clear = [row for row in rows if row.is_default]
        for row in rows_to_clear:
            row.is_default = False
        if rows_to_clear:
            await session.flush()
        return None
    candidates = launchable_rows

    selected = None
    if preferred_profile_id:
        selected = next(
            (row for row in candidates if row.profile_id == preferred_profile_id),
            None,
        )
        if selected is not None and not operator_selected:
            # An automatic preference must not overrule an explicit operator
            # selection that is still launchable.
            operator_row = next(
                (
                    row
                    for row in candidates
                    if row.default_selected_by_operator
                    and row.profile_id != preferred_profile_id
                ),
                None,
            )
            if operator_row is not None:
                selected = operator_row
    if selected is None:
        selected = next((row for row in candidates if row.is_default), None)
    if selected is None:
        selected = candidates[0]

    selected_id = selected.profile_id

    rows_to_clear = [
        row
        for row in rows
        if row.profile_id != selected_id
        and (row.is_default or row.default_selected_by_operator)
    ]
    for row in rows_to_clear:
        row.is_default = False
        row.default_selected_by_operator = False
    if rows_to_clear:
        await session.flush()

    claims_operator_selection = (
        operator_selected
        and selected_id == preferred_profile_id
        and not selected.default_selected_by_operator
    )
    if not selected.is_default or claims_operator_selection:
        selected.is_default = True
        if claims_operator_selection:
            selected.default_selected_by_operator = True
        await session.flush()

    return selected_id

def _manager_profile_payload(
    row: ManagedAgentProviderProfile,
    *,
    managed_secret_statuses: dict[str, str] | None = None,
) -> dict[str, Any]:
    launch_ready = provider_profile_launch_ready(
        row, managed_secret_statuses=managed_secret_statuses
    )
    model_tiers, default_model_tier = coerce_model_effort_tier_policy(
        model_tiers=row.model_tiers,
        default_model_tier=row.default_model_tier,
        legacy_default_model=row.default_model,
        legacy_default_effort=row.default_effort,
        empty_as_missing=True,
    )
    redacted_model_tiers = redact_sensitive_payload(model_tiers)
    return {
        "profile_id": row.profile_id,
        "owner_id": recorded_owner_id(row.owner_id),
        "is_default": row.is_default,
        "runtime_id": row.runtime_id,
        "provider_id": row.provider_id,
        "provider_label": row.provider_label,
        "default_model": row.default_model,
        "default_effort": row.default_effort,
        "model_tiers": redacted_model_tiers,
        "default_model_tier": default_model_tier,
        "model_overrides": row.model_overrides or {},
        "credential_source": row.credential_source.value if row.credential_source else None,
        "runtime_materialization_mode": row.runtime_materialization_mode.value if row.runtime_materialization_mode else None,
        "volume_ref": row.volume_ref,
        "volume_mount_path": row.volume_mount_path,
        "account_label": row.account_label,
        "tags": row.tags or [],
        "priority": row.priority,
        "secret_refs": row.secret_refs or {},
        "clear_env_keys": row.clear_env_keys or [],
        "env_template": redact_sensitive_payload(row.env_template or {}),
        "file_templates": redact_profile_file_templates(row.file_templates or []),
        "home_path_overrides": row.home_path_overrides or {},
        "command_behavior": redact_sensitive_payload(row.command_behavior or {}),
        "max_parallel_runs": row.max_parallel_runs,
        "cooldown_after_429_seconds": row.cooldown_after_429_seconds,
        "rate_limit_policy": (
            row.rate_limit_policy.value if row.rate_limit_policy else None
        ),
        "enabled": row.enabled,
        "max_lease_duration_seconds": row.max_lease_duration_seconds,
        "auth_state": row.auth_state.value if row.auth_state else None,
        "disabled_reason": (
            row.disabled_reason.value if row.disabled_reason else None
        ),
        "launch_ready": launch_ready,
        "readiness_reason": provider_profile_readiness_reason(
            row,
            launch_ready=launch_ready,
        ),
        "first_authenticated_at": (
            row.first_authenticated_at.isoformat()
            if row.first_authenticated_at
            else None
        ),
        "last_validated_at": (
            row.last_validated_at.isoformat() if row.last_validated_at else None
        ),
        "last_auth_method": (
            row.last_auth_method.value if row.last_auth_method else None
        ),
    }

async def sync_provider_profile_manager(
    *,
    session: AsyncSession,
    runtime_id: str,
    temporal_client_adapter: TemporalClientAdapter | None = None,
) -> None:
    """Ensure runtime manager exists and push the latest enabled profiles.

    API callers pass the process's Temporal client adapter. Worker-side
    callers omit it and use their own.
    """
    stmt = (
        select(ManagedAgentProviderProfile)
        .where(
            ManagedAgentProviderProfile.runtime_id == runtime_id,
            ManagedAgentProviderProfile.enabled.is_(True),
        )
        .order_by(
            ManagedAgentProviderProfile.is_default.desc(),
            ManagedAgentProviderProfile.priority.desc(),
            ManagedAgentProviderProfile.profile_id.asc(),
        )
    )
    result = await session.execute(stmt)
    rows = list(result.scalars().all())
    statuses = await managed_secret_statuses_by_owner(session=session, rows=rows)
    profiles_payload = [
        _manager_profile_payload(
            row,
            managed_secret_statuses=statuses[recorded_owner_id(row.owner_id)],
        )
        for row in rows
        if provider_profile_launch_ready(
            row,
            managed_secret_statuses=statuses[recorded_owner_id(row.owner_id)],
        )
    ]

    try:
        from moonmind.workflows.temporal.client import TemporalClientAdapter
        from moonmind.workflows.temporal.activity_catalog import get_workflow_task_queue
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            ProviderProfileManagerInput,
            WORKFLOW_NAME,
            workflow_id_for_runtime,
        )
        from temporalio.exceptions import WorkflowAlreadyStartedError

        workflow_id = workflow_id_for_runtime(runtime_id)
        temporal_client = await (
            temporal_client_adapter or TemporalClientAdapter()
        ).get_client()

        try:
            await temporal_client.start_workflow(
                WORKFLOW_NAME,
                ProviderProfileManagerInput(
                    runtime_id=runtime_id
                ),
                id=workflow_id,
                task_queue=get_workflow_task_queue(),
            )
            logger.info("Started ProviderProfileManager for runtime=%s", runtime_id)
        except WorkflowAlreadyStartedError:
            logger.debug("ProviderProfileManager already running for runtime=%s", runtime_id)

        handle = temporal_client.get_workflow_handle(workflow_id)
        await handle.signal("sync_profiles", {"profiles": profiles_payload})
        logger.info(
            "Synced ProviderProfileManager runtime=%s profile_count=%d",
            runtime_id,
            len(profiles_payload),
        )
    except Exception as exc:
        logger.error(
            "Failed to sync ProviderProfileManager runtime=%s: %s",
            runtime_id,
            exc,
            exc_info=True,
        )


async def _managed_secret_statuses_for_profiles(
    *,
    session: AsyncSession,
    rows: list[ManagedAgentProviderProfile],
) -> dict[str, str]:
    """Status of the secrets one owner's profiles reference, by slug."""

    slugs: set[str] = set()
    for row in rows:
        if not isinstance(row.secret_refs, dict):
            continue
        for secret_ref in row.secret_refs.values():
            if not isinstance(secret_ref, str) or not secret_ref.startswith("db://"):
                continue
            slug = secret_ref.removeprefix("db://").strip()
            if slug:
                slugs.add(slug)
    if not slugs:
        return {}

    result = await session.execute(
        select(ManagedSecret).where(
            ManagedSecret.owner_id == recorded_owner_id(rows[0].owner_id),
            ManagedSecret.slug.in_(slugs),
        )
    )
    return {
        row.slug: row.status.value if row.status else ""
        for row in result.scalars().all()
    }


async def managed_secret_statuses_by_owner(
    *,
    session: AsyncSession,
    rows: list[ManagedAgentProviderProfile],
) -> dict[str, dict[str, str]]:
    """Secret statuses for profiles of several owners, who may share slugs."""

    by_owner: dict[str, list[ManagedAgentProviderProfile]] = {}
    for row in rows:
        by_owner.setdefault(recorded_owner_id(row.owner_id), []).append(row)
    return {
        owner_id: await _managed_secret_statuses_for_profiles(
            session=session, rows=owned
        )
        for owner_id, owned in by_owner.items()
    }


# ---------------------------------------------------------------------------
# First-party OAuth lifecycle helpers
#
# OAuth finalization, validation, and disconnect are generalized across the
# first-party Claude and Codex runtimes. These helpers hold the per-runtime
# metadata and the canonical command_behavior shaping so the OAuth session
# finalize path and the provider-profile lifecycle endpoints produce identical,
# transport-neutral profile state.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FirstPartyOAuthProfile:
    """Per-runtime metadata for a first-party OAuth-backed provider profile."""

    runtime_id: str
    provider_id: str
    label_prefix: str
    auth_strategy: str
    home_path_keys: tuple[str, ...]


FIRST_PARTY_OAUTH_PROFILES: dict[tuple[str, str], FirstPartyOAuthProfile] = {
    ("claude_code", "anthropic"): FirstPartyOAuthProfile(
        runtime_id="claude_code",
        provider_id="anthropic",
        label_prefix="Claude",
        auth_strategy="claude_credential_methods",
        # The pinned Claude Code CLI ignores CLAUDE_HOME; CLAUDE_CONFIG_DIR
        # is the supported steering variable, so finalized profiles persist
        # both (and disconnect clears both).
        home_path_keys=oauth_home_path_keys("claude_code"),
    ),
    ("codex_cli", "openai"): FirstPartyOAuthProfile(
        runtime_id="codex_cli",
        provider_id="openai",
        label_prefix="Codex",
        auth_strategy="codex_credential_methods",
        home_path_keys=oauth_home_path_keys("codex_cli"),
    ),
}


def get_first_party_oauth_profile(
    runtime_id: str | None,
    provider_id: str | None,
) -> FirstPartyOAuthProfile | None:
    """Return the first-party OAuth mapping for a runtime/provider pair."""
    return FIRST_PARTY_OAUTH_PROFILES.get((runtime_id or "", provider_id or ""))


def oauth_auth_actions_for_profile(
    profile: ManagedAgentProviderProfile,
) -> list[str]:
    """Compute the credential-method actions surfaced for an OAuth profile."""
    actions = ["use_api_key"]
    if profile.volume_ref or profile.volume_mount_path:
        actions.insert(0, "connect_oauth")
        actions.extend(["validate_oauth", "disconnect_oauth"])
    return actions


def update_oauth_command_behavior(
    profile: ManagedAgentProviderProfile,
    *,
    mapping: FirstPartyOAuthProfile | None,
    auth_state: str,
    status_label: str,
    readiness: dict[str, Any],
) -> None:
    """Merge canonical OAuth credential-method metadata into command_behavior."""
    behavior = dict(profile.command_behavior or {})
    update: dict[str, Any] = {
        "auth_state": auth_state,
        "auth_actions": oauth_auth_actions_for_profile(profile),
        "auth_status_label": status_label,
        "auth_readiness": readiness,
    }
    if mapping is not None:
        update["auth_strategy"] = mapping.auth_strategy
    behavior.update(update)
    profile.command_behavior = behavior


def oauth_home_path_overrides(
    mapping: FirstPartyOAuthProfile,
    volume_mount_path: str | None,
) -> dict[str, str]:
    """Documented home-path env overrides for an OAuth-after-setup profile."""
    mount_path = str(volume_mount_path or "").strip()
    if not mount_path:
        return {}
    return {key: mount_path for key in mapping.home_path_keys}


def clear_oauth_home_path_overrides(
    profile: ManagedAgentProviderProfile,
    *,
    mapping: FirstPartyOAuthProfile | None,
) -> None:
    """Remove persisted OAuth home env overrides when leaving OAuth auth mode."""
    if mapping is None or not profile.home_path_overrides:
        return
    profile.home_path_overrides = {
        key: value
        for key, value in profile.home_path_overrides.items()
        if key not in mapping.home_path_keys
    }


def apply_oauth_connected_state(
    profile: ManagedAgentProviderProfile,
    *,
    mapping: FirstPartyOAuthProfile | None,
    validated_at: datetime,
) -> None:
    """Stamp connected command_behavior + home overrides after OAuth success."""
    # #3821: OAuth enrollment reuses the single isolation authority so the
    # persisted policy always matches readiness and launch.
    try:
        from moonmind.provider_profiles.isolation_policy import (
            derive_isolation_policy,
            merge_enrollment_policy,
        )

        profile.clear_env_keys = merge_enrollment_policy(
            stored_keys=list(profile.clear_env_keys or []),
            derived=derive_isolation_policy(
                runtime_id=profile.runtime_id,
                provider_id=profile.provider_id,
                authentication_method="oauth",
                credential_source="oauth_volume",
                runtime_materialization_mode="oauth_home",
            ),
        )
    except Exception:
        logger.warning("provider_profile_isolation_oauth_merge_failed", exc_info=True)
    if mapping is not None:
        profile.home_path_overrides = {
            **(profile.home_path_overrides or {}),
            **oauth_home_path_overrides(mapping, profile.volume_mount_path),
        }
    update_oauth_command_behavior(
        profile,
        mapping=mapping,
        auth_state="connected",
        status_label=(
            f"{mapping.label_prefix} OAuth ready" if mapping else "OAuth ready"
        ),
        readiness={
            "connected": True,
            "observation": "confirmed",
            "last_validated_at": validated_at.isoformat(),
            "backing_secret_exists": True,
            "launch_ready": True,
        },
    )


async def reconcile_provider_profile_isolation_policies(
    *,
    session: AsyncSession,
) -> dict[str, int]:
    """Bounded startup reconciliation for #3821 launch-safety isolation policy.

    Walks every persisted Provider Profile through the single isolation
    authority (``reconciliation_action``) and normalizes only order-equivalent
    derived values to canonical order. Intentional legacy custom values are
    preserved untouched; unsafe, unknown-malformed, incomplete, or missing
    values are left stored and surfaced via readiness/launch fail-closed paths
    (plus a warning naming only safe metadata: profile id, classification,
    strategy). Never rewrites custom behavior and never records secret values.
    """
    from api_service.services.provider_profile_creation import (
        infer_authentication_method,
        provider_profile_creation_capabilities,
    )
    from moonmind.provider_profiles.isolation_policy import (
        derive_isolation_policy,
        reconciliation_action,
    )

    counts = {
        "normalized": 0,
        "preserve_custom": 0,
        "repair_required": 0,
        "skipped": 0,
    }
    rows = list((await session.execute(select(ManagedAgentProviderProfile))).scalars().all())
    for row in rows:
        try:
            capabilities = provider_profile_creation_capabilities(
                runtime_id=row.runtime_id,
                provider_id=row.provider_id,
            )
            method = infer_authentication_method(
                credential_source=row.credential_source,
                runtime_materialization_mode=row.runtime_materialization_mode,
                authentication_methods=capabilities["authentication_methods"],
                auth_state=row.auth_state,
                last_auth_method=row.last_auth_method,
            )
            derived = derive_isolation_policy(
                runtime_id=row.runtime_id,
                provider_id=row.provider_id,
                authentication_method=method or "",
                credential_source=row.credential_source,
                runtime_materialization_mode=row.runtime_materialization_mode,
            )
            decision = reconciliation_action(
                stored_keys=list(row.clear_env_keys or []),
                derived=derived,
                credential_free=derived is not None and len(derived.keys) == 0,
            )
        except Exception:
            logger.warning(
                "provider_profile_isolation_reconcile_skipped profile_id=%s",
                getattr(row, "profile_id", "unknown"),
                exc_info=True,
            )
            counts["skipped"] += 1
            continue
        action = str(decision.get("action") or "")
        if action == "normalize" and derived is not None:
            row.clear_env_keys = list(derived.keys)
            counts["normalized"] += 1
        elif action == "preserve_custom":
            counts["preserve_custom"] += 1
            logger.info(
                "provider_profile_isolation_reconcile_preserve profile_id=%s classification=%s",
                row.profile_id,
                decision.get("classification"),
            )
        elif action == "repair_required":
            counts["repair_required"] += 1
            logger.warning(
                "provider_profile_isolation_reconcile_repair_required profile_id=%s classification=%s strategy=%s",
                row.profile_id,
                decision.get("classification"),
                derived.strategy_id if derived is not None else "unknown",
            )
    if counts["normalized"]:
        await session.flush()
    logger.info(
        "provider_profile_isolation_reconcile_done normalized=%d preserve_custom=%d repair_required=%d skipped=%d",
        counts["normalized"],
        counts["preserve_custom"],
        counts["repair_required"],
        counts["skipped"],
    )
    return counts


def apply_oauth_validation_failure(
    profile: ManagedAgentProviderProfile,
    *,
    mapping: FirstPartyOAuthProfile | None,
    reason: str | None,
    failed_at: datetime,
) -> None:
    """Leave a profile visibly disabled after failed OAuth verification.

    Sets the canonical ``auth_state=validation_failed`` /
    ``disabled_reason=auth_invalid`` row state (not just session or
    command_behavior metadata) so the profile remains visible in Settings
    with diagnostics and a retry action.
    """
    profile.enabled = False
    profile.auth_state = ProviderProfileAuthState.VALIDATION_FAILED
    profile.disabled_reason = ProviderProfileDisabledReason.AUTH_INVALID
    profile.last_validated_at = failed_at
    update_oauth_command_behavior(
        profile,
        mapping=mapping,
        auth_state="validation_failed",
        status_label=(
            f"{mapping.label_prefix} OAuth validation failed"
            if mapping
            else "OAuth validation failed"
        ),
        readiness={
            "connected": False,
            "observation": "confirmed",
            "providerFailure": build_provider_failure_event(
                provider_error_class="auth", provider_error_code="credential_rejected"
            ).to_metadata(),
            "last_validated_at": failed_at.isoformat(),
            "backing_secret_exists": False,
            "launch_ready": False,
            "failure_reason": redact_sensitive_payload(str(reason or "unknown")),
        },
    )
