"""Code-owned register of retained legacy Omnigent paths.

Source issues: MoonLadderStudios/MoonMind#3712, MoonLadderStudios/MoonMind#3835,
MoonLadderStudios/MoonMind#3932, MoonLadderStudios/MoonMind#5526.

Each row names a retained legacy surface (a runtime strategy, a non-generic
realizer, a provider-specific startup script or Compose service, a legacy image
variable, the embedded transport) or a component that owns an
enforced-boundary exemption, together with the source that still creates work
through it, the actual consumer it still serves, and the observable condition
under which it can be deleted. The register decides nothing at runtime: new
work is stopped by ``MOONMIND_OMNIGENT_RUNTIME_PROVIDER_ROLLBACK``
(:mod:`moonmind.omnigent.runtime_provider_rollout`) and the direct lane by
``MOONMIND_CODEX_DIRECT_RETIRED_AT``
(:mod:`moonmind.omnigent.codex_cutover_drain`).

CI uses the guard helpers here to

* fail when the repository grows a legacy surface no row names, so a new
  duplicate path has to state its consumer and removal condition; and
* fail when a row names a surface that is gone, so deleting a legacy component
  deletes its row in the same change instead of leaving a stale entry.

Removing a component is ordinary engineering: delete the code, its row, and the
tests that only existed for it, and keep the behavior tests of the surviving
owner (#3932). There is no removal stage, criterion ledger, or drain census.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator

from moonmind.omnigent.retirement_surfaces import (
    discover_legacy_surfaces,
    parse_surface_ref,
    surface_exists,
)


class RetirementGuardError(RuntimeError):
    """Raised when a retirement guard invariant is violated."""


class LegacyPathRecord(BaseModel):
    """One retained legacy path, who still uses it, and when it can go."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    path_id: str = Field(alias="pathId")
    owner: str
    description: str
    surfaces: tuple[str, ...] = Field(alias="surfaces", min_length=1)
    # The concrete code path that can still create new records or admit new work
    # through this component.
    new_admission_source: str = Field(alias="newAdmissionSource")
    # Who still depends on the path: the supported journeys, explicit choices,
    # and retained histories or records it serves. An unknown installed state
    # is not evidence that no consumer remains.
    consumer: str
    # The observable state that permits deleting the path together with this
    # row. It names what must migrate or drain, not a date or phase.
    removal_condition: str = Field(alias="removalCondition")
    # The shared Omnigent lifecycle operation that would serve the consumer,
    # and the concrete outcome that operation still lacks. Keeping a path live
    # needs a named gap, not age.
    shared_operation: str = Field(alias="sharedOperation")
    missing_outcome: str = Field(alias="missingOutcome")

    @model_validator(mode="after")
    def _validate(self) -> "LegacyPathRecord":
        for ref in self.surfaces:
            parse_surface_ref(ref)
        if len(set(self.surfaces)) != len(self.surfaces):
            raise ValueError(f"{self.path_id}: duplicate surface refs")
        for name, value in (
            ("new-admission source", self.new_admission_source),
            ("consumer", self.consumer),
            ("removal condition", self.removal_condition),
            ("shared operation", self.shared_operation),
            ("missing outcome", self.missing_outcome),
        ):
            if not value.strip():
                raise ValueError(f"{self.path_id}: row must name its {name}")
        return self


# The code-owned register. A row exists only while a new-admission boundary can
# select its surfaces or an architecture exemption names it; a surface is a
# ``python:module:symbol``, runtime strategy, realizer identity, startup
# script, Compose service/profile, or image variable.
RETIREMENT_INVENTORY: tuple[LegacyPathRecord, ...] = (
    LegacyPathRecord(
        pathId="omnigent.legacy.direct_codex_launch",
        owner="omnigent-runtime-plane",
        description=(
            "Direct Codex managed launch strategy: the runtime the workflow "
            "launcher selects for the ``codex_cli`` runtime id."
        ),
        surfaces=(
            "python:moonmind.workflows.temporal.runtime.strategies.codex_cli:"
            "CodexCliStrategy",
            "runtime-strategy:codex_cli",
        ),
        newAdmissionSource=(
            "moonmind.workflows.temporal.runtime.strategies:RUNTIME_STRATEGIES"
        ),
        consumer=(
            "Untranslated serialized ``codex_cli`` plans and native extensions/direct targets, "
            "native choices with retained context/workspaces or unsupported tier options, "
            "and Codex key Profiles the provider config cannot "
            "carry, which ``profile_route_runtime`` routes here; their "
            "queued starts, retries and recovery, "
            "workflow-scoped Codex AgentSession turns, and recorded "
            "direct-run histories that replay these activities."
        ),
        removalCondition=(
            "New ``codex_cli`` admission is closed "
            "(``MOONMIND_CODEX_DIRECT_RETIRED_AT``), "
            "explicit selections translate to the shared Omnigent "
            "lifecycle, and no open history can schedule or retry a direct "
            "Codex launch."
        ),
        sharedOperation=(
            "``codex-native`` through ``generic-omnigent-host@1``, "
            "already the unset default."
        ),
        missingOutcome=(
            "OAuth Profiles with protected or untranslated per-run environment, file or HOME settings; "
            "Codex key Profiles the Omnigent provider config cannot carry "
            "exactly: files outside the declared private Codex HOME, uncarried tool/launch settings, authentication "
            "outside the selected key SecretRef, or endpoints the existing "
            "egress policy does not admit. Declared single-provider Responses "
            "configuration, including the rendered managed MiniMax recipe, "
            "uses ``omnigent-provider-config@1`` and its private Codex config, "
            "including developer instructions, project-document discovery and history preferences. "
            "Serialized inputs without original admitted snapshots, native contexts/workspaces beyond unpinned canonical GitHub repository handoffs and tier "
            "parameters still need equivalent shared-plan handoffs. Pool accounts bind "
            "their selected plan to the existing fenced grant; Codex same-epoch successors "
            "carry selected account, context and verified workspace through the parent. "
            "Fresh fixed and implicit accounts use the same dispatch handoff; "
            "queued older parents without it retain native dispatch. Fixed step accounts "
            "already have their own plans; the root cannot authorize another account. "
        ),
    ),
    LegacyPathRecord(
        pathId="omnigent.legacy.direct_claude_launch",
        owner="omnigent-runtime-plane",
        description=(
            "Direct Claude Code managed launch strategy and session ownership "
            "for the ``claude_code`` runtime id."
        ),
        surfaces=(
            "python:moonmind.workflows.temporal.runtime.strategies.claude_code:"
            "ClaudeCodeStrategy",
            "runtime-strategy:claude_code",
        ),
        newAdmissionSource=(
            "moonmind.workflows.temporal.runtime.strategies:RUNTIME_STRATEGIES"
        ),
        consumer=(
            "Untranslated serialized ``claude_code`` plans and native extensions/direct targets "
            "and native contexts/workspaces or unsupported tier options; Claude "
            "Provider Profiles no Omnigent configuration accepts (key "
            "Profiles whose launch environment the provider config cannot "
            "carry, and every Claude Profile while generic Claude is "
            "unqualified), which ``profile_route_runtime`` routes here; "
            "their queued starts, retries and recovery; and recorded "
            "direct-run histories that replay these activities."
        ),
        removalCondition=(
            "Nothing admits new ``claude_code`` work, "
            "explicit selections translate to the shared Omnigent "
            "lifecycle, and no open history can schedule or retry a direct "
            "Claude launch."
        ),
        sharedOperation=(
            "``claude-native`` through ``generic-omnigent-host@1``, "
            "already the unset default."
        ),
        missingOutcome=(
            "OAuth Profiles with per-run environment outside the supported "
            "nonsecret tuning and safe shell values, file or HOME settings; Claude key Profiles "
            "with file templates, HOME overrides, "
            "uncarried environment settings or endpoints outside the installed "
            "egress policy. Exact API-key Profiles and declared MiniMax "
            "environment bundles run through ``omnigent-provider-config@1`` "
            "with their endpoint, model pins and non-secret launch tuning. "
            "Native Claude command rendering "
            "already uses the shared renderer through the admitted harness. "
            "Serialized inputs without original admitted snapshots, native contexts/workspaces beyond unpinned canonical GitHub repository handoffs and tier parameters "
            "still need an equivalent immutable shared-plan handoff. Fresh fixed, "
            "implicit and pool accounts bind their selected plan to the existing fenced grant."
        ),
    ),
    LegacyPathRecord(
        pathId="omnigent.legacy.managed_runtime_launcher",
        owner="omnigent-runtime-plane",
        description=(
            "Direct managed-runtime launcher that owns process launch, "
            "environment, credential, workspace and cleanup for the direct "
            "runtime strategies, separately from the shared host lifecycle."
        ),
        surfaces=(
            "python:moonmind.workflows.temporal.runtime.launcher:"
            "ManagedRuntimeLauncher",
        ),
        newAdmissionSource=(
            "moonmind.workflows.temporal.runtime.strategies:RUNTIME_STRATEGIES"
        ),
        consumer=(
            "New, queued and recovered ``codex_cli`` and ``claude_code`` "
            "managed runs, wired by "
            "``moonmind.workflows.temporal.worker_runtime``."
        ),
        removalCondition=(
            "Both direct launch rows are deleted. The Codex and Claude CLIs "
            "and Node leave the application image in the same change."
        ),
        sharedOperation=(
            "The generic host launcher, workspace, credential "
            "materializers and janitor under "
            "``moonmind.omnigent.host_services``."
        ),
        missingOutcome=(
            "Every outcome the two direct launch rows still name; the "
            "launcher has no consumer of its own."
        ),
    ),
    LegacyPathRecord(
        pathId="omnigent.legacy.direct_agent_session",
        owner="omnigent-runtime-plane",
        description=(
            "Direct workflow-scoped Codex AgentSession: the "
            "``MoonMind.AgentSession`` child, its app-server session runtime, "
            "and the Docker session controller."
        ),
        surfaces=(
            "python:moonmind.workflows.temporal.workflows.agent_session:"
            "MoonMindAgentSessionWorkflow",
            "python:moonmind.workflows.temporal.runtime.codex_session_runtime:"
            "CodexManagedSessionRuntime",
            "python:moonmind.workflows.temporal.runtime."
            "managed_session_controller:DockerCodexManagedSessionController",
        ),
        newAdmissionSource=(
            "moonmind.workflows.temporal.workflows.run:"
            "MoonMindRunWorkflow._maybe_bind_workflow_scoped_session"
        ),
        consumer=(
            "Managed ``codex_cli`` runs that bind a workflow-scoped session: "
            "session reuse and clearing between steps, bound native "
            "interaction, steering, interrupt and recovery of the session "
            "container, and recorded histories that replay the child "
            "workflow and its patches."
        ),
        removalCondition=(
            "The direct Codex launch row is deleted and no open history "
            "starts, signals or replays a ``MoonMind.AgentSession`` child."
        ),
        sharedOperation=(
            "Bridge sessions with ``sendMessage``, ``interruptTurn``, "
            "steering and attested host resume."
        ),
        missingOutcome=(
            "Direct admission for configurations outside the exact shared "
            "translation and retained AgentSession histories still invoke "
            "this child. Ported Profiles use shared same-epoch native context "
            "continuation with attempt-scoped session/resource authority; "
            "a literal provider-session identity is not shared across attempts."
        ),
    ),
    LegacyPathRecord(
        pathId="omnigent.legacy.host_image_variable_alias",
        owner="omnigent-deployment",
        description=(
            "Legacy generic host image variables honored as a bounded alias when "
            "the canonical shared-image variable is unset."
        ),
        surfaces=(
            "python:moonmind.omnigent.harness_platform.shared_host_image:"
            "LEGACY_HOST_IMAGE_ENV",
            "env:OMNIGENT_HOST_IMAGE_REF",
        ),
        newAdmissionSource=(
            "moonmind.omnigent.harness_platform.shared_host_image:"
            "resolve_shared_host_image_ref"
        ),
        consumer=(
            "Existing deployment configuration that still pins a host image "
            "through the pre-shared-image variables (.env-template no longer "
            "sets them), and the release controller "
            "(``moonmind.workflows.skills.omnigent_release``), which still "
            "records a ``codex`` host image and renders it as "
            "``OMNIGENT_HOST_IMAGE_REF``."
        ),
        removalCondition=(
            "The release controller no longer records a ``codex`` host image. "
            "Then remove ``LEGACY_HOST_IMAGE_ENV``, the nested "
            "``OMNIGENT_HOST_IMAGE_REF`` fallbacks, their "
            "obsolete-configuration rows and this row."
        ),
        sharedOperation=("The canonical shared-image variable."),
        missingOutcome=(
            "A release record without the ``codex`` host image. Deployments "
            "still supplying the old variables keep their pinned image, with "
            "a startup warning, until the alias is removed."
        ),
    ),
    LegacyPathRecord(
        pathId="omnigent.legacy.opencode_host_image_alias",
        owner="omnigent-deployment",
        description=(
            "Deprecated OpenCode-specific image variable; defaults to the "
            "shared image."
        ),
        surfaces=(
            "python:moonmind.omnigent.harness_platform.host_classes:"
            "OMNIGENT_OPENCODE_HOST_IMAGE_ENV",
            "env:OMNIGENT_OPENCODE_HOST_IMAGE_REF",
        ),
        newAdmissionSource=(
            "moonmind.omnigent.harness_platform.host_classes:"
            "get_opencode_host_image_ref"
        ),
        consumer=(
            "Deployments that still pin the OpenCode host through this "
            "variable: bootstrap judges the pin, and OpenCode credential "
            "validation runs in it. No Host Class launches it; "
            "``opencode-native`` runs ``omnigent-opencode@2`` on the shared "
            "image."
        ),
        removalCondition=(
            "The variable completes its obsolete-configuration deprecation "
            "window and OpenCode credential validation reads the shared image."
        ),
        sharedOperation="``OMNIGENT_SHARED_HOST_IMAGE_REF``.",
        missingOutcome=(
            "Nothing functional; deployments still supplying the variable keep "
            "their pinned image until the deprecation window ends."
        ),
    ),
    LegacyPathRecord(
        pathId="omnigent.legacy.pi_host_image_alias",
        owner="omnigent-deployment",
        description="Per-provider Pi host image variable predating the shared image.",
        surfaces=(
            "python:moonmind.omnigent.harness_platform.host_classes:"
            "OMNIGENT_PI_HOST_IMAGE_ENV",
            "env:OMNIGENT_PI_HOST_IMAGE_REF",
        ),
        newAdmissionSource=(
            "moonmind.omnigent.harness_platform.host_classes:get_pi_host_image_ref"
        ),
        consumer=(
            "``pi-native`` execution, whose ``omnigent-pi@1`` Host Class "
            "still resolves this variable."
        ),
        removalCondition="Pi runs from the shared host image through a runtime pack.",
        sharedOperation=("A runtime pack on the shared host image."),
        missingOutcome=(
            "A Pi runtime pack; ``omnigent-pi@1`` has only its " "per-provider image."
        ),
    ),
    LegacyPathRecord(
        pathId="omnigent.legacy.native_ui_compat",
        owner="omnigent-control-plane",
        description="Legacy native chat / Workflow Detail compatibility projection.",
        surfaces=("python:moonmind.omnigent.native_ui_compat:classify_native_ui_http",),
        newAdmissionSource=(
            "api_service.api.routers.omnigent_bridge:_bridge_event_payload"
        ),
        consumer=(
            "Native chat and Workflow Detail projections of recorded bridge "
            "events, including retained direct and embedded sessions."
        ),
        removalCondition=(
            "Workflow Detail and native chat read only the generic bridge "
            "event projection and no retained session needs the "
            "compatibility classifier."
        ),
        sharedOperation=("The generic bridge event projection."),
        missingOutcome=(
            "A projection for retained direct and embedded sessions whose"
            " recorded events only this classifier reads."
        ),
    ),
)


class ArchitectureBoundaryException(BaseModel):
    """One bounded, documented exemption from an enforced module boundary.

    Source issue: MoonLadderStudios/MoonMind#3711 (required work 6). An
    exemption is only acceptable while a named legacy path in
    :data:`RETIREMENT_INVENTORY` still owns the coupled behavior, so every
    exception names the ``pathId`` of the row it shelters; the exemption is
    deleted together with that row's code.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    exception_id: str = Field(alias="exceptionId")
    module: str
    rule: str
    reason: str
    retirement_path_id: str = Field(alias="retirementPathId")


# The complete set of enforced-boundary exemptions. Adding one requires naming
# the legacy path it shelters; the architecture contract fails when an exemption
# has no owning retirement path.
ARCHITECTURE_BOUNDARY_EXCEPTIONS: tuple[ArchitectureBoundaryException, ...] = (
    ArchitectureBoundaryException(
        exceptionId="omnigent.exception.catalog_router_materializer_descriptor",
        module="api_service/api/routers/omnigent_catalog.py",
        rule="router_has_no_credential_or_host_lifecycle_import",
        reason=(
            "Generic execution-target readiness is still projected inside the "
            "route handler and reads the credential materializer descriptor "
            "registry for a provider's materializer ref. The lookup is a pure "
            "name resolution and performs no materialization side effect."
        ),
        retirementPathId="omnigent.legacy.native_ui_compat",
    ),
)


def assert_architecture_exceptions_are_owned(
    exceptions: tuple[ArchitectureBoundaryException, ...] = (
        ARCHITECTURE_BOUNDARY_EXCEPTIONS
    ),
    inventory: tuple[LegacyPathRecord, ...] = RETIREMENT_INVENTORY,
) -> None:
    """Every boundary exemption must name a real legacy path and be bounded."""

    known = {path.path_id for path in inventory}
    seen: set[str] = set()
    for exception in exceptions:
        if exception.exception_id in seen:
            raise RetirementGuardError(
                f"duplicate architecture exception {exception.exception_id!r}"
            )
        seen.add(exception.exception_id)
        if exception.retirement_path_id not in known:
            raise RetirementGuardError(
                f"architecture exception {exception.exception_id!r} names "
                f"unknown retirement path {exception.retirement_path_id!r}"
            )
        if not str(exception.reason or "").strip():
            raise RetirementGuardError(
                f"architecture exception {exception.exception_id!r} has no "
                "documented reason"
            )


_INVENTORY_BY_ID: dict[str, LegacyPathRecord] = {
    path.path_id: path for path in RETIREMENT_INVENTORY
}


def get_retirement_record(
    path_id: str, *, inventory: tuple[LegacyPathRecord, ...] | None = None
) -> LegacyPathRecord:
    """Return the inventory row for ``path_id``; an unknown id fails closed."""

    if inventory is None:
        record = _INVENTORY_BY_ID.get(path_id)
    else:
        record = next((p for p in inventory if p.path_id == path_id), None)
    if record is None:
        raise RetirementGuardError(f"unknown retirement path {path_id!r}")
    return record


def assert_inventory_is_complete(
    inventory: tuple[LegacyPathRecord, ...] = RETIREMENT_INVENTORY,
    *,
    discovered: frozenset[str] | None = None,
) -> None:
    """The register must match the repository.

    * Every discovered legacy surface maps to exactly one row, so registering a
      new non-generic realizer, direct managed runtime strategy,
      provider-specific host script, duplicate Compose service/profile, or
      legacy image variable cannot appear without a named consumer.
    * Every row surface still exists, so deleting a legacy component deletes
      its row in the same change rather than leaving a stale entry.
    """

    surfaces = (
        discover_legacy_surfaces() if discovered is None else frozenset(discovered)
    )
    owners: dict[str, list[str]] = {}
    seen: set[str] = set()
    for path in inventory:
        if path.path_id in seen:
            raise RetirementGuardError(f"duplicate retirement row {path.path_id!r}")
        seen.add(path.path_id)
        for ref in path.surfaces:
            owners.setdefault(ref, []).append(path.path_id)

    duplicated = {ref: ids for ref, ids in owners.items() if len(ids) > 1}
    if duplicated:
        raise RetirementGuardError(
            "retirement surfaces claimed by more than one row: "
            f"{ {ref: sorted(ids) for ref, ids in sorted(duplicated.items())} }"
        )

    unclassified = sorted(surfaces - set(owners))
    if unclassified:
        raise RetirementGuardError(
            "legacy surfaces have no retirement row (add each to "
            f"RETIREMENT_INVENTORY with its consumer): {unclassified}"
        )

    stale = sorted(
        f"{ids[0]}: {ref}" for ref, ids in owners.items() if not surface_exists(ref)
    )
    if stale:
        raise RetirementGuardError(
            "retirement rows name surfaces that no longer exist; delete the row "
            f"(or the stale surface) together with the removed code: {stale}"
        )


__all__ = [
    "ARCHITECTURE_BOUNDARY_EXCEPTIONS",
    "ArchitectureBoundaryException",
    "LegacyPathRecord",
    "RETIREMENT_INVENTORY",
    "RetirementGuardError",
    "assert_architecture_exceptions_are_owned",
    "assert_inventory_is_complete",
    "get_retirement_record",
]
