"""The deprecate-then-reject table for retired configuration names.

Source issues: MoonLadderStudios/MoonMind#3835, MoonLadderStudios/MoonMind#5341,
MoonLadderStudios/MoonMind#5526.

The API and every Temporal worker check this table at startup, so a deployment
that still supplies a retired name is told what replaced it instead of having
the value silently ignored. During a deprecation window a supplied value warns;
once a row is removed, startup fails.
"""

from __future__ import annotations

import json
import os
from typing import Any, Mapping

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ObsoleteConfiguration(BaseModel):
    """One configuration identity that is on its way out of the product."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    variable: str
    # Who decides when the row is deleted: a retirement row in
    # ``moonmind.omnigent.legacy_retirement`` whose code still honors the
    # variable, or, for a variable nothing honors any more, the row's own
    # removal condition. Exactly one is set.
    retirement_path_id: str = Field("", alias="retirementPathId")
    removal_condition: str = Field("", alias="removalCondition")
    # Empty when nothing replaces the variable; the deployment removes it.
    replacement: str = ""
    # False while the variable is still honored (nothing to warn about yet).
    # True once the deployment must stop supplying it.
    deprecated: bool = False
    removed: bool = False
    guidance: str = ""
    # The value .env-template and Compose shipped. It selects exactly what
    # omitting the variable selects, so an untouched .env neither warns nor
    # fails startup, during the window or after removal.
    shipped_default: str = Field("", alias="shippedDefault")

    @model_validator(mode="after")
    def _validate(self) -> "ObsoleteConfiguration":
        if bool(self.retirement_path_id.strip()) == bool(
            self.removal_condition.strip()
        ):
            raise ValueError(
                f"{self.variable}: name a retirement path or record a removal "
                "condition, not both"
            )
        if self.removed and not self.deprecated:
            raise ValueError(
                f"{self.variable}: a removed variable must pass through its "
                "deprecation window first"
            )
        if self.deprecated and not self.guidance.strip():
            raise ValueError(
                f"{self.variable}: a deprecated variable needs actionable guidance"
            )
        return self


_HOST_IMAGE_ALIAS_GUIDANCE = (
    "Choose the host image through OMNIGENT_SHARED_HOST_IMAGE_REF (or "
    "OMNIGENT_SHARED_HOST_IMAGE and OMNIGENT_SHARED_HOST_IMAGE_TAG) and remove "
    "this variable from the deployment's .env. The alias is still honored "
    "until it is removed."
)

# The Omnigent session supervisor once read its own stop modes. They are folded
# into the one new-work stop control. Rejecting a kept mode keeps an operator's
# stop from silently turning back into admitted work; ``none`` selects what
# omitting the variable selects.
_SUPERVISOR_ROLLBACK_MODE_GUIDANCE = (
    "Stop new Omnigent work with MOONMIND_OMNIGENT_RUNTIME_PROVIDER_ROLLBACK: "
    "disable_new_admission, disable_new_selection and complete_stop are "
    "stop_all_new_omnigent_work; chat_read_only is "
    "disable_native_interactive_chat; revert_default_to_legacy is "
    "restore_legacy_or_direct_default. Work already running keeps its "
    "recorded plan."
)

# Every obsolete configuration identity: the API and every worker warn about it
# during its deprecation window and fail startup once it is removed. The Pi
# alias is not deprecated yet: it remains a supported way to pin a prior image.
OBSOLETE_CONFIGURATION: tuple[ObsoleteConfiguration, ...] = (
    ObsoleteConfiguration(
        variable="OMNIGENT_HOST_IMAGE_REF",
        retirementPathId="omnigent.legacy.host_image_variable_alias",
        replacement="OMNIGENT_SHARED_HOST_IMAGE_REF",
        deprecated=True,
        guidance=_HOST_IMAGE_ALIAS_GUIDANCE,
    ),
    ObsoleteConfiguration(
        variable="OMNIGENT_HOST_IMAGE",
        retirementPathId="omnigent.legacy.host_image_variable_alias",
        replacement="OMNIGENT_SHARED_HOST_IMAGE",
        deprecated=True,
        guidance=_HOST_IMAGE_ALIAS_GUIDANCE,
        shippedDefault="ghcr.io/omnigent-ai/omnigent-host",
    ),
    ObsoleteConfiguration(
        variable="OMNIGENT_HOST_IMAGE_TAG",
        retirementPathId="omnigent.legacy.host_image_variable_alias",
        replacement="OMNIGENT_SHARED_HOST_IMAGE_TAG",
        deprecated=True,
        guidance=_HOST_IMAGE_ALIAS_GUIDANCE,
        shippedDefault="latest",
    ),
    ObsoleteConfiguration(
        variable="OMNIGENT_OPENCODE_HOST_IMAGE_REF",
        retirementPathId="omnigent.legacy.opencode_host_image_alias",
        replacement="OMNIGENT_SHARED_HOST_IMAGE_REF",
        deprecated=True,
        guidance=(
            "No Host Class launches this image any more; OpenCode runs "
            "omnigent-opencode@2 on the shared host image. Pin that image "
            "through OMNIGENT_SHARED_HOST_IMAGE_REF and remove this variable "
            "from the deployment's .env."
        ),
    ),
    ObsoleteConfiguration(
        variable="OMNIGENT_PI_HOST_IMAGE_REF",
        retirementPathId="omnigent.legacy.pi_host_image_alias",
        replacement="OMNIGENT_SHARED_HOST_IMAGE_REF",
    ),
    *(
        ObsoleteConfiguration(
            variable=f"{prefix}OMNIGENT_SESSION_SUPERVISOR_ROLLBACK_MODE",
            removalCondition=(
                "One release after 2026-12-02, when this table became the "
                "setting's only reader: delete the row."
            ),
            replacement="MOONMIND_OMNIGENT_RUNTIME_PROVIDER_ROLLBACK",
            deprecated=True,
            removed=True,
            guidance=_SUPERVISOR_ROLLBACK_MODE_GUIDANCE,
            shippedDefault="none",
        )
        for prefix in ("", "FEATURE_FLAGS__")
    ),
)


class ObsoleteConfigurationError(RuntimeError):
    """Raised at startup when a deployment supplies obsolete configuration."""


# Settings also read the whole feature-flag group from this one JSON value,
# matching each key to a field name or alias case-insensitively.
_FEATURE_FLAGS_JSON = "FEATURE_FLAGS"
_FEATURE_FLAGS_PREFIX = "FEATURE_FLAGS__"


def _feature_flags_json_keys(raw: Any) -> dict[str, Any]:
    """Each key of a ``FEATURE_FLAGS`` JSON object as its ``FEATURE_FLAGS__`` name."""

    try:
        parsed = json.loads(str(raw or ""))
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    keys: dict[str, Any] = {}
    for key, value in parsed.items():
        name = str(key).strip().upper()
        if not name.startswith(_FEATURE_FLAGS_PREFIX):
            name = _FEATURE_FLAGS_PREFIX + name
        keys[name] = value
    return keys


def assert_obsolete_configuration(
    env: Mapping[str, str],
    *,
    configuration: tuple[ObsoleteConfiguration, ...] | None = None,
) -> tuple[str, ...]:
    """Fail startup on obsolete configuration; return deprecation warnings.

    During the deprecation window a supplied variable produces an actionable
    operator warning naming its replacement. After removal the same variable is
    rejected outright instead of being silently ignored. A blank value or the
    shipped default is treated as omitted. Names and the shipped default match
    case-insensitively, as settings read them. A key of the ``FEATURE_FLAGS``
    JSON value counts as its ``FEATURE_FLAGS__`` variable, because settings
    read it the same way.
    """

    if configuration is None:
        configuration = OBSOLETE_CONFIGURATION
    # Each supplied value, and whether it came from the FEATURE_FLAGS JSON.
    supplied: dict[str, list[tuple[str, bool]]] = {}

    def supply(name: str, raw: Any, *, from_json: bool = False) -> None:
        value = "" if raw is None else str(raw).strip()
        if value:
            supplied.setdefault(name.strip().upper(), []).append((value, from_json))

    for key, raw in env.items():
        supply(str(key), raw)
        if str(key).strip().upper() == _FEATURE_FLAGS_JSON:
            for name, value in _feature_flags_json_keys(raw).items():
                supply(name, value, from_json=True)
    warnings: list[str] = []
    rejected: list[str] = []
    for entry in configuration:
        offending = [
            from_json
            for value, from_json in supplied.get(entry.variable.upper(), ())
            if value.casefold() != entry.shipped_default.casefold()
        ]
        if not offending:
            continue
        action = (
            f"set {entry.replacement} instead" if entry.replacement else "remove it"
        )
        owner = (
            f" (retirement row {entry.retirement_path_id})"
            if entry.retirement_path_id
            else ""
        )
        where = (
            f" (a key of the {_FEATURE_FLAGS_JSON} JSON value)"
            if any(offending)
            else ""
        )
        message = f"{entry.variable}{where} is obsolete; {action}{owner}."
        if entry.removed:
            rejected.append(f"{message} {entry.guidance}".strip())
        elif entry.deprecated:
            warnings.append(f"{message} {entry.guidance}".strip())
    if rejected:
        raise ObsoleteConfigurationError(
            "obsolete configuration is no longer honored: " + " ".join(rejected)
        )
    return tuple(warnings)


def enforce_obsolete_configuration_at_startup(
    log: Any,
    *,
    env: Mapping[str, str] | None = None,
    configuration: tuple[ObsoleteConfiguration, ...] | None = None,
) -> tuple[str, ...]:
    """The shared process-startup check for obsolete configuration.

    Every process that consumes these settings calls this — the API and each
    separately restartable Temporal worker — so restarting or deploying one
    process without the other can neither skip the deprecation warning nor
    silently accept a variable another process rejects.

    Raises :class:`ObsoleteConfigurationError` on a removed variable; returns the
    deprecation warnings it logged.
    """

    from dotenv import dotenv_values

    from moonmind.config import paths
    from moonmind.omnigent.bootstrap.store import load_installed_release_image_env

    environment = os.environ if env is None else env
    # Settings also load ``.env`` without exporting it. As there, the process
    # environment wins over the file, matching names case-insensitively.
    exported = {str(key).strip().upper() for key in environment}
    source = {
        key: value or ""
        for key, value in dotenv_values(paths.ENV_FILE, encoding="utf-8").items()
        if key.strip().upper() not in exported
    }
    source.update(environment)
    # The release controller renders its recorded refs into ``.env.deploy``.
    # Only a value the deployment supplies itself is obsolete configuration.
    generated = load_installed_release_image_env()
    warnings = assert_obsolete_configuration(
        {key: value for key, value in source.items() if generated.get(key) != value},
        configuration=configuration,
    )
    for warning in warnings:
        log.warning("Obsolete configuration: %s", warning)
    return warnings


__all__ = [
    "OBSOLETE_CONFIGURATION",
    "ObsoleteConfiguration",
    "ObsoleteConfigurationError",
    "assert_obsolete_configuration",
    "enforce_obsolete_configuration_at_startup",
]
