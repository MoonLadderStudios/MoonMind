"""Legacy path register + CI guard tests.

Source issues: MoonLadderStudios/MoonMind#3712, MoonLadderStudios/MoonMind#3835,
MoonLadderStudios/MoonMind#3932, MoonLadderStudios/MoonMind#5526.
"""

from __future__ import annotations

import pathlib

import pytest

from moonmind.config.obsolete_configuration import OBSOLETE_CONFIGURATION
from moonmind.omnigent.legacy_retirement import (
    RETIREMENT_INVENTORY,
    LegacyPathRecord,
    RetirementGuardError,
    assert_inventory_is_complete,
)
from moonmind.omnigent.retirement_surfaces import (
    discover_legacy_surfaces,
    parse_surface_ref,
)


def _record(**overrides: object) -> LegacyPathRecord:
    payload: dict[str, object] = {
        "pathId": "omnigent.legacy.fixture",
        "owner": "omnigent-control-plane",
        "description": "Fixture row.",
        "surfaces": (
            "python:moonmind.omnigent.bridge_store:OmnigentBridgeSessionStore",
        ),
        "newAdmissionSource": "moonmind.omnigent.execute:run_omnigent_execution",
        "consumer": "Fixture consumer.",
        "removalCondition": "Fixture removal condition.",
        "sharedOperation": "Shared op.",
        "missingOutcome": "Gap.",
    }
    payload.update(overrides)
    return LegacyPathRecord(**payload)  # type: ignore[arg-type]


# ------------------------------------------------------------------ records


@pytest.mark.parametrize(
    "field",
    [
        "newAdmissionSource",
        "consumer",
        "removalCondition",
        "sharedOperation",
        "missingOutcome",
    ],
)
def test_record_names_its_source_consumer_removal_and_gap(field: str) -> None:
    with pytest.raises(ValueError, match="must name"):
        _record(**{field: "  "})


def test_every_retained_row_names_its_consumer_and_removal_condition() -> None:
    missing = sorted(
        path.path_id
        for path in RETIREMENT_INVENTORY
        if not path.consumer.strip() or not path.removal_condition.strip()
    )
    assert missing == []


@pytest.mark.parametrize(
    "surface",
    [
        "python:moonmind.workflows.temporal.runtime.launcher:ManagedRuntimeLauncher",
        "python:moonmind.workflows.temporal.workflows.agent_session:MoonMindAgentSessionWorkflow",
        "python:moonmind.workflows.temporal.runtime.codex_session_runtime:CodexManagedSessionRuntime",
    ],
)
def test_direct_launcher_and_agent_session_owners_are_inventoried(
    surface: str,
) -> None:
    owners = [path for path in RETIREMENT_INVENTORY if surface in path.surfaces]
    assert len(owners) == 1, surface
    assert owners[0].consumer.strip()
    assert owners[0].removal_condition.strip()


def test_a_row_decides_nothing_about_admission() -> None:
    # New work is stopped by the rollout policy's rollback control and the
    # direct-lane cutoff; a register row carries no admission class.
    with pytest.raises(ValueError):
        _record(retirementClass="new_admission_disabled")


def test_record_rejects_a_surface_ref_without_a_scheme() -> None:
    with pytest.raises(ValueError):
        _record(surfaces=("moonmind.omnigent.bridge_store:X",))


# ------------------------------------------------------------ stale rows


@pytest.mark.parametrize(
    "surface",
    (
        "python:moonmind.omnigent.bridge_store:__DeletedStore__",
        "compose-service:omnigent-host-gone",
        "script:start-deleted-host.sh",
    ),
)
def test_a_row_whose_surface_is_gone_must_be_deleted_with_the_code(
    surface: str,
) -> None:
    # Deleting a legacy component deletes its admission row in the same change;
    # there is no "removed" class or removal evidence to keep it around.
    stale = (*RETIREMENT_INVENTORY, _record(surfaces=(surface,)))
    with pytest.raises(RetirementGuardError, match="no longer exist"):
        assert_inventory_is_complete(stale)


def test_two_rows_cannot_share_a_path_id() -> None:
    duplicated = (
        *RETIREMENT_INVENTORY,
        _record(pathId=RETIREMENT_INVENTORY[0].path_id),
    )
    with pytest.raises(RetirementGuardError, match="duplicate retirement row"):
        assert_inventory_is_complete(duplicated)


def test_env_surface_evidence_excludes_the_inventory_itself(monkeypatch) -> None:
    """An ``env:`` row must not prove its own surface exists.

    ``legacy_retirement.py`` writes every inventoried variable into its own row,
    so including the inventory in the environment corpus let the guard pass
    after the real Compose and runtime handling for a retained variable had been
    deleted.
    """

    from moonmind.omnigent import retirement_surfaces

    variable = "OMNIGENT_ONLY_IN_THE_INVENTORY_IMAGE_REF"
    monkeypatch.setattr(
        retirement_surfaces, "COMPOSE_FILE", pathlib.Path("/nonexistent-compose.yaml")
    )
    retirement_surfaces.reset_surface_caches()
    try:
        assert retirement_surfaces.surface_exists(f"env:{variable}") is False
    finally:
        retirement_surfaces.reset_surface_caches()


def test_env_surface_evidence_ignores_comments_and_docstrings(monkeypatch) -> None:
    """Non-executable text is not a consumer of an environment identity."""

    from moonmind.omnigent import retirement_surfaces

    source = "\n".join(
        (
            '"""OMNIGENT_DOCSTRING_ONLY_REF is described here."""',
            "# OMNIGENT_COMMENT_ONLY_REF is mentioned here.",
            "import os",
            'value = os.environ["OMNIGENT_REALLY_CONSUMED_REF"]',
            "",
        )
    )
    executable = retirement_surfaces._executable_python_text(source)
    assert "OMNIGENT_DOCSTRING_ONLY_REF" not in executable
    assert "OMNIGENT_COMMENT_ONLY_REF" not in executable
    # An operand string is exactly how a variable is honored, so it is kept.
    assert "OMNIGENT_REALLY_CONSUMED_REF" in executable


# ------------------------------------------------------------- completeness


def test_inventory_covers_every_discovered_legacy_surface() -> None:
    assert_inventory_is_complete()


def test_discovery_finds_every_inventoried_surface_it_derives() -> None:
    # Completeness alone passes when discovery silently finds nothing, so the
    # detector must still see every row surface of a kind it derives from the
    # repository. Deleting a legacy component deletes its row, not this test.
    derived_schemes = {
        "realizer",
        "runtime-strategy",
        "script",
        "compose-service",
        "compose-profile",
        "env",
    }
    discovered = discover_legacy_surfaces()
    missed = sorted(
        ref
        for path in RETIREMENT_INVENTORY
        for ref in path.surfaces
        if parse_surface_ref(ref)[0] in derived_schemes and ref not in discovered
    )
    assert missed == []


def test_unclassified_new_legacy_dependency_fails_ci() -> None:
    # Simulate registering a new legacy realizer with no retirement row.
    with pytest.raises(RetirementGuardError, match="no retirement row"):
        assert_inventory_is_complete(
            discovered=discover_legacy_surfaces() | {"realizer:codex-legacy@2"}
        )


def test_two_rows_cannot_claim_the_same_surface() -> None:
    duplicated = (
        *RETIREMENT_INVENTORY,
        _record(
            pathId="omnigent.legacy.duplicate",
            surfaces=RETIREMENT_INVENTORY[0].surfaces,
        ),
    )
    with pytest.raises(RetirementGuardError, match="more than one row"):
        assert_inventory_is_complete(duplicated)


# --------------------------------------------------- obsolete configuration


def test_every_obsolete_configuration_row_records_when_it_is_deleted() -> None:
    """A row's deletion condition lives on its retirement row or on the row.

    Deleting a retirement row therefore fails here until the obsolete
    configuration rows that name it are resolved in the same change.
    """

    inventory = {path.path_id: path for path in RETIREMENT_INVENTORY}
    for entry in OBSOLETE_CONFIGURATION:
        if entry.retirement_path_id:
            condition = inventory[entry.retirement_path_id].removal_condition
        else:
            condition = entry.removal_condition
        assert condition.strip(), entry.variable
