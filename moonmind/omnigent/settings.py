"""Runtime gate for the Omnigent external agent integration."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from moonmind.omnigent.machine_client import OmnigentMachineToken

OMNIGENT_DISABLED_MESSAGE = (
    "agentId=omnigent requires OMNIGENT_ENABLED=true with "
    "OMNIGENT_SERVER_URL configured"
)
OMNIGENT_RUNTIME_ACTIVE_SKILLS_DIR = "/opt/moonmind-skills"

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}

OMNIGENT_GENERIC_HOST_ENABLED_ENV = "MOONMIND_OMNIGENT_GENERIC_HOST_ENABLED"
OMNIGENT_OPENCODE_ENABLED_ENV = "MOONMIND_OMNIGENT_OPENCODE_ENABLED"
OMNIGENT_GENERIC_CODEX_QUALIFIED_ENV = "MOONMIND_OMNIGENT_GENERIC_CODEX_QUALIFIED"
OMNIGENT_GENERIC_CLAUDE_QUALIFIED_ENV = "MOONMIND_OMNIGENT_GENERIC_CLAUDE_QUALIFIED"
MOONMIND_OMNIGENT_EVIDENCE_POLICY_ENV = "MOONMIND_OMNIGENT_EVIDENCE_POLICY"
_DEPLOYMENT_EVIDENCE_POLICY_VALUES = {"deployment", "protected", "either"}


@dataclass(frozen=True, slots=True)
class OmnigentRuntimeGate:
    """Whether Omnigent is enabled and required env vars are present."""

    enabled: bool
    missing: tuple[str, ...]
    error_message: str


def _clean(value: object | None) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _enabled_from_env(*, env: Mapping[str, Any]) -> bool:
    raw = _clean(env.get("OMNIGENT_ENABLED"))
    if not raw:
        return False
    lowered = raw.lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    return False


def build_omnigent_gate(
    *,
    env: Mapping[str, Any] | None = None,
    error_message: str = OMNIGENT_DISABLED_MESSAGE,
) -> OmnigentRuntimeGate:
    """Return gate state for Omnigent (env-driven)."""

    source = env if env is not None else os.environ
    enabled_flag = _enabled_from_env(env=source)
    raw_enabled = source.get("OMNIGENT_ENABLED")
    server_url = _clean(source.get("OMNIGENT_SERVER_URL"))

    missing: list[str] = []
    if raw_enabled is None or _clean(raw_enabled) == "":
        missing.append("OMNIGENT_ENABLED")
        if not server_url:
            missing.append("OMNIGENT_SERVER_URL")
    elif enabled_flag and not server_url:
        missing.append("OMNIGENT_SERVER_URL")

    return OmnigentRuntimeGate(
        enabled=enabled_flag and len(missing) == 0,
        missing=tuple(missing),
        error_message=error_message,
    )


def is_omnigent_enabled(*, env: Mapping[str, Any] | None = None) -> bool:
    return build_omnigent_gate(env=env).enabled


OPENCODE_API_KEY_ENV = "OPENCODE_API_KEY"
OPENCODE_CONTRIBUTOR_DATA_USE_ENV = "OPENCODE_ACCEPT_CONTRIBUTOR_DATA_USE"
OPENCODE_MODEL_CATALOG_MAX_AGE_ENV = "OPENCODE_MODEL_CATALOG_MAX_AGE_HOURS"
OPENCODE_MODEL_CATALOG_DEFAULT_MAX_AGE_HOURS = 6.0
OPENCODE_MODEL_CATALOG_REFRESH_LEAD_ENV = (
    "OPENCODE_MODEL_CATALOG_REFRESH_LEAD_MINUTES"
)
#: Ceiling for the automatically derived refresh lead. Refreshing more than
#: this far ahead of expiry buys no additional protection against a probe that
#: runs long, and it spends provider attempts on evidence that is still current.
OPENCODE_MODEL_CATALOG_MAX_DERIVED_REFRESH_LEAD = timedelta(minutes=5)
#: Fraction of the interval the derived lead uses when the interval is short.
_REFRESH_LEAD_INTERVAL_FRACTION = 10


def _parse_bool_with_default(
    value: object | None, *, default: bool
) -> bool:
    cleaned = _clean(value)
    if not cleaned:
        return default
    lowered = cleaned.lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    raise ValueError(
        f"invalid boolean value {cleaned!r}: expected one of {sorted(_TRUE_VALUES | _FALSE_VALUES)}"
    )


def generic_host_enabled(*, env: Mapping[str, Any] | None = None) -> bool:
    """Return whether the complete generic host plane is enabled.

    This gate means the production planner, lease, credential, host, and
    cleanup services are wired.  It is intentionally separate from support
    qualification for any individual harness.

    Default is enabled (true) so the capability is available for configuration.
    Readiness remains computed state (setup_required, preparing, etc.).
    Explicit false remains an emergency kill switch.
    """

    source = env if env is not None else os.environ
    return _parse_bool_with_default(
        source.get(OMNIGENT_GENERIC_HOST_ENABLED_ENV), default=True
    )


def opencode_support_enabled(*, env: Mapping[str, Any] | None = None) -> bool:
    """Return whether the qualified OpenCode combination may be advertised.

    Default is enabled. Explicit false disables the OpenCode harness.
    """

    source = env if env is not None else os.environ
    return _parse_bool_with_default(
        source.get(OMNIGENT_OPENCODE_ENABLED_ENV), default=True
    )


def generic_codex_qualified(*, env: Mapping[str, Any] | None = None) -> bool:
    """Return whether this deployment qualifies generic Codex.

    Ordinary Codex work uses the shared realizer without a rollout opt-in.
    Explicit false leaves the built-in policy without generic Codex; no other
    Codex realizer remains. Recorded plans keep their owner. Runtime,
    credential and optional strict evidence checks still apply. Incidents stop
    new work with ``MOONMIND_OMNIGENT_RUNTIME_PROVIDER_ROLLBACK`` instead.
    """

    source = env if env is not None else os.environ
    return _parse_bool_with_default(
        source.get(OMNIGENT_GENERIC_CODEX_QUALIFIED_ENV), default=True
    )


def generic_claude_qualified(*, env: Mapping[str, Any] | None = None) -> bool:
    """Return whether this deployment qualifies generic Claude.

    This switch decides whether Claude Code is usable through Omnigent at all.
    Default is enabled: a connected Anthropic OAuth Provider Profile works
    without a manual rollout toggle, while image, policy, inventory, provider
    readiness, and exact-host attestation still gate each launch
    independently. Incidents stop new work with
    ``MOONMIND_OMNIGENT_RUNTIME_PROVIDER_ROLLBACK`` instead.
    """

    source = env if env is not None else os.environ
    return _parse_bool_with_default(
        source.get(OMNIGENT_GENERIC_CLAUDE_QUALIFIED_ENV), default=True
    )


def resolved_opencode_api_key(*, env: Mapping[str, Any] | None = None) -> str:
    """Return the deployment-configured OpenCode Go API key, if any.

    Presence of this value is what makes the default Compose path launchable
    without a separate console action: the bootstrap reconciler enrolls and
    runtime-validates the OpenCode Provider Profile from it.
    """

    source = env if env is not None else os.environ
    return _clean(source.get(OPENCODE_API_KEY_ENV))


def opencode_contributor_data_use_accepted(
    *, env: Mapping[str, Any] | None = None
) -> bool:
    """Return whether the operator accepts OpenCode contributor data use.

    The stock OpenCode Go model is a contributor tier whose enrollment requires
    an explicit data-use acknowledgement. It defaults to accepted so the
    documented one-value setup completes, and stays an explicit, documented
    switch an operator can set to ``false``.
    """

    source = env if env is not None else os.environ
    return _parse_bool_with_default(
        source.get(OPENCODE_CONTRIBUTOR_DATA_USE_ENV), default=True
    )


def opencode_model_catalog_max_age(
    *, env: Mapping[str, Any] | None = None
) -> timedelta | None:
    """Return how long persisted OpenCode model catalog evidence stays current.

    The pinned host image ships a bundled model catalog and refreshes it from
    the upstream catalog service at probe time. Binding evidence only to the
    credential generation and the image digest therefore freezes whichever
    catalog the first successful probe observed: models the provider publishes
    later never reach selection, readiness, or admission.

    Re-probing on a bounded interval is the default so the documented one-value
    setup keeps observing the provider's current models, including contributor
    tiers. ``0`` disables the interval and restores identity-only staleness.
    """

    source = env if env is not None else os.environ
    cleaned = _clean(source.get(OPENCODE_MODEL_CATALOG_MAX_AGE_ENV))
    if not cleaned:
        hours = OPENCODE_MODEL_CATALOG_DEFAULT_MAX_AGE_HOURS
    else:
        try:
            hours = float(cleaned)
        except ValueError as exc:
            raise ValueError(
                f"invalid {OPENCODE_MODEL_CATALOG_MAX_AGE_ENV} value {cleaned!r}: "
                "expected a non-negative number of hours"
            ) from exc
        if hours < 0:
            raise ValueError(
                f"invalid {OPENCODE_MODEL_CATALOG_MAX_AGE_ENV} value {cleaned!r}: "
                "expected a non-negative number of hours"
            )
    if hours == 0:
        return None
    return timedelta(hours=hours)


def opencode_model_catalog_refresh_lead(
    *,
    env: Mapping[str, Any] | None = None,
    max_age: timedelta | None = None,
) -> timedelta:
    """Return how far before expiry the catalog is proactively re-observed.

    Discovery must be refreshed *before* the observation expires, or every
    deployment spends an interval advertising a catalog it has already declared
    stale. The lead is deployment-owned so an operator whose probe is slow, or
    whose provider is far away, can widen it without editing code.

    Omitting the value is the supported default and takes the same code path:
    the lead is derived from the configured interval, bounded by
    ``OPENCODE_MODEL_CATALOG_MAX_DERIVED_REFRESH_LEAD``. An explicit value is
    clamped to half the interval, because a lead at or beyond the interval
    would make every observation stale the moment it was written.
    """

    interval = (
        max_age if max_age is not None else opencode_model_catalog_max_age(env=env)
    )
    if interval is None or interval <= timedelta(0):
        # The interval is disabled, so identity is the only staleness rule and
        # there is nothing to lead.
        return timedelta(0)
    source = env if env is not None else os.environ
    cleaned = _clean(source.get(OPENCODE_MODEL_CATALOG_REFRESH_LEAD_ENV))
    if not cleaned:
        derived = min(
            OPENCODE_MODEL_CATALOG_MAX_DERIVED_REFRESH_LEAD,
            interval / _REFRESH_LEAD_INTERVAL_FRACTION,
        )
        return derived
    try:
        minutes = float(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"invalid {OPENCODE_MODEL_CATALOG_REFRESH_LEAD_ENV} value {cleaned!r}: "
            "expected a non-negative number of minutes"
        ) from exc
    if minutes < 0:
        raise ValueError(
            f"invalid {OPENCODE_MODEL_CATALOG_REFRESH_LEAD_ENV} value {cleaned!r}: "
            "expected a non-negative number of minutes"
        )
    return min(timedelta(minutes=minutes), interval / 2)


def omnigent_evidence_policy(
    *, env: Mapping[str, Any] | None = None
) -> str:
    """Return the execution evidence admission policy.

    Values: deployment, protected, either (default).
    Deployment accepts locally-generated deployment qualification evidence.
    Protected requires protected CI evidence for official support tier.

    MoonLadderStudios/MoonMind#4560: ``either`` (including the shipped
    Compose default expansion) is ordinary certificate-independent admission:
    historical certificates are an optional truthful observation, never a
    prerequisite. Only an explicit ``protected`` or ``deployment`` value
    selects strict certification. See :func:`omnigent_admission_mode`.
    """

    source = env if env is not None else os.environ
    raw = _clean(source.get(MOONMIND_OMNIGENT_EVIDENCE_POLICY_ENV)).lower()
    if not raw:
        return "either"
    if raw in _DEPLOYMENT_EVIDENCE_POLICY_VALUES:
        return raw
    raise ValueError(
        f"invalid evidence policy {raw!r}: expected one of {sorted(_DEPLOYMENT_EVIDENCE_POLICY_VALUES)}"
    )


def omnigent_admission_mode(*, env: Mapping[str, Any] | None = None) -> str:
    """Return the effective admission mode for ordinary vs strict execution.

    MoonLadderStudios/MoonMind#4560: ordinary MoonMind workflows must not
    become unrunnable merely because a historical qualification certificate
    is missing, stale, or names another policy revision. The trusted
    settings boundary -- never workflow-authored input -- chooses this mode.

    Disposition of the three legacy values plus omitted/blank configuration:

    - omitted, blank, or ``either`` (including the shipped Compose default
      ``either`` expanded into the environment) -> ``"ordinary"``:
      certificate-independent admission. Optional certificates remain a
      truthful observation but never veto execution.
    - explicit ``protected`` -> ``"strict"``: protected-tier certification
      is required for new admission.
    - explicit ``deployment`` -> ``"strict"``: deployment-tier certification
      is required for new admission. Preserved so a deliberately selected
      stricter requirement is never silently weakened.

    Omitted/blank and the documented default-equivalent behave consistently
    as ordinary.
    """

    source = env if env is not None else os.environ
    raw = _clean(source.get(MOONMIND_OMNIGENT_EVIDENCE_POLICY_ENV)).lower()
    if not raw or raw == "either":
        return "ordinary"
    if raw in {"protected", "deployment"}:
        return "strict"
    if raw in _DEPLOYMENT_EVIDENCE_POLICY_VALUES:  # pragma: no cover - guarded above
        return "ordinary"
    raise ValueError(
        f"invalid evidence policy {raw!r}: expected one of {sorted(_DEPLOYMENT_EVIDENCE_POLICY_VALUES)}"
    )


def omnigent_requires_certification(*, env: Mapping[str, Any] | None = None) -> bool:
    """Return whether new admission requires historical certification.

    Trusted settings-boundary helper for MoonLadderStudios/MoonMind#4560.
    True only when the operator deliberately selected strict certification
    (explicit ``protected`` or ``deployment``). Ordinary installations --
    omitted, blank, or shipped ``either`` -- return False.
    """

    return omnigent_admission_mode(env=env) == "strict"


def resolved_server_url(*, env: Mapping[str, Any] | None = None) -> str:
    """Return configured Omnigent server URL."""

    source = env if env is not None else os.environ
    return _clean(source.get("OMNIGENT_SERVER_URL"))


def resolved_api_token(
    *, env: Mapping[str, Any] | None = None
) -> str | OmnigentMachineToken:
    """Return the credential MoonMind presents to Omnigent.

    An explicit ``OMNIGENT_API_TOKEN`` is returned unchanged. A configured
    machine principal gets this process's token source instead, because its
    tokens expire: pass either to ``OmnigentHttpClient``, or read the value to
    send now with ``machine_client.bearer_token``.
    """

    source = env if env is not None else os.environ
    principal = resolved_machine_principal(env=source)
    if not principal:
        return _clean(source.get("OMNIGENT_API_TOKEN"))
    from moonmind.omnigent.machine_client import (
        machine_client_secret_file,
        machine_token_source,
    )

    return machine_token_source(
        resolved_server_url(env=source), principal, machine_client_secret_file()
    )


def configured_machine_principal(*, env: Mapping[str, Any] | None = None) -> str:
    """Return ``OMNIGENT_MACHINE_SUB`` when Omnigent's accounts are on.

    Only that mode has a client-credentials grant MoonMind can use. The checks
    follow the server's own: its container turns accounts on unless told not to.
    """

    source = env if env is not None else os.environ
    provider = _clean(source.get("OMNIGENT_AUTH_PROVIDER")).lower()
    if not provider:
        enabled = _clean(source.get("OMNIGENT_AUTH_ENABLED", "1")).lower()
        if enabled in {"1", "true", "yes"}:
            oidc = _clean(source.get("OMNIGENT_OIDC_ISSUER"))
            provider = "oidc" if oidc else "accounts"
    if provider != "accounts":
        return ""
    return _clean(source.get("OMNIGENT_MACHINE_SUB"))


def resolved_machine_principal(*, env: Mapping[str, Any] | None = None) -> str:
    """Return the Omnigent machine principal MoonMind calls as, or ``""``.

    An explicit ``OMNIGENT_API_TOKEN`` wins, because that token, not the grant,
    then decides who the caller is and what it can read.
    """

    source = env if env is not None else os.environ
    if _clean(source.get("OMNIGENT_API_TOKEN")):
        return ""
    return configured_machine_principal(env=source)


def resolved_expected_host_owner(*, env: Mapping[str, Any] | None = None) -> str:
    """Return the owner a MoonMind host must register as.

    A machine principal owns every host its token registers, so it decides. The
    variable is only a fallback: each ``.env`` copied from the template sets it
    to ``local``.
    """

    source = env if env is not None else os.environ
    return resolved_machine_principal(env=source) or _clean(
        source.get("MOONMIND_OMNIGENT_EXPECTED_HOST_OWNER")
    )


def resolved_default_agent_name(*, env: Mapping[str, Any] | None = None) -> str:
    """Return configured default Omnigent agent name."""

    source = env if env is not None else os.environ
    return _clean(source.get("OMNIGENT_DEFAULT_AGENT_NAME"))


def resolved_native_ui_serving_enabled(*, env: Mapping[str, Any] | None = None) -> bool:
    """Return whether MoonMind serves the native Omnigent UI through its origin.

    Defaults to enabled so the canonical deployment routes native Workflow Chat
    through MoonMind-scoped routes (issue #3638 requirement 7). An operator may
    set ``OMNIGENT_NATIVE_UI_ENABLED=false`` to fall back to the read-only
    compatibility projection without disabling the rest of the bridge.
    """

    source = env if env is not None else os.environ
    raw = _clean(source.get("OMNIGENT_NATIVE_UI_ENABLED"))
    if not raw:
        return True
    return raw.lower() in _TRUE_VALUES


def resolved_host_runner_token(
    *, env: Mapping[str, Any] | None = None
) -> str | OmnigentMachineToken:
    """Return the credential a launched host uses to reach Omnigent.

    Without an explicit ``OMNIGENT_HOST_RUNNER_TOKEN``, a host gets the machine
    principal's token, which reaches every MoonMind session. Login mode needs a
    token per host first (see the multi-user access design).
    """

    source = env if env is not None else os.environ
    explicit = _clean(source.get("OMNIGENT_HOST_RUNNER_TOKEN"))
    if explicit or not resolved_machine_principal(env=source):
        return explicit
    return resolved_api_token(env=source)


def resolved_proxy_forward_headers(
    *, env: Mapping[str, Any] | None = None
) -> frozenset[str]:
    """Return the explicitly-configured upstream proxy header allowlist.

    Proxy mode forwards no MoonMind headers upstream by default (OmnigentBridge
    §16 rule 7); operators opt in per header via a comma-separated
    ``OMNIGENT_PROXY_FORWARD_HEADERS``. Names are normalized to lowercase.
    """

    source = env if env is not None else os.environ
    raw = _clean(source.get("OMNIGENT_PROXY_FORWARD_HEADERS"))
    if not raw:
        return frozenset()
    return frozenset(part.strip().lower() for part in raw.split(",") if part.strip())


# MoonLadderStudios/MoonMind#3878 invariant 7: on-demand generic hosts are
# admitted against aggregate machine capacity and a separately bounded
# cold-launch rate, so a deployment-selected provider ceiling of 8 or 16 can
# never translate into an unsafe number of simultaneous Docker containers or a
# launch storm on one host.
OMNIGENT_GENERIC_HOST_CAPACITY_ENV = "MOONMIND_OMNIGENT_GENERIC_HOST_CAPACITY"
OMNIGENT_GENERIC_HOST_CAPACITY_SETTING_KEY = "omnigent.generic_host_capacity"
OMNIGENT_GENERIC_HOST_MAX_CAPACITY = 256
OMNIGENT_GENERIC_HOST_COLD_LAUNCH_BURST_ENV = (
    "MOONMIND_OMNIGENT_GENERIC_HOST_COLD_LAUNCH_BURST"
)
OMNIGENT_GENERIC_HOST_COLD_LAUNCH_WINDOW_ENV = (
    "MOONMIND_OMNIGENT_GENERIC_HOST_COLD_LAUNCH_WINDOW_SECONDS"
)
#: Default aggregate ceiling for concurrently allocated generic hosts.
#: Conservative fresh-install default (MoonLadderStudios/MoonMind#4458): one
#: host. Each on-demand host is a bounded container with its own writable
#: home and state volume. The default is conservative, not a guarantee that
#: one host fits every machine: size the configured concurrency so it fits
#: the deployment's host. Deployments that already export an explicit value
#: keep it until the operator changes it; higher fixed concurrency remains
#: available through the same setting.
OMNIGENT_GENERIC_HOST_DEFAULT_CAPACITY = 1
#: A cold host launch pulls/starts a container and waits for registration, so
#: launches are bounded per window independently of the steady-state ceiling.
OMNIGENT_GENERIC_HOST_DEFAULT_COLD_LAUNCH_BURST = 2
OMNIGENT_GENERIC_HOST_DEFAULT_COLD_LAUNCH_WINDOW_SECONDS = 30


def _positive_int_from_env(
    value: object | None,
    *,
    default: int,
    env_name: str,
) -> int:
    cleaned = _clean(value)
    if not cleaned:
        return default
    try:
        parsed = int(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"invalid {env_name} value {cleaned!r}: expected a positive integer"
        ) from exc
    if parsed < 1:
        raise ValueError(
            f"invalid {env_name} value {cleaned!r}: expected a positive integer"
        )
    return parsed


def generic_host_capacity(*, env: Mapping[str, Any] | None = None) -> int:
    """Return the aggregate ceiling on concurrently allocated generic hosts."""

    source = env if env is not None else os.environ
    return _positive_int_from_env(
        source.get(OMNIGENT_GENERIC_HOST_CAPACITY_ENV),
        default=OMNIGENT_GENERIC_HOST_DEFAULT_CAPACITY,
        env_name=OMNIGENT_GENERIC_HOST_CAPACITY_ENV,
    )


def generic_host_cold_launch_burst(*, env: Mapping[str, Any] | None = None) -> int:
    """Return how many generic hosts may begin a cold launch per window."""

    source = env if env is not None else os.environ
    return _positive_int_from_env(
        source.get(OMNIGENT_GENERIC_HOST_COLD_LAUNCH_BURST_ENV),
        default=OMNIGENT_GENERIC_HOST_DEFAULT_COLD_LAUNCH_BURST,
        env_name=OMNIGENT_GENERIC_HOST_COLD_LAUNCH_BURST_ENV,
    )


def generic_host_cold_launch_window_seconds(
    *, env: Mapping[str, Any] | None = None
) -> int:
    """Return the cold-launch rate window in seconds."""

    source = env if env is not None else os.environ
    return _positive_int_from_env(
        source.get(OMNIGENT_GENERIC_HOST_COLD_LAUNCH_WINDOW_ENV),
        default=OMNIGENT_GENERIC_HOST_DEFAULT_COLD_LAUNCH_WINDOW_SECONDS,
        env_name=OMNIGENT_GENERIC_HOST_COLD_LAUNCH_WINDOW_ENV,
    )


__all__ = [
    "MOONMIND_OMNIGENT_EVIDENCE_POLICY_ENV",
    "OMNIGENT_DISABLED_MESSAGE",
    "OMNIGENT_GENERIC_CLAUDE_QUALIFIED_ENV",
    "OMNIGENT_GENERIC_CODEX_QUALIFIED_ENV",
    "OMNIGENT_GENERIC_HOST_CAPACITY_ENV",
    "OMNIGENT_GENERIC_HOST_CAPACITY_SETTING_KEY",
    "OMNIGENT_GENERIC_HOST_COLD_LAUNCH_BURST_ENV",
    "OMNIGENT_GENERIC_HOST_COLD_LAUNCH_WINDOW_ENV",
    "OMNIGENT_GENERIC_HOST_DEFAULT_CAPACITY",
    "OMNIGENT_GENERIC_HOST_DEFAULT_COLD_LAUNCH_BURST",
    "OMNIGENT_GENERIC_HOST_DEFAULT_COLD_LAUNCH_WINDOW_SECONDS",
    "OMNIGENT_GENERIC_HOST_ENABLED_ENV",
    "OMNIGENT_GENERIC_HOST_MAX_CAPACITY",
    "OMNIGENT_OPENCODE_ENABLED_ENV",
    "OMNIGENT_RUNTIME_ACTIVE_SKILLS_DIR",
    "OPENCODE_API_KEY_ENV",
    "OPENCODE_CONTRIBUTOR_DATA_USE_ENV",
    "OPENCODE_MODEL_CATALOG_DEFAULT_MAX_AGE_HOURS",
    "OPENCODE_MODEL_CATALOG_MAX_AGE_ENV",
    "OPENCODE_MODEL_CATALOG_MAX_DERIVED_REFRESH_LEAD",
    "OPENCODE_MODEL_CATALOG_REFRESH_LEAD_ENV",
    "OmnigentRuntimeGate",
    "build_omnigent_gate",
    "configured_machine_principal",
    "generic_claude_qualified",
    "generic_codex_qualified",
    "generic_host_capacity",
    "generic_host_cold_launch_burst",
    "generic_host_cold_launch_window_seconds",
    "generic_host_enabled",
    "is_omnigent_enabled",
    "omnigent_evidence_policy",
    "omnigent_admission_mode",
    "omnigent_requires_certification",
    "opencode_contributor_data_use_accepted",
    "opencode_model_catalog_max_age",
    "opencode_model_catalog_refresh_lead",
    "opencode_support_enabled",
    "resolved_api_token",
    "resolved_default_agent_name",
    "resolved_expected_host_owner",
    "resolved_host_runner_token",
    "resolved_machine_principal",
    "resolved_native_ui_serving_enabled",
    "resolved_opencode_api_key",
    "resolved_proxy_forward_headers",
    "resolved_server_url",
]
