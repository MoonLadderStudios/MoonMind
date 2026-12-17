"""What each Omnigent capture setting means and which values a run gets.

The evidence writer, launch admission, and the bridge all resolve their settings
here, so one value has one effect wherever it was authored.

Every capture saves its mandatory recovery records: diagnostics, external
state, and the capture manifest. ``required`` names those records and cannot
turn them off. The other switches select optional evidence, with ``evidence`` as
the master switch over every group except the event journals.
``requireFullEvidence`` is the only setting that makes missing optional evidence
fail the run.

New settings are validated strictly. Recorded ones are only read: a plan admitted
by an older release keeps launching, and whatever it cannot have is reported.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

MANDATORY_RECOVERY_RECORDS = ("diagnostics", "externalState", "captureManifest")

# The artifact store's standard period, so naming it equals omitting it.
DEFAULT_RETENTION_DAYS = 30
MAX_RETENTION_DAYS = 3650

# Written by the host binder, never authored: the launch policy's own limit.
RETENTION_CEILING_KEY = "retentionCeilingDays"

_EVIDENCE_GROUPS = (
    "snapshots",
    "childSessions",
    "changedFiles",
    "workspaceFiles",
    "workspaceDiffs",
    "sessionFiles",
)
_SWITCH_DEFAULTS: dict[str, bool] = {
    "stream": True,
    "evidence": True,
    **dict.fromkeys(_EVIDENCE_GROUPS, True),
    "requireFullEvidence": False,
    "deleteOmnigentSessionAfterHarvest": False,
}
CAPTURE_SETTING_NAMES = frozenset({*_SWITCH_DEFAULTS, "required", "retentionDays"})


class CaptureSettingsError(ValueError):
    """A newly authored capture setting is unsupported or out of range."""


@dataclass(frozen=True, slots=True)
class CaptureSettings:
    """The decisions one capture follows."""

    switches: Mapping[str, bool]
    retention_days: int = DEFAULT_RETENTION_DAYS
    # Recorded settings that had no effect, with the reason for each.
    ignored: Mapping[str, str] = field(default_factory=dict)

    def enabled(self, name: str) -> bool:
        return self.switches[name]

    @property
    def recovery_retention_days(self) -> int:
        """Recovery records outlive the evidence they index, never less."""

        return max(self.retention_days, DEFAULT_RETENTION_DAYS)

    def as_manifest(self) -> dict[str, Any]:
        manifest: dict[str, Any] = {
            "mandatoryRecords": list(MANDATORY_RECOVERY_RECORDS),
            "effective": {
                **self.switches,
                "retentionDays": self.retention_days,
                "recoveryRetentionDays": self.recovery_retention_days,
            },
        }
        if self.ignored:
            manifest["ignored"] = dict(self.ignored)
        return manifest


def _days(value: Any) -> int | None:
    """Return a usable day count, or None."""

    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 1 <= value <= MAX_RETENTION_DAYS else None


def resolve_capture_settings(recorded: Mapping[str, Any] | None) -> CaptureSettings:
    """Read recorded settings without ever refusing the run they belong to."""

    ignored: dict[str, str] = {}
    switches = dict(_SWITCH_DEFAULTS)
    recorded = {
        key: value for key, value in (recorded or {}).items() if value is not None
    }
    ceiling = _days(recorded.pop(RETENTION_CEILING_KEY, None))
    days = ceiling or DEFAULT_RETENTION_DAYS
    for key, value in recorded.items():
        if key in switches:
            switches[key] = bool(value)
        elif key == "required":
            if not value:
                ignored[key] = "mandatory recovery records are always saved"
        elif key == "retentionDays":
            requested = _days(value)
            if requested is None:
                ignored[key] = "not a supported number of days"
            elif ceiling is not None and requested > ceiling:
                ignored[key] = f"limited to {ceiling} days by the launch policy"
            else:
                days = requested
        else:
            ignored[str(key)] = "not a supported capture setting"
    if not switches["evidence"]:
        switches.update(dict.fromkeys(_EVIDENCE_GROUPS, False))
    return CaptureSettings(switches=switches, retention_days=days, ignored=ignored)


def bind_retention_ceiling(recorded: Mapping[str, Any], ceiling: Any) -> dict[str, Any]:
    """Add the launch policy's day limit to a plan's settings when it matters.

    The plan itself stays as admitted. A launch policy without a usable limit
    allows the standard period.
    """

    limit = _days(ceiling) or DEFAULT_RETENTION_DAYS
    bound = {**recorded, RETENTION_CEILING_KEY: limit}
    if (
        resolve_capture_settings(bound).retention_days
        == resolve_capture_settings(recorded).retention_days
    ):
        return dict(recorded)
    return bound


def validate_capture_settings(authored: Any, *, path: str) -> dict[str, Any]:
    """Return newly authored settings, or say which one cannot be honored.

    ``None`` means the setting was left out.
    """

    if not isinstance(authored, Mapping):
        raise CaptureSettingsError(f"{path} must be an object")
    settings = {key: value for key, value in authored.items() if value is not None}
    unsupported = sorted(str(key) for key in set(settings) - CAPTURE_SETTING_NAMES)
    if unsupported:
        raise CaptureSettingsError(
            f"{path} has unsupported settings: {', '.join(unsupported)}. "
            f"Supported settings are {', '.join(sorted(CAPTURE_SETTING_NAMES))}."
        )
    for key, value in settings.items():
        if key == "retentionDays":
            if _days(value) is None:
                raise CaptureSettingsError(
                    f"{path}.retentionDays must be a whole number of days from 1 "
                    f"to {MAX_RETENTION_DAYS}"
                )
        elif key == "workspaceDiffs" and value == "capability_probe":
            continue
        elif not isinstance(value, bool):
            raise CaptureSettingsError(f"{path}.{key} must be true or false")
        elif key == "required" and not value:
            raise CaptureSettingsError(
                f"{path}.required cannot be false: diagnostics, external state, and "
                "the capture manifest are always saved. Turn off evidence or stream "
                "to save less, or set requireFullEvidence to fail on missing evidence."
            )
    return settings


def supported_capture_settings(recorded: Any) -> dict[str, Any]:
    """Keep the recorded settings that a new request could still author.

    Reusing a saved plan or definition never fails on a setting that had no
    effect when it was admitted.
    """

    supported: dict[str, Any] = {}
    for key, value in recorded.items() if isinstance(recorded, Mapping) else ():
        try:
            supported.update(validate_capture_settings({key: value}, path="capture"))
        except CaptureSettingsError:
            continue
    return supported


def enforce_retention_ceiling(
    settings: Mapping[str, Any], *, ceiling: Any, path: str, source: str
) -> None:
    """Refuse a newly authored day count above what its owner allows."""

    limit, requested = _days(ceiling), _days(settings.get("retentionDays"))
    if limit is not None and requested is not None and requested > limit:
        raise CaptureSettingsError(
            f"{path}.retentionDays exceeds the selected {source} ceiling of "
            f"{limit} days"
        )


__all__ = [
    "CAPTURE_SETTING_NAMES",
    "CaptureSettings",
    "CaptureSettingsError",
    "DEFAULT_RETENTION_DAYS",
    "MANDATORY_RECOVERY_RECORDS",
    "RETENTION_CEILING_KEY",
    "bind_retention_ceiling",
    "enforce_retention_ceiling",
    "resolve_capture_settings",
    "supported_capture_settings",
    "validate_capture_settings",
]
