"""Shared runtime-target selection and admission boundary.

Source issue: MoonLadderStudios/MoonMind#3833 (required work 2, 3, 4, 5, 9).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from moonmind.omnigent.runtime_provider_rollout import (
    RUNTIME_PROVIDER_ROLLBACK_ENV,
    RolloutReason,
    RolloutState,
    RuntimeProviderPathClass,
    default_runtime_provider_rollout_policy,
)
from moonmind.workflows.executions.runtime_target_selection import (
    AuthoringSurface,
    SelectionSource,
    resolve_default_runtime_id,
    resolve_runtime_target_catalog,
    resolve_runtime_target_selection,
    runtime_target_catalog_payload,
)

_CODEX_GATE = "MOONMIND_OMNIGENT_GENERIC_CODEX_QUALIFIED"
_CLAUDE_GATE = "MOONMIND_OMNIGENT_GENERIC_CLAUDE_QUALIFIED"

#: Every surface the issue names must resolve through this one boundary.
_REQUIRED_SURFACES = (
    AuthoringSurface.workflow_create,
    AuthoringSurface.preset_expansion,
    AuthoringSurface.schedule,
    AuthoringSurface.schedule_occurrence,
    AuthoringSurface.edit,
    AuthoringSurface.rerun,
    AuthoringSurface.retry_as_fresh_execution,
    AuthoringSurface.checkpoint_branch,
    AuthoringSurface.remediation,
    AuthoringSurface.linked_continuation,
    AuthoringSurface.api_submission,
    AuthoringSurface.mcp_submission,
)


def _policy(env: dict[str, str] | None = None):
    return default_runtime_provider_rollout_policy(env=env or {})


def _settings(default_runtime: str = "omnigent") -> SimpleNamespace:
    return SimpleNamespace(default_runtime=default_runtime)


# --- One shared boundary ----------------------------------------------------


@pytest.mark.parametrize("surface", _REQUIRED_SURFACES)
def test_every_authoring_surface_receives_the_same_promoted_default(surface):
    policy = _policy()
    selection = resolve_runtime_target_selection(
        surface=surface, workflow_settings=_settings(), policy=policy
    )
    assert selection.runtime_id == "omnigent"
    assert selection.target_id == "codex.generic-omnigent"
    assert selection.rollout_state is RolloutState.new_work_default
    assert selection.source is SelectionSource.rollout_default
    assert selection.policy_version == policy.policy_version
    assert selection.rollout_generation == 1
    assert selection.available is True


def test_boundary_never_reads_environment_variables_for_a_default(monkeypatch):
    """Given its policy inputs, the boundary resolves without the process env."""
    import os
    from collections.abc import Mapping

    def refuse(*_args, **_kwargs):
        raise AssertionError("runtime target boundary read the process environment")

    class NoEnvironment(Mapping):
        def __getitem__(self, key):
            refuse()

        def __iter__(self):
            refuse()

        def __len__(self):
            refuse()

    policy = _policy()

    def resolve():
        return (
            resolve_default_runtime_id(workflow_settings=_settings(), policy=policy),
            resolve_runtime_target_catalog(policy=policy),
            runtime_target_catalog_payload(policy=policy),
            resolve_runtime_target_selection(
                surface=AuthoringSurface.workflow_create,
                workflow_settings=_settings(),
                policy=policy,
            ),
            resolve_runtime_target_selection(
                surface=AuthoringSurface.schedule_occurrence,
                env={_CODEX_GATE: "true"},
            ),
        )

    expected = resolve()
    with monkeypatch.context() as no_environment:
        no_environment.setattr(os, "getenv", refuse)
        no_environment.setattr(os, "environ", NoEnvironment())
        observed = resolve()

    assert observed == expected


def test_boundary_emits_bounded_migration_telemetry_once_per_selection():
    from moonmind.omnigent.control_plane import metrics as control_plane_metrics

    control_plane_metrics.reset()
    try:
        resolve_runtime_target_selection(
            surface=AuthoringSurface.workflow_create,
            policy=_policy({_CODEX_GATE: "true"}),
        )
        series = {
            (name, tuple(sorted(labels.items()))): value
            for name, labels, value in control_plane_metrics.counter_series()
        }
        selected = [
            (labels, value)
            for (name, labels), value in series.items()
            if name == control_plane_metrics.MIGRATION_SELECTED_PATH
        ]
        assert len(selected) == 1
        labels, value = selected[0]
        assert value == 1
        assert dict(labels) == {
            "harness_class": "codex",
            "realizer_class": "generic_omnigent",
            "selection_source": "rollout_default",
        }
    finally:
        control_plane_metrics.reset()


def test_dashboard_config_projection_is_not_counted_as_a_selection():
    from moonmind.omnigent.control_plane import metrics as control_plane_metrics

    control_plane_metrics.reset()
    try:
        resolve_runtime_target_selection(
            surface=AuthoringSurface.dashboard_config, policy=_policy()
        )
        assert control_plane_metrics.counter_series() == ()
    finally:
        control_plane_metrics.reset()


def test_denied_selection_records_the_fallback_denial_metric():
    from moonmind.omnigent.control_plane import metrics as control_plane_metrics

    control_plane_metrics.reset()
    try:
        resolve_runtime_target_selection(
            surface=AuthoringSurface.api_submission,
            requested_target_id="claude.generic-omnigent",
            policy=_policy({_CLAUDE_GATE: "false"}),
        )
        denials = [
            (labels, value)
            for name, labels, value in control_plane_metrics.counter_series()
            if name == control_plane_metrics.MIGRATION_FALLBACK_DENIED
        ]
        assert denials == [
            ({"harness_class": "claude", "denial_reason": "rollout_disabled"}, 1)
        ]
    finally:
        control_plane_metrics.reset()


def test_active_rollback_control_is_recorded_at_the_selection_boundary():
    from moonmind.omnigent.control_plane import metrics as control_plane_metrics

    control_plane_metrics.reset()
    try:
        resolve_runtime_target_selection(
            surface=AuthoringSurface.workflow_create,
            workflow_settings=_settings(),
            policy=_policy(
                {
                    _CODEX_GATE: "true",
                    RUNTIME_PROVIDER_ROLLBACK_ENV: (
                        "restore_legacy_or_direct_default"
                    ),
                }
            ),
        )
        activations = [
            (labels, value)
            for name, labels, value in control_plane_metrics.counter_series()
            if name == control_plane_metrics.MIGRATION_ROLLBACK_ACTIVATION
        ]
        assert activations == [
            ({"rollback_control": "restore_legacy_or_direct_default"}, 1)
        ]
    finally:
        control_plane_metrics.reset()


def test_unknown_surface_fails_fast():
    with pytest.raises(ValueError):
        resolve_runtime_target_selection(
            surface="totally_new_surface", policy=_policy()
        )


# --- Promotion ---------------------------------------------------------------


def test_default_follows_the_rollout_policy_not_a_literal():
    # With shared Codex disabled, omitted intention takes the remaining shared
    # default without reopening the retired profile-bound row.
    unpromoted = _policy({_CODEX_GATE: "false"})
    assert resolve_default_runtime_id(policy=unpromoted) == "omnigent"
    selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create, policy=unpromoted
    )
    assert selection.target_id == "opencode.generic-omnigent"
    assert selection.path_class is RuntimeProviderPathClass.generic_omnigent
    assert selection.source is SelectionSource.rollout_default
    assert selection.available is True

    explicit_codex = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        requested_target_id="codex.generic-omnigent",
        policy=unpromoted,
    )
    assert explicit_codex.target_id == "codex.generic-omnigent"
    assert explicit_codex.available is False
    assert explicit_codex.replacement_required is True
    assert explicit_codex.reason_code is RolloutReason.rollout_disabled

    promoted = _policy({_CODEX_GATE: "true"})
    promoted_selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create, policy=promoted
    )
    assert promoted_selection.target_id == "codex.generic-omnigent"
    assert promoted_selection.path_class is (
        RuntimeProviderPathClass.generic_omnigent
    )


def test_authored_product_intention_resolves_to_the_qualified_target():
    policy = _policy({_CODEX_GATE: "true"})
    selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        requested_runtime="omnigent",
        policy=policy,
    )
    assert selection.source is SelectionSource.authored
    # The submitted canonical identity stays `omnigent`.
    assert selection.runtime_id == "omnigent"
    assert selection.target_id == "codex.generic-omnigent"


def test_profile_route_is_selected_as_non_authored_provenance():
    """An omitted runtime follows the selected Profile's route, not the default.

    The derived Harness is recorded as Profile-derived, never as authored, so
    later readers can tell a chosen runtime from one the Profile implied.
    """

    from moonmind.omnigent.control_plane import metrics as control_plane_metrics

    control_plane_metrics.reset()
    try:
        selection = resolve_runtime_target_selection(
            surface=AuthoringSurface.schedule,
            profile_runtime="codex_cli",
            policy=_policy({_CODEX_GATE: "true"}),
        )
        assert selection.source is SelectionSource.profile
        assert selection.runtime_id == "codex_cli"
        assert selection.available
        labels = [
            dict(labels)
            for name, labels, _value in control_plane_metrics.counter_series()
            if name == control_plane_metrics.MIGRATION_SELECTED_PATH
        ]
        assert [label["selection_source"] for label in labels] == ["profile"]
    finally:
        control_plane_metrics.reset()


@pytest.mark.parametrize("route", ["codex_cli", "omnigent"])
@pytest.mark.parametrize("authored", [False, True])
def test_inferred_account_preserves_runtime_selection_source(route, authored):
    selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        requested_runtime="codex_cli" if authored else None,
        profile_runtime=route,
        profile_harness_id="codex-native",
        workflow_settings=SimpleNamespace(
            default_runtime="codex_cli",
            provider_profile_ref="same-account",
            provider_profile_inferred=True,
        ),
        policy=_policy(),
    )
    assert selection.runtime_id == route
    assert selection.source is (
        SelectionSource.authored if authored else SelectionSource.configured_default
    )
    assert selection.available


def test_authored_runtime_wins_over_the_profile_route():
    selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        requested_runtime="omnigent",
        profile_runtime="codex_cli",
        policy=_policy({_CODEX_GATE: "true"}),
    )
    assert selection.source is SelectionSource.authored
    assert selection.runtime_id == "omnigent"


def test_claude_and_opencode_promotion_is_independent():
    policy = _policy({_CLAUDE_GATE: "true", _CODEX_GATE: "false"})
    catalog = resolve_runtime_target_catalog(policy=policy)
    states = {view.target_id: view.rollout_state for view in catalog}
    assert states["claude.generic-omnigent"] is RolloutState.explicit_only
    assert states["opencode.generic-omnigent"] is RolloutState.new_work_default
    assert states["codex.generic-omnigent"] is RolloutState.disabled


# --- Compatibility labeling --------------------------------------------------


def test_direct_and_legacy_paths_are_labeled_compatibility_choices():
    catalog = resolve_runtime_target_catalog(policy=_policy({_CODEX_GATE: "true"}))
    by_target = {view.target_id: view for view in catalog}
    assert by_target["codex.direct"].compatibility_path is True
    assert by_target["codex.direct"].runtime_id == "codex_cli"
    assert by_target["codex.direct"].default_eligible is False
    assert by_target["claude.direct"].compatibility_path is True
    legacy = by_target["codex.legacy-profile-bound-omnigent"]
    assert legacy.compatibility_path is True
    assert legacy.default_eligible is False
    # A promoted generic row is the only non-compatibility default.
    assert by_target["codex.generic-omnigent"].compatibility_path is False
    assert by_target["codex.generic-omnigent"].default_eligible is True


def test_catalog_labels_are_never_new_top_level_runtime_ids():
    catalog = resolve_runtime_target_catalog(policy=_policy({_CODEX_GATE: "true"}))
    assert {view.runtime_id for view in catalog} == {
        "omnigent",
        "codex_cli",
        "claude_code",
    }
    for view in catalog:
        assert view.target_id != view.runtime_id


# --- Immutable recorded authority --------------------------------------------


@pytest.mark.parametrize(
    "surface",
    (
        AuthoringSurface.edit,
        AuthoringSurface.rerun,
        AuthoringSurface.schedule_occurrence,
        AuthoringSurface.linked_continuation,
    ),
)
def test_continuation_surfaces_preserve_recorded_authority(surface):
    policy = _policy({_CODEX_GATE: "true"})
    selection = resolve_runtime_target_selection(
        surface=surface,
        recorded_target_id="codex.legacy-profile-bound-omnigent",
        recorded_runtime_id="omnigent",
        policy=policy,
    )
    assert selection.source is SelectionSource.recorded
    assert selection.target_id == "codex.legacy-profile-bound-omnigent"
    assert selection.rollout_state is RolloutState.retired_for_new_work
    # Retired for new work: still visible, but new submission needs a
    # replacement rather than a silent upgrade.
    assert selection.available is False
    assert selection.replacement_required is True


def test_rerun_may_explicitly_upgrade_to_the_qualified_target():
    policy = _policy({_CODEX_GATE: "true"})
    upgraded = resolve_runtime_target_selection(
        surface=AuthoringSurface.rerun,
        recorded_target_id="codex.legacy-profile-bound-omnigent",
        recorded_runtime_id="omnigent",
        upgrade_to_qualified_target=True,
        policy=policy,
    )
    assert upgraded.source is SelectionSource.rollout_default
    assert upgraded.target_id == "codex.generic-omnigent"


def test_unavailable_historical_selection_stays_visible_and_needs_replacement():
    selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.edit,
        recorded_target_id="codex.retired-experiment",
        recorded_runtime_id="omnigent",
        policy=_policy(),
    )
    assert selection.source is SelectionSource.recorded
    assert selection.runtime_id == "omnigent"
    assert selection.available is False
    assert selection.replacement_required is True
    assert selection.reason_code is RolloutReason.combination_not_registered


def test_retry_as_fresh_execution_authors_a_new_target():
    policy = _policy({_CODEX_GATE: "true"})
    selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.retry_as_fresh_execution,
        recorded_target_id="codex.legacy-profile-bound-omnigent",
        recorded_runtime_id="omnigent",
        policy=policy,
    )
    # A fresh execution is new work, so it takes the promoted target.
    assert selection.source is SelectionSource.rollout_default
    assert selection.target_id == "codex.generic-omnigent"


# --- Fail-closed selection ---------------------------------------------------


def test_explicit_target_selection_of_a_disabled_row_fails_closed():
    selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.api_submission,
        requested_target_id="claude.generic-omnigent",
        policy=_policy({_CLAUDE_GATE: "false"}),
    )
    assert selection.available is False
    assert selection.replacement_required is True
    assert selection.reason_code is RolloutReason.rollout_disabled


def test_rollback_removes_the_default_without_substituting_a_runtime():
    policy = _policy(
        {
            _CODEX_GATE: "true",
            RUNTIME_PROVIDER_ROLLBACK_ENV: "stop_all_new_omnigent_work",
        }
    )
    selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        workflow_settings=_settings(),
        policy=policy,
    )
    # The configured runtime id is reported with an exact unavailable reason;
    # it is never replaced with direct Codex or any other runtime.
    assert selection.runtime_id == "omnigent"
    assert selection.available is False
    assert selection.replacement_required is True
    assert selection.source is SelectionSource.configured_default


def test_rollback_can_restore_an_explicitly_supported_direct_default():
    policy = _policy(
        {
            _CODEX_GATE: "true",
            RUNTIME_PROVIDER_ROLLBACK_ENV: "restore_legacy_or_direct_default",
        }
    )
    catalog = resolve_runtime_target_catalog(policy=policy)
    by_target = {view.target_id: view for view in catalog}
    # The shared row remains selectable. Restore controls may promote retained
    # direct routes, but cannot reopen profile-bound new admission.
    assert by_target["codex.generic-omnigent"].rollout_state is (
        RolloutState.explicit_only
    )
    assert by_target["codex.legacy-profile-bound-omnigent"].rollout_state is (
        RolloutState.retired_for_new_work
    )
    assert (
        by_target["codex.legacy-profile-bound-omnigent"].explicit_selection_allowed
        is False
    )
    assert by_target["codex.legacy-profile-bound-omnigent"].default_eligible is False
    assert by_target["codex.direct"].rollout_state is (
        RolloutState.new_work_default
    )
    # With no harness authored, the configured Omnigent runtime resolves an
    # enabled shared row. It cannot select the retired profile-bound owner.
    selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        workflow_settings=_settings("omnigent"),
        policy=policy,
    )
    assert selection.runtime_id == "omnigent"
    assert selection.path_class is RuntimeProviderPathClass.generic_omnigent
    assert selection.source is SelectionSource.configured_default
    assert selection.available is True
    explicit_codex = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        requested_target_id="codex.generic-omnigent",
        policy=policy,
    )
    assert explicit_codex.target_id == "codex.generic-omnigent"
    assert explicit_codex.available is True
    # A deployment configured for direct Codex receives the restored direct row.
    direct_selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        workflow_settings=_settings("codex_cli"),
        policy=policy,
    )
    assert direct_selection.runtime_id == "codex_cli"
    assert direct_selection.target_id == "codex.direct"


def test_rollback_only_changes_new_admission_not_recorded_authority():
    policy = _policy(
        {
            _CODEX_GATE: "true",
            RUNTIME_PROVIDER_ROLLBACK_ENV: "stop_new_generic_codex_admission",
        }
    )
    # New work loses the promoted generic Codex target.
    new_work = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        requested_target_id="codex.generic-omnigent",
        policy=policy,
    )
    assert new_work.available is False
    assert new_work.reason_code is RolloutReason.rollout_disabled
    # An execution recorded against the legacy row keeps its recorded target;
    # rollback never rewrites it.
    recorded = resolve_runtime_target_selection(
        surface=AuthoringSurface.rerun,
        recorded_target_id="codex.legacy-profile-bound-omnigent",
        recorded_runtime_id="omnigent",
        policy=policy,
    )
    assert recorded.source is SelectionSource.recorded
    assert recorded.target_id == "codex.legacy-profile-bound-omnigent"


def test_unregistered_runtime_id_remains_authorable():
    selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.mcp_submission,
        requested_runtime="openclaw",
        policy=_policy(),
    )
    assert selection.runtime_id == "openclaw"
    assert selection.available is True
    assert selection.target_id is None


def test_short_runtime_aliases_normalize_to_canonical_ids():
    selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.api_submission,
        requested_runtime="codex",
        policy=_policy(),
    )
    assert selection.runtime_id == "codex_cli"
    assert selection.target_id == "codex.direct"
    assert selection.path_class is RuntimeProviderPathClass.direct_compatibility


# --- Dashboard projection ----------------------------------------------------


def test_catalog_payload_is_serializable_and_secret_free():
    payload = runtime_target_catalog_payload(policy=_policy({_CODEX_GATE: "true"}))
    assert payload["defaultRuntimeId"] == "omnigent"
    assert payload["policyVersion"].startswith("moonmind.omnigent-runtime-provider")
    target_ids = {item["targetId"] for item in payload["targets"]}
    assert "codex.generic-omnigent" in target_ids
    import json

    serialized = json.dumps(payload)
    for forbidden in ("token", "secret", "@sha256:", "/home/"):
        assert forbidden not in serialized

def test_explicit_deployment_default_configuration_is_not_silently_replaced():
    """An operator-configured runtime is an authored intention, not a guess."""

    policy = _policy({_CODEX_GATE: "true"})
    # `codex_cli` is a labeled compatibility path, so the rollout policy does
    # not recommend it — but an explicit deployment configuration still gets it.
    assert (
        resolve_default_runtime_id(
            workflow_settings=_settings("codex_cli"), policy=policy
        )
        == "codex_cli"
    )
    selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        workflow_settings=_settings("codex_cli"),
        policy=policy,
    )
    assert selection.runtime_id == "codex_cli"
    assert selection.target_id == "codex.direct"
    assert selection.source is SelectionSource.configured_default
    assert selection.available is True
    assert selection.path_class is RuntimeProviderPathClass.direct_compatibility


def test_configured_runtime_with_no_selectable_target_reports_the_promoted_one():
    """A configured runtime the policy fully disabled cannot stay the default."""

    policy = _policy(
        {
            _CODEX_GATE: "true",
            RUNTIME_PROVIDER_ROLLBACK_ENV: (
                "stop_new_generic_codex_admission,"
                "restore_legacy_or_direct_default"
            ),
        }
    )
    disabled_only = policy.model_copy(
        update={
            "rules": tuple(
                rule
                for rule in policy.rules
                if rule.target_id
                in {"codex.generic-omnigent", "codex.direct"}
            )
        }
    )
    # Every `omnigent` row is gone or disabled, so the promoted direct row is
    # reported instead of an unavailable configured runtime.
    assert (
        resolve_default_runtime_id(
            workflow_settings=_settings("omnigent"), policy=disabled_only
        )
        == "codex_cli"
    )


def test_configured_runtime_that_is_unregistered_stays_authorable():
    selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        workflow_settings=_settings("openclaw"),
        policy=_policy(),
    )
    assert selection.runtime_id == "openclaw"
    assert selection.available is True
    assert selection.target_id is None
    assert selection.reason_code is RolloutReason.combination_not_registered


# --- The production surfaces themselves (required work 4) --------------------


#: Every production module that owns an authoring surface named by the issue.
#: A module added here must resolve its default through the shared boundary.
_AUTHORING_SURFACE_MODULES = (
    "api_service.api.routers.executions",
    "api_service.api.routers.workflow_console_view_model",
    "api_service.services.recurring_workflows_service",
    "moonmind.workflows.executions.preset_expansion",
    "moonmind.workflows.temporal.worker_runtime",
)

#: Names that reconstruct a runtime default outside the shared boundary.
_FORBIDDEN_DEFAULT_SOURCES = frozenset(
    {"resolve_default_workflow_runtime", "DEFAULT_WORKFLOW_RUNTIME"}
)


def _default_reconstruction_lines(module_name: str) -> list[int]:
    """Return lines where one module builds its own runtime default."""

    import ast
    import importlib
    import pathlib

    module = importlib.import_module(module_name)
    tree = ast.parse(
        pathlib.Path(module.__file__).read_text(encoding="utf-8"), module.__file__
    )
    offenders: list[int] = []
    for node in ast.walk(tree):
        reads_configured_default = (
            isinstance(node, ast.Attribute)
            and node.attr == "default_runtime"
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "workflow"
        )
        imports_default_resolver = (
            isinstance(node, ast.Name) and node.id in _FORBIDDEN_DEFAULT_SOURCES
        )
        if reads_configured_default or imports_default_resolver:
            offenders.append(node.lineno)
    return sorted(offenders)


@pytest.mark.parametrize("module_name", _AUTHORING_SURFACE_MODULES)
def test_no_authoring_surface_reconstructs_its_own_default(module_name):
    """No surface reads the configured default outside the shared boundary.

    ``settings.workflow.default_runtime`` is an input *to*
    ``resolve_runtime_target_selection``; a surface that reads it directly
    silently disagrees with the rollout policy whenever a rollback control is
    active.
    """

    assert _default_reconstruction_lines(module_name) == []


@pytest.mark.asyncio
async def test_active_rollback_reaches_every_production_submission_surface(
    monkeypatch,
):
    """One rollback control moves every surface's default at the same time.

    The deployment authors a policy whose only Omnigent row is blocked and whose
    direct compatibility row is restorable, then activates both controls. A
    surface that reconstructed its default from the configured
    ``default_runtime`` would still answer ``omnigent`` here.
    """

    import json
    import os
    from pathlib import Path
    from types import SimpleNamespace
    from uuid import uuid4

    from api_service.api.routers.executions import (
        _expand_goal_preset_for_workflow_submission,
    )
    from api_service.api.routers.workflow_console_view_model import (
        build_runtime_config,
    )
    from moonmind.config.settings import settings as app_settings
    from moonmind.omnigent.runtime_provider_rollout import (
        RUNTIME_PROVIDER_ROLLOUT_ENV,
    )
    from moonmind.workflows.executions.preset_goal_scheduler import (
        GoalPresetSchedule,
    )
    from moonmind.workflows.temporal.worker_runtime import _normalize_runtime_mode

    monkeypatch.setenv(
        RUNTIME_PROVIDER_ROLLOUT_ENV,
        json.dumps(
            {
                "generation": 3,
                "rules": [
                    {
                        "targetId": "codex.generic-omnigent",
                        "label": "Codex via generic Omnigent",
                        "selector": {
                            "harness_id": "codex-native",
                            "execution_realizer_ref": "generic-omnigent-host@1",
                            "path_class": "generic_omnigent",
                        },
                        "state": "new_work_default",
                        "generation": 1,
                    },
                    {
                        "targetId": "codex.direct",
                        "label": "Direct Codex compatibility",
                        "selector": {
                            "provider_runtime_id": "codex_cli",
                            "path_class": "direct_compatibility",
                        },
                        "state": "direct_compatibility_only",
                        "generation": 1,
                        "legacyDefaultRestorable": True,
                    },
                ],
            }
        ),
    )
    monkeypatch.setenv(
        RUNTIME_PROVIDER_ROLLBACK_ENV,
        "stop_new_generic_codex_admission,restore_legacy_or_direct_default",
    )
    monkeypatch.delenv("MOONMIND_WORKER_RUNTIME", raising=False)
    monkeypatch.setattr(app_settings.workflow, "default_runtime", "omnigent")

    expected = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        workflow_settings=app_settings.workflow,
    ).runtime_id
    # The rollback restored the direct compatibility default, so the configured
    # runtime is no longer the answer and this assertion cannot be vacuous.
    assert expected == "codex_cli"
    assert app_settings.workflow.default_runtime == "omnigent"

    captured: dict[str, object] = {}

    class _CapturingCatalog:
        def __init__(self, session):
            self.session = session

        async def expand_template(self, **kwargs):
            captured.update(kwargs)
            return {
                "steps": [
                    {"id": "step-1", "title": "Run", "instructions": "Run"}
                ],
                "appliedTemplate": {
                    "slug": kwargs["slug"],
                    "inputs": kwargs["inputs"],
                    "stepIds": ["step-1"],
                    "appliedAt": "2026-09-04T00:00:00+00:00",
                },
            }

        async def sync_seed_templates(self, seed_dir: Path) -> None:
            raise AssertionError("seed sync should not be needed")

    monkeypatch.setattr(
        "api_service.api.routers.executions.schedule_preset_from_goal",
        lambda goal: GoalPresetSchedule(
            goal=goal,
            slug="goal-preset",
            inputs={},
            reason="test",
            issue_key=None,
        ),
    )
    monkeypatch.setattr(
        "api_service.services.presets.catalog.PresetCatalogService",
        _CapturingCatalog,
    )

    await _expand_goal_preset_for_workflow_submission(
        task_payload={"goal": "Expand one goal preset"},
        request_payload={"repository": "MoonLadderStudios/MoonMind"},
        session=object(),
        user=SimpleNamespace(id=uuid4(), is_superuser=False),
    )

    assert captured["context"]["targetRuntime"] == expected
    assert _normalize_runtime_mode(None) == expected
    dashboard_config = build_runtime_config("/workflows/new")
    assert dashboard_config["system"]["defaultRuntime"] == expected
    assert os.environ.get("MOONMIND_WORKER_RUNTIME") is None


@pytest.mark.parametrize("runtime_id", ["codex_cloud", "jules", "jules_api"])
def test_removed_runtime_policy_cannot_advertise_a_retired_target(runtime_id):
    """A saved direct policy is not a Codex Cloud or Jules reactivation hook."""
    policy = _policy({_CODEX_GATE: "true"})
    direct = next(
        rule
        for rule in policy.rules
        if rule.path_class is RuntimeProviderPathClass.direct_compatibility
    )
    old_rule = direct.model_copy(
        update={
            "target_id": f"old-{runtime_id}",
            "selector": {**direct.selector, "provider_runtime_id": runtime_id},
        }
    )
    stale = policy.model_copy(update={"rules": (*policy.rules, old_rule)})
    assert runtime_id not in {
        row.runtime_id for row in resolve_runtime_target_catalog(policy=stale)
    }
    rejected = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        requested_runtime=runtime_id,
        requested_target_id="codex.generic-omnigent",
        policy=stale,
    )
    assert rejected.runtime_id == runtime_id
    assert rejected.available is False
    assert rejected.replacement_required is True


@pytest.mark.parametrize("runtime_id", ["openclaw"])
def test_cloud_removal_preserves_retained_external_policy_targets(runtime_id):
    """#4644: product contract enums do not retire other registered integrations."""
    policy = _policy()
    direct = next(
        rule
        for rule in policy.rules
        if rule.path_class is RuntimeProviderPathClass.direct_compatibility
    )
    retained = direct.model_copy(
        update={
            "target_id": f"retained-{runtime_id}",
            "selector": {**direct.selector, "provider_runtime_id": runtime_id},
        }
    )
    updated = policy.model_copy(update={"rules": (*policy.rules, retained)})
    assert runtime_id in {
        row.runtime_id for row in resolve_runtime_target_catalog(policy=updated)
    }
    selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        requested_runtime=runtime_id,
        policy=updated,
    )
    assert selection.runtime_id == runtime_id
    assert selection.available


@pytest.mark.parametrize("runtime", ["codex_cli", "claude_code"])
def test_exact_profile_translation_keeps_authored_provenance(runtime):
    selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        requested_runtime=runtime,
        profile_runtime="omnigent",
        policy=_policy(),
    )
    assert selection.runtime_id == "omnigent"
    assert selection.source is SelectionSource.authored
    assert selection.path_class is RuntimeProviderPathClass.generic_omnigent
    assert selection.available is True


def test_profile_harness_narrows_shared_selection_and_explicit_targets():
    selected = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        requested_runtime="claude_code",
        profile_runtime="omnigent",
        profile_harness_id="claude-native",
        policy=_policy(),
    )
    assert selected.target_id == "claude.generic-omnigent"
    assert selected.runtime_id == "omnigent"
    foreign = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        requested_target_id="codex.generic-omnigent",
        profile_runtime="omnigent",
        profile_harness_id="claude-native",
        policy=_policy(),
    )
    assert not foreign.available
    recorded = resolve_runtime_target_selection(
        surface=AuthoringSurface.rerun,
        recorded_target_id="codex.direct",
        recorded_runtime_id="codex_cli",
        profile_harness_id="claude-native",
        policy=_policy(),
    )
    assert recorded.runtime_id == "codex_cli"
    assert recorded.source is SelectionSource.recorded


@pytest.mark.parametrize("stopped", [False, True])
def test_profile_harness_keeps_the_direct_targets_policy(stopped):
    policy = _policy()
    if stopped:
        policy = policy.model_copy(
            update={
                "rules": tuple(
                    (
                        rule.model_copy(
                            update={"state": RolloutState.retired_for_new_work}
                        )
                        if rule.target_id == "codex.direct"
                        else rule
                    )
                    for rule in policy.rules
                )
            }
        )
    selection = resolve_runtime_target_selection(
        surface=AuthoringSurface.workflow_create,
        requested_runtime="codex_cli",
        profile_runtime="codex_cli",
        profile_harness_id="codex-native",
        policy=policy,
    )
    assert selection.target_id == "codex.direct"
    assert selection.available is (not stopped)
