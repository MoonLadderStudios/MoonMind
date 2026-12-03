"""The deprecate-then-reject table for retired configuration names.

Source issues: MoonLadderStudios/MoonMind#3835, MoonLadderStudios/MoonMind#5341,
MoonLadderStudios/MoonMind#5342, MoonLadderStudios/MoonMind#5526.
"""

from __future__ import annotations

import json
import pathlib
import re

import pytest

from moonmind.config.obsolete_configuration import (
    OBSOLETE_CONFIGURATION,
    ObsoleteConfiguration,
    ObsoleteConfigurationError,
    assert_obsolete_configuration,
)
from moonmind.omnigent.runtime_provider_rollout import (
    RUNTIME_PROVIDER_ROLLBACK_ENV,
    parse_rollback_controls,
)


def test_generic_host_image_aliases_are_still_honored() -> None:
    rows = {
        entry.variable: entry
        for entry in OBSOLETE_CONFIGURATION
        if entry.retirement_path_id == "omnigent.legacy.host_image_variable_alias"
    }
    assert set(rows) == {
        "OMNIGENT_HOST_IMAGE_REF",
        "OMNIGENT_HOST_IMAGE",
        "OMNIGENT_HOST_IMAGE_TAG",
    }
    for variable, entry in rows.items():
        # Still honored: a pin warns at startup but never fails it.
        warnings = assert_obsolete_configuration({variable: "registry.test/pin:1"})
        assert len(warnings) == 1, variable
        assert "OMNIGENT_SHARED_HOST_IMAGE_REF" in warnings[0], variable
        assert not entry.removed, variable


def test_a_shipped_default_is_equivalent_to_omitting_the_variable() -> None:
    removed = (
        ObsoleteConfiguration(
            variable="OMNIGENT_HOST_IMAGE_TAG",
            retirementPathId="omnigent.legacy.host_image_variable_alias",
            replacement="OMNIGENT_SHARED_HOST_IMAGE_TAG",
            deprecated=True,
            removed=True,
            guidance="Pin OMNIGENT_SHARED_HOST_IMAGE_REF instead.",
            shippedDefault="latest",
        ),
    )
    assert (
        assert_obsolete_configuration(
            {"OMNIGENT_HOST_IMAGE_TAG": " latest "}, configuration=removed
        )
        == ()
    )
    with pytest.raises(ObsoleteConfigurationError, match="OMNIGENT_HOST_IMAGE_TAG"):
        assert_obsolete_configuration(
            {"OMNIGENT_HOST_IMAGE_TAG": "2026.11.1"}, configuration=removed
        )


def test_compose_injected_defaults_never_count_as_obsolete_configuration() -> None:
    """Compose injects these defaults into processes that never chose them.

    Even after every row is removed, a default Compose still supplies must not
    fail startup, or the default deployment could not start.
    """

    compose = (
        pathlib.Path(__file__).resolve().parents[3] / "docker-compose.yaml"
    ).read_text(encoding="utf-8")
    variables = {entry.variable for entry in OBSOLETE_CONFIGURATION}
    injected = {
        (match.group(1), match.group(2))
        for match in re.finditer(r"\$\{([A-Z0-9_]+):-([^}$]*)\}", compose)
        if match.group(1) in variables
    }
    assert ("OMNIGENT_HOST_IMAGE", "ghcr.io/omnigent-ai/omnigent-host") in injected
    removed = tuple(
        entry.model_copy(
            update={"deprecated": True, "removed": True, "guidance": "fixture"}
        )
        for entry in OBSOLETE_CONFIGURATION
    )
    for variable, default in sorted(injected):
        assert (
            assert_obsolete_configuration({variable: default}, configuration=removed)
            == ()
        ), variable


def test_obsolete_configuration_fails_with_an_actionable_message() -> None:
    deprecated = (
        ObsoleteConfiguration(
            variable="OMNIGENT_HOST_IMAGE_REF",
            retirementPathId="omnigent.legacy.host_image_variable_alias",
            replacement="OMNIGENT_SHARED_HOST_IMAGE_REF",
            deprecated=True,
            guidance="Repin the shared image digest before the next release.",
        ),
    )
    warnings = assert_obsolete_configuration(
        {"OMNIGENT_HOST_IMAGE_REF": "img@sha256:a"}, configuration=deprecated
    )
    assert warnings and "OMNIGENT_SHARED_HOST_IMAGE_REF" in warnings[0]
    assert "omnigent.legacy.host_image_variable_alias" in warnings[0]

    removed = (deprecated[0].model_copy(update={"removed": True}),)
    with pytest.raises(ObsoleteConfigurationError, match="no longer honored"):
        assert_obsolete_configuration(
            {"OMNIGENT_HOST_IMAGE_REF": "img@sha256:a"}, configuration=removed
        )
    # Names match case-insensitively, as settings read them.
    with pytest.raises(ObsoleteConfigurationError, match="no longer honored"):
        assert_obsolete_configuration(
            {"omnigent_host_image_ref": "img@sha256:a"}, configuration=removed
        )
    # An unset or blank obsolete variable never fails startup.
    assert assert_obsolete_configuration({}, configuration=removed) == ()
    assert (
        assert_obsolete_configuration(
            {"OMNIGENT_HOST_IMAGE_REF": "  "}, configuration=removed
        )
        == ()
    )


def test_obsolete_configuration_row_has_exactly_one_deletion_owner() -> None:
    with pytest.raises(ValueError, match="removal condition"):
        ObsoleteConfiguration(
            variable="MINIO_BUCKET", replacement="TEMPORAL_ARTIFACT_S3_BUCKET"
        )
    with pytest.raises(ValueError, match="removal condition"):
        ObsoleteConfiguration(
            variable="OMNIGENT_HOST_IMAGE_REF",
            retirementPathId="omnigent.legacy.host_image_variable_alias",
            replacement="OMNIGENT_SHARED_HOST_IMAGE_REF",
            removalCondition="Fixture condition.",
        )


def test_obsolete_configuration_cannot_skip_its_deprecation_window() -> None:
    with pytest.raises(ValueError, match="deprecation window"):
        ObsoleteConfiguration(
            variable="OMNIGENT_HOST_IMAGE_REF",
            retirementPathId="omnigent.legacy.host_image_variable_alias",
            replacement="OMNIGENT_SHARED_HOST_IMAGE_REF",
            removed=True,
        )


# ------------------------- the folded Omnigent session supervisor rollback mode

# Each retired supervisor mode and the rollback control that now covers it.
SUPERVISOR_MODES = {
    "disable_new_admission": "stop_all_new_omnigent_work",
    "disable_new_selection": "stop_all_new_omnigent_work",
    "complete_stop": "stop_all_new_omnigent_work",
    "chat_read_only": "disable_native_interactive_chat",
    "revert_default_to_legacy": "restore_legacy_or_direct_default",
}


@pytest.mark.parametrize("prefix", ("", "FEATURE_FLAGS__"))
@pytest.mark.parametrize(("mode", "control"), sorted(SUPERVISOR_MODES.items()))
def test_a_set_supervisor_rollback_mode_fails_startup_naming_its_control(
    prefix: str, mode: str, control: str
) -> None:
    """A kept stop must not silently re-enable new work once nothing reads it."""

    name = f"{prefix}OMNIGENT_SESSION_SUPERVISOR_ROLLBACK_MODE"
    with pytest.raises(ObsoleteConfigurationError) as excinfo:
        assert_obsolete_configuration({name: mode})
    message = str(excinfo.value)
    assert f"{name} is obsolete; set {RUNTIME_PROVIDER_ROLLBACK_ENV} instead" in (
        message
    )
    assert mode in message and control in message
    # The guidance names a control the rollback setting actually accepts.
    assert [item.value for item in parse_rollback_controls(control)] == [control]


@pytest.mark.parametrize("prefix", ("", "FEATURE_FLAGS__"))
@pytest.mark.parametrize("value", ("none", " NONE ", ""))
def test_the_default_supervisor_rollback_mode_starts_cleanly(
    prefix: str, value: str
) -> None:
    name = f"{prefix}OMNIGENT_SESSION_SUPERVISOR_ROLLBACK_MODE"
    assert assert_obsolete_configuration({name: value}) == ()


@pytest.mark.parametrize(
    "key",
    (
        "omnigent_session_supervisor_rollback_mode",
        "OMNIGENT_SESSION_SUPERVISOR_ROLLBACK_MODE",
        "FEATURE_FLAGS__OMNIGENT_SESSION_SUPERVISOR_ROLLBACK_MODE",
    ),
)
def test_a_supervisor_rollback_mode_in_the_feature_flags_json_fails_startup(
    key: str,
) -> None:
    """Settings also read the mode from a key of the FEATURE_FLAGS JSON value."""

    env = {"feature_flags": json.dumps({key: "complete_stop"})}
    with pytest.raises(ObsoleteConfigurationError) as excinfo:
        assert_obsolete_configuration(env)
    message = str(excinfo.value)
    assert (
        "FEATURE_FLAGS__OMNIGENT_SESSION_SUPERVISOR_ROLLBACK_MODE "
        "(a key of the FEATURE_FLAGS JSON value) is obsolete; "
        f"set {RUNTIME_PROVIDER_ROLLBACK_ENV} instead"
    ) in message
    assert "stop_all_new_omnigent_work" in message


@pytest.mark.parametrize(
    "value",
    (
        json.dumps({"omnigent_session_supervisor_rollback_mode": "none"}),
        json.dumps({"preset_catalog": False}),
        "not json",
        "[]",
    ),
)
def test_feature_flags_json_without_a_retired_mode_starts_cleanly(value: str) -> None:
    assert assert_obsolete_configuration({"FEATURE_FLAGS": value}) == ()
