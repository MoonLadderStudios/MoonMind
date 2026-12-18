#!/usr/bin/env python3
"""Select backend and frontend CI test suites from changed paths.

The selector is intentionally conservative: empty input, CI/test/dependency
changes, main branch pushes, scheduled runs, and manual dispatches all select
the full backend path.

MoonLadderStudios/MoonMind#3950 R6 infra-boundary ownership: the hermetic
unit suites selected here (SQLite/in-memory/mocked lanes, e.g.
tests/unit/omnigent/test_concurrency_qualification.py and
tests/unit/omnigent/test_shared_host_conformance.py) are NOT evidence of the
PostgreSQL/Temporal/Docker infrastructure boundaries. Those boundaries are
owned by MoonLadderStudios/MoonMind#3885 (docs/Omnigent/ConcurrencyQualification.md,
.github/workflows/omnigent-concurrency-qualification.yml with its exact-Docker
executor tests/integration/omnigent/test_exact_docker_n_way_concurrency.py and
protected-live tests/provider/omnigent/test_omnigent_concurrency.py) and
MoonLadderStudios/MoonMind#3832 (docs/Omnigent/SharedHostImage.md,
moonmind/omnigent/harness_platform/shared_host_conformance.py, qualified on a
real host through the protected-live runners). Qualified run artifact refs for
those programs must be recorded separately from hermetic unit evidence; no such
qualified run is executed from this selector.
"""

from __future__ import annotations

import ast
import functools
import json
import os
import sys
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Iterable

OUTPUT_KEYS = (
    "unit_fast",
    "unit_slow",
    "api_component",
    "temporal_boundary",
    "integration_ci",
    "integration_hermetic",
    "integration_fresh_journey",
    "integration_upgrade_journey",
    "integration_controller_journey",
    "ownership_full",
    "reliability_journey",
    "exact_artifact",
    "host_recovery",
    "omnigent_conformance",
    "full_backend",
    "frontend_static",
    "frontend_browser_chromium",
    "frontend_browser_firefox",
    "full_frontend",
)

# Stable row order is part of the emitted Actions matrix contract.
INTEGRATION_LANES = (
    "hermetic",
    "fresh-journey",
    "upgrade-journey",
    "controller-journey",
)
JOURNEY_LANES = INTEGRATION_LANES[1:]
INTEGRATION_LANE_EXACT = {
    "tests/integration/host_update/test_journal_transition.py": ("controller-journey",),
    "tests/integration/host_update/journal_transition_actor.py": (
        "controller-journey",
    ),
    "tools/first_run_journey_3938.sh": JOURNEY_LANES,
    "tools/ci/release_journeys.py": JOURNEY_LANES,
    "tools/single_user_journey_checks.py": JOURNEY_LANES,
    "tools/single_user_journey_browser.mjs": JOURNEY_LANES,
    "tools/single_user_journey_provider.py": ("fresh-journey", "upgrade-journey"),
    "tools/host_network_reach.py": ("fresh-journey",),
    "tools/single_user_journey_cutover.py": ("upgrade-journey",),
    # The two-owner rehearsal runs after the account-era upgrade, in its lane.
    "tools/two_owner_journey_api.py": ("upgrade-journey",),
    "tools/two_owner_journey_launches.py": ("upgrade-journey",),
    # Assessment admission across API, MCP, CLI, and security.assess: the
    # scoped-capability journeys in tests/integration/security/ are hermetic.
    "api_service/services/container_jobs.py": ("hermetic",),
    "api_service/api/routers/container_jobs.py": ("hermetic",),
    "api_service/api/routers/mcp_tools.py": ("hermetic",),
    "moonmind/container_job_cli.py": ("hermetic",),
    "moonmind/mcp/container_job_tool_registry.py": ("hermetic",),
    "moonmind/workflows/skills/security_assessment.py": ("hermetic",),
}
OWNERSHIP_FULL_EXACT = {
    "tools/verify_test_shard_ownership.py",
    "tools/ci/hermetic_shards.py",
    "tests/.hermetic-test-durations.json",
    "tools/ci/write_backend_matrix_summary.py",
}

# Both modules and their imported helpers are exercised by integration_ci.
# In particular native_default_admission imports bound-native-chat helpers;
# selecting the complete hermetic owner preserves that reverse edge. New,
# missing and shared fixture inputs never inherit this test-only exception.
AUDITED_HERMETIC_TEST_PATHS = {
    "tests/integration/omnigent/test_generic_bound_native_chat.py",
    "tests/integration/omnigent/test_native_default_admission.py",
}
REPO_ROOT = Path(__file__).resolve().parents[1]


def _audited_hermetic_test(path: str) -> bool:
    return path in AUDITED_HERMETIC_TEST_PATHS and (REPO_ROOT / path).is_file()


FRONTEND_STATIC_EXACT = {
    "package.json",
    "package-lock.json",
    "postcss.config.cjs",
    "tailwind.config.cjs",
    "tools/test_unit.sh",
    "tools/run_repo_python.sh",
    "tools/verify_vite_manifest.py",
    "tools/export_openapi.py",
    "tools/generate_openapi_types.py",
}
FRONTEND_STATIC_PREFIXES = ("frontend/", "api_service/templates/")
FRONTEND_CHROMIUM_PREFIXES = ("frontend/src/", "api_service/templates/")
FRONTEND_FIREFOX_EXACT = {
    "package.json",
    "package-lock.json",
    "frontend/vitest.browser.config.ts",
}
FRONTEND_FIREFOX_PREFIXES = ("frontend/src/browser/", "frontend/src/styles/")
FORCE_FULL_EXACT = {
    "pyproject.toml",
    "uv.lock",
    "poetry.lock",
    "tools/test_unit.sh",
    "tools/test_unit_docker.sh",
    "tools/test_integration.sh",
    # The host updater installs and submits through the standalone controller;
    # its handoff is qualified across the full suite, including the journeys.
    "tools/update-moonmind.sh",
    ".agents/skills/update-moonmind/scripts/run-update-moonmind.sh",
    ".agents/skills/update-moonmind/scripts/update_release.py",
    "tools/select_test_suites.py",
    "tools/ci/slow-test-paths.txt",
    "tools/ci/source_verification.py",
    "tools/ci/test_runtime_inputs.py",
    "tests/conftest.py",
    "tests/unit/conftest.py",
}

FORCE_FULL_PREFIXES = (".github/workflows/",)

API_COMPONENT_EXACT = {
    "tools/export_openapi.py",
    "tools/generate_openapi_types.py",
    "frontend/src/generated/openapi.ts",
}

# Routers, services and the database layer reach component tests through the
# mounted application.
API_COMPONENT_PREFIXES = (
    "api_service/api/",
    "api_service/db/",
    "api_service/services/",
)

TEMPORAL_BOUNDARY_EXACT = {
    # The namespace bootstrap script is the Search Attribute registration
    # authority the generator cites; registry edits must re-run the drift and
    # composition checks.
    "services/temporal/scripts/bootstrap-namespace.sh",
    # MoonLadderStudios/MoonMind#3964: the step-execution contract vocabulary
    # guard (tests/unit/workflows/temporal/test_step_execution_contract_names.py)
    # reads these paths; changes there must re-run the temporal-boundary shard
    # that owns the guard.
    "moonmind/schemas/step_execution_models.py",
    "moonmind/schemas/agent_runtime_models.py",
    "moonmind/workflows/executions/execution_contract.py",
}

# Workflows, activities, adapters and their payload schemas reach the
# Temporal tests through worker registration rather than a direct import.
TEMPORAL_BOUNDARY_PREFIXES = (
    "moonmind/workflows/adapters/",
    "moonmind/workflows/temporal/",
)

TEMPORAL_BOUNDARY_GLOBS = (
    "moonmind/schemas/*workflow*",
    "moonmind/schemas/*temporal*",
)

INTEGRATION_CI_EXACT = {
    "api_service/core/sync.py",
    "docker-compose.test.yaml",
    # Deployment topology determines operator access and startup readiness.
    # A Compose change must run the integration foundation, not only the
    # exact-artifact gate.
    "docker-compose.yaml",
    "api_service/Dockerfile",
    ".env-template",
    "tools/test_integration.sh",
    "pyproject.toml",
    "uv.lock",
    # Operator admission, worker authority, route mounting, and configuration
    # are integration
    # qualification boundaries. A change to any of these files must run the
    # hermetic integration_ci suite so a touched boundary cannot silently
    # skip its required tests.
    "api_service/auth_providers.py",
    "api_service/main.py",
    "moonmind/config/settings.py",
    # MoonLadderStudios/MoonMind#4128 (rw-8): frontend transport is part of
    # the same qualification boundary. The generated OpenAPI client and the
    # tooling that produces it carry session/credential transport; a change
    # here must run integration_ci so a transport regression cannot skip
    # its required tests. Schema (api_service/db/, migrations/) is already
    # covered by INTEGRATION_CI_PREFIXES; pins (pyproject/uv.lock/poetry.lock)
    # select integration_ci via the force-full path and package-lock via the
    # exact-artifact gate (pinned in the taxonomy test).
    "tools/export_openapi.py",
    "tools/generate_openapi_types.py",
    "frontend/src/generated/openapi.ts",
    # MoonLadderStudios/MoonMind#4356: single-user conformance impact.
    # Settings/secrets/presets routers persist instance configuration and
    # credential bindings; a change must run the hermetic integration
    # foundation, not only the in-process component suite.
    "api_service/api/routers/settings.py",
    "api_service/api/routers/secrets.py",
    "api_service/api/routers/presets.py",
    # Frontend transport carries operator session/credential material; the
    # shared API client joins the generated OpenAPI client as an
    # integration qualification boundary (exact entry also makes the
    # frontend path a backend path for selection).
    "frontend/src/lib/api/client.ts",
    # Worker binding determines which deployment executes admitted work.
    "moonmind/workflows/temporal/worker_runtime.py",
    # MoonLadderStudios/MoonMind#4356: single-operator credential conversion
    # owns the eligible PostgreSQL migration boundary
    # (tests/integration/services/test_profile_secret_migration_postgres_4349.py);
    # a change must run the hermetic integration foundation, not only the
    # in-process component suite.
    "api_service/services/profile_secret_migration.py",
    # MoonLadderStudios/MoonMind#4356: the in-place single-operator
    # conversion owns tests/integration/test_single_user_conversion_postgres_4346.py.
    "api_service/services/single_user_conversion.py",
    # MoonLadderStudios/MoonMind#4356: the fresh and eligible-upgrade Compose
    # journeys run in the integration-ci job. Their runner and the routes
    # they drive (submit/observe/cancel, artifacts, recurring dispatch, and
    # the served dashboard) must select that job.
    "tools/first_run_journey_3938.sh",
    "tools/single_user_journey_checks.py",
    "tools/single_user_journey_provider.py",
    "tools/host_network_reach.py",
    "tools/single_user_journey_cutover.py",
    "tools/single_user_journey_browser.mjs",
    "tools/two_owner_journey_api.py",
    "tools/two_owner_journey_launches.py",
    "api_service/api/routers/executions.py",
    "api_service/api/routers/temporal_artifacts.py",
    "api_service/api/routers/recurring_workflows.py",
    "api_service/api/routers/workflow_console.py",
}

INTEGRATION_CI_PREFIXES = (
    # Shared boot/runtime/configuration inputs can affect every installed lane.
    "api_service/core/",
    "api_service/auth/",
    "moonmind/config/",
    "moonmind/workflows/temporal/runtime/",
    "api_service/db/",
    "api_service/migrations/",
    "migrations/",
    "alembic/",
    # MoonLadderStudios/MoonMind#4356: single-user impact prefixes.
    # Settings/secrets/preset services, machine-authority security helpers,
    # and the single-user unit tests all own the hermetic integration
    # boundary so a touched boundary cannot silently skip its required tests.
    "api_service/services/presets/",
    "api_service/services/secrets",
    "api_service/services/settings_",
    "moonmind/security/",
    "tests/unit/single_user/",
)

INTEGRATION_CI_EXCLUDED_PREFIXES = ("tests/integration/reliability/",)

# The resolver's subprocess journeys run these Skill scripts without
# importing them.
UNIT_SLOW_PREFIXES = (
    ".agents/skills/pr-resolver/",
    ".agents/skills/fix-comments/",
)

RELIABILITY_JOURNEY_EXACT = {
    "frontend/src/entrypoints/schedules.tsx",
    ".github/workflows/pytest-unit-tests.yml",
    "api_service/Dockerfile",
    "docker-compose.test.yaml",
    "tools/select_test_suites.py",
    # MoonLadderStudios/MoonMind#4366, #4629: the reliability shards load
    # the per-shard evidence hook (also the exact node-ID plugin); a change
    # to it must re-run the corpus that loads it.
    "tools/ci/write_backend_matrix_summary.py",
}

# Data, scripts and packaging the journeys load without importing, and
# layers they reach through the worker, the app or a Skill.
RELIABILITY_JOURNEY_PREFIXES = (
    # Saved-preset journeys read seeded definitions and catalog readiness.
    "api_service/data/presets/",
    "api_service/services/presets/",
    "tools/test_worker_count.py",
    "services/omnigent/scripts/moonmind-container-cli.py",
    "moonmind/workflows/skills/deployment_",
    "tests/fixtures/reliability/",
    ".agents/skills/",
    "api_service/docker/",
    "api_service/services/checkpoint_",
    "docker/",
    "moonmind/workflows/adapters/",
    "moonmind/workflows/temporal/",
)

RELIABILITY_JOURNEY_GLOBS = (
    "moonmind/schemas/*checkpoint*",
    "moonmind/schemas/*recovery*",
    "moonmind/schemas/*workspace*",
    "api_service/migrations/**/*checkpoint*",
)

# The escaped Create selection regression spans renderer and API admission.
# Both halves consume the same request fixture and always run together.
PROFILE_AUTHORING_EXACT = {
    "frontend/src/entrypoints/workflow-start.tsx",
    "frontend/src/entrypoints/workflow-start.test.tsx",
    "api_service/api/routers/provider_profiles.py",
    "api_service/api/routers/workflow_console_view_model.py",
    "api_service/services/provider_profile_runtime.py",
    "api_service/api/routers/executions.py",
    "api_service/services/profile_execution_selection.py",
    "api_service/services/omnigent_agent_profile_selection.py",
    "api_service/services/omnigent_execution_plan_service.py",
    "moonmind/workflows/executions/runtime_target_selection.py",
    "tests/unit/api/routers/test_profile_first_authoring.py",
    # MoonLadderStudios/MoonMind#3950 R3: the second #4033 regression half
    # lives at tests/unit/api_service/ (not routers/). A change to it must
    # select the same renderer+admission pair as the first half.
    "tests/unit/api_service/test_profile_execution_selection.py",
    "frontend/src/runtime/fixtures/profile-first-authoring.json",
}
PROFILE_AUTHORING_PREFIXES = (
    "frontend/src/runtime/",
    "moonmind/omnigent/runtime_provider_rollout",
    "moonmind/omnigent/harness_platform/planner",
)


# --- Omnigent contract-owner inventory (MoonLadderStudios/MoonMind#3710) ---
#
# A single, tested inventory of the paths that own the Omnigent production
# contract.  A change to any owned path must select the *complete* Omnigent
# contract gate (the cross-layer required jobs below) rather than only the
# suite that happens to match the directly-changed file's directory.  This
# closes the gap where API-component, Temporal-boundary, or integration jobs
# were silently skipped by changed-file selection for an Omnigent change.
#
# Selection is based on contract ownership and dependency edges: the owned
# entrypoints (core, Temporal, API, native-UI, compiled-intent schemas,
# fixtures, and conformance tooling), plus the deployment/dependency edges
# (Dockerfiles, Compose, startup scripts, dependency locks, and CI/selection
# definitions) which are already routed to the full backend gate elsewhere in
# this selector.
OMNIGENT_CONTRACT_GATE_KEYS = (
    "unit_fast",
    "api_component",
    "temporal_boundary",
    "integration_ci",
    "reliability_journey",
    # An Omnigent-owned change ships in the deployable API/worker/UI images, so
    # it must also exercise the Tier-1 exact deployable-artifact gate.
    "exact_artifact",
    # The deterministic conformance runner republishes the Omnigent evidence
    # bundle from the same layers; it is part of the owned contract gate rather
    # than an unconditional job, so unrelated changes do not pay for it.
    "omnigent_conformance",
)

OMNIGENT_CONTRACT_EXACT = {
    # Omnigent runtime schemas / compiled-intent contracts.
    "moonmind/schemas/workspace_intent.py",
    # These modules launch MoonMind-owned containers with fixed explicit
    # limits on the deployment's Docker backend. Changes here must run the
    # container-job execution-path coverage.
    "moonmind/workflows/temporal/container_job_backend.py",
    "moonmind/workflows/temporal/runtime/managed_session_controller.py",
    "moonmind/workloads/container_security.py",
    "moonmind/schemas/workload_models.py",
    # Omnigent Temporal activities and workflows.
    "moonmind/workflows/temporal/activities/omnigent_activities.py",
    # Frontend Workflow Detail / Workflow Chat integration entrypoints.
    "frontend/src/entrypoints/workflow-detail.tsx",
    "frontend/src/entrypoints/omnigent-inventory.tsx",
    "frontend/src/lib/workflowDetailRoutes.ts",
    "frontend/src/lib/workflowDetailRoutes.test.ts",
    # Omnigent conformance / fault fixture tooling.
    "tools/run_omnigent_browser_journey.mjs",
}

OMNIGENT_CONTRACT_PREFIXES = (
    "moonmind/omnigent/",
    "api_service/services/omnigent",
    "api_service/api/routers/omnigent",
    "tests/integration/omnigent/",
    "tests/unit/omnigent/",
    "frontend/src/features/workflow-native-chat/",
)

OMNIGENT_CONTRACT_GLOBS = (
    "moonmind/workflows/adapters/omnigent_*",
    "moonmind/workflows/temporal/workflows/omnigent_*",
    "tools/run_omnigent_*",
    "tools/build_omnigent_*",
)

# Inputs of the deterministic conformance runner that live outside the owned
# inventory above: the pytest layers and frontend test it executes, its profile,
# and its report builder. A change to any of them must republish the evidence
# bundle, but it does not by itself elevate the complete contract gate; the
# shard that owns the file still runs it. tests/unit/tools cross-checks this set
# against ``tools/run_omnigent_conformance.py``.
OMNIGENT_CONFORMANCE_INPUT_EXACT = {
    "frontend/src/entrypoints/workflow-detail.test.tsx",
    "tests/fixtures/omnigent/conformance-v4.json",
    "tests/integration/reliability/test_checkpoint_cold_resume.py",
    "tests/integration/reliability_journey/"
    "test_omnigent_cumulative_remediation_journey.py",
    "tests/unit/tools/test_run_omnigent_live_conformance.py",
    "tests/unit/workflows/adapters/test_external_adapter_registry.py",
    "tests/unit/workflows/temporal/test_remediation_workspace_head.py",
    "tests/unit/workflows/temporal/test_temporal_workers.py",
    "tests/unit/workflows/temporal/workflows/test_run_bounded_story_loop.py",
    "tests/unit/workflows/temporal/workflows/test_run_integration.py",
}

# The subset of owned paths whose change can affect the compiled native UI or
# facade behavior, which must additionally exercise the compiled production
# browser suite (issue #3710 required PR gate item 7).
OMNIGENT_FACADE_EXACT = {
    "moonmind/omnigent/native_ui.py",
    "moonmind/omnigent/native_ui_compat.py",
    "moonmind/omnigent/workflow_chat_facade.py",
    "moonmind/omnigent/native_outbound_scan.py",
    # MoonLadderStudios/MoonMind#3950 R5 journey B: the versioned network-
    # surface compatibility map (compatibility.py) and the capability
    # inventory it gates (effective_capabilities.py) own the compiled native
    # UI/facade behavior alongside native_ui_compat.py. A change there must
    # additionally exercise the compiled production browser suite.
    "moonmind/omnigent/compatibility.py",
    "moonmind/omnigent/effective_capabilities.py",
    "api_service/api/routers/omnigent_native_ui.py",
    "api_service/api/routers/omnigent_catalog.py",
    "frontend/src/entrypoints/workflow-detail.tsx",
    "frontend/src/entrypoints/omnigent-inventory.tsx",
    "frontend/src/lib/workflowDetailRoutes.ts",
    "frontend/src/lib/workflowDetailRoutes.test.ts",
}

OMNIGENT_FACADE_PREFIXES = ("frontend/src/features/workflow-native-chat/",)

# --- Tier-1 exact deployable-artifact gate (MoonLadderStudios/MoonMind#3710) ---
#
# The required, noncredentialed exact-artifact conformance gate builds or pulls
# the exact deployable API/worker/UI images and tests them by immutable digest
# through their real entrypoints.  A change to the *runtime capability surface*
# of those images — dependency locks, Dockerfiles, Compose, startup scripts and
# runtime entrypoints, or the exact-artifact gate tooling itself — must always
# select this gate, because a source-level test passing does not prove the
# deployed process retains a required runtime capability (see the missing
# Uvicorn WebSocket implementation in #3697).
EXACT_ARTIFACT_EXACT = {
    # Dependency and lockfile changes must always select this gate.
    "pyproject.toml",
    "poetry.lock",
    "package.json",
    "package-lock.json",
    # Startup scripts and runtime entrypoints.  ``api_service/entrypoint.sh``
    # is the production API command installed as the image ``CMD``, so a change
    # to how Uvicorn is launched must always select this gate.  Compose files
    # are covered by the ``docker-compose*`` globs below.
    ".env-template",
    "api_service/entrypoint.sh",
    # The exact-artifact gate implementation itself.
    "moonmind/omnigent/exact_artifact_conformance.py",
    "tools/omnigent_exact_artifact_probe.py",
    "tools/run_omnigent_exact_artifact_conformance.py",
    # Its check of Workflow Chat's stream through the pinned native parser.
    "tools/test_native_chat_stream.mjs",
    "tests/helpers/workflow_chat_stream.py",
    # Credential-free recovery executes these owners inside the candidate image.
    "tools/ci/run_credential_free_host_recovery.py",
    "tests/unit/tools/test_run_credential_free_host_recovery.py",
    "tests/integration/omnigent/test_exact_docker_n_way_concurrency.py",
    "tests/integration/omnigent/test_codex_seed_reader_transport.py",
    "tests/integration/reliability/test_interrupted_step_replacement_journey.py",
    "moonmind/omnigent/bridge_store.py",
    "moonmind/omnigent/workspace_publication.py",
    "tools/register_omnigent_agent.py",
    # The machine identity is proven only against a real Omnigent login.
    "moonmind/omnigent/machine_client.py",
    "moonmind/omnigent/machine_client_init.py",
    "tests/integration/omnigent/host_launch_token_journey.py",
    "tests/integration/omnigent/machine_client_journey.py",
}

EXACT_ARTIFACT_PREFIXES = (
    "moonmind/omnigent/host_services/",
    "services/omnigent/agents/opencode-native-ui/",
    "api_service/docker/",
    "docker/",
)

EXACT_ARTIFACT_GLOBS = (
    # Any Dockerfile at any depth, plus named *.Dockerfile variants.
    "Dockerfile",
    "*.Dockerfile",
    "docker-compose*.yml",
    "docker-compose*.yaml",
    "tools/omnigent_exact_artifact_*",
    "tools/run_omnigent_exact_artifact_*",
)

BACKEND_PREFIXES = (
    ".agents/skills/",
    "api_service/",
    "docker/",
    "moonmind/",
    "tests/unit/",
    "tests/integration/",
    "tests/component/",
    "tools/",
    "migrations/",
    "alembic/",
)

NON_BACKEND_PREFIXES = (
    "docs/",
    "frontend/",
)

NON_BACKEND_EXACT = {
    "AGENTS.md",
    "README.md",
    "package.json",
    "package-lock.json",
    "tsconfig.json",
    "vite.config.ts",
}


@dataclass(frozen=True)
class SuiteSelection:
    unit_fast: bool = False
    unit_slow: bool = False
    api_component: bool = False
    temporal_boundary: bool = False
    integration_ci: bool = False
    integration_hermetic: bool = False
    integration_fresh_journey: bool = False
    integration_upgrade_journey: bool = False
    integration_controller_journey: bool = False
    ownership_full: bool = False
    reliability_journey: bool = False
    exact_artifact: bool = False
    # Host recovery exercises the same candidate as exact_artifact, but its
    # prepared recovery runtimes make it a separately scheduled owner.
    host_recovery: bool = False
    omnigent_conformance: bool = False
    full_backend: bool = False
    frontend_static: bool = False
    frontend_browser_chromium: bool = False
    frontend_browser_firefox: bool = False
    full_frontend: bool = False

    def as_outputs(self) -> dict[str, str]:
        outputs = {
            key: "true" if getattr(self, key) else "false" for key in OUTPUT_KEYS
        }
        lanes = [
            lane
            for lane in INTEGRATION_LANES
            if getattr(self, "integration_" + lane.replace("-", "_"))
        ]
        installed = [lane for lane in lanes if lane != "hermetic"]
        if self.integration_controller_journey:
            installed.append("controller-host")
        outputs["integration_matrix"] = json.dumps(
            {"suite": lanes}, separators=(",", ":")
        )
        outputs["installed_matrix"] = json.dumps(
            {"suite": installed}, separators=(",", ":")
        )
        rows = [
            {
                "suite": suite,
                "job_minutes": {
                    "unit-fast": 26, "api-component": 18, "temporal-boundary": 20
                }[suite],
            }
            for suite in ("unit-fast", "api-component", "temporal-boundary")
            if getattr(self, suite.replace("-", "_"))
        ]
        if self.reliability_journey:
            rows.extend(
                {"suite": f"reliability-shard-{n}", "shard": str(n), "job_minutes": 20}
                for n in range(1, 5)
            )
        outputs["backend_matrix"] = json.dumps({"include": rows}, separators=(",", ":"))
        return outputs


def _normalize_path(raw_path: str) -> str | None:
    path = raw_path.strip()
    if not path:
        return None
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    normalized = PurePosixPath(path).as_posix()
    if (
        normalized == "."
        or PurePosixPath(normalized).is_absolute()
        or ".." in PurePosixPath(normalized).parts
    ):
        return None
    return normalized


def _matches(path: str, *, exact=(), prefixes=(), globs=()) -> bool:
    posix_path = PurePosixPath(path)
    return (
        path in exact
        or any(path.startswith(prefix) for prefix in prefixes)
        or any(posix_path.match(pattern) for pattern in globs)
    )


# --- Import-derived selection ---
#
# A changed Python file selects every shard that collects a test-tree file
# importing it. Imports are direct: a support module under tests/ passes on
# its importers' shards, but production and test modules do not, because
# following their imports selects every shard for most modules. A conftest
# reaches every test below it.


def module_name(path: str) -> str | None:
    """Return the dotted import name of a repository ``.py`` path."""
    if not path.endswith(".py"):
        return None
    parts = PurePosixPath(path).with_suffix("").parts
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    # import_module() also loads names a statement cannot spell.
    return ".".join(parts) or None


def imported_modules(source: str | bytes, path: str) -> frozenset[str]:
    """Return every dotted name a file imports, with each parent package."""
    tree = ast.parse(source)
    package = (module_name(path) or "").split(".")
    if not path.endswith("/__init__.py"):
        package = package[:-1]
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                if node.level - 1 > len(package):
                    continue
                base = package[: len(package) - node.level + 1]
                module = ".".join([*base, *([node.module] if node.module else [])])
            else:
                module = node.module or ""
            names.add(module)
            names.update(
                f"{module}.{alias.name}".lstrip(".")
                for alias in node.names
                if alias.name != "*"
            )
        elif (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", getattr(node.func, "id", None))
            == "import_module"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            names.add(node.args[0].value)
    return frozenset(
        ".".join(parts[:end])
        for name in names
        if name and not name.startswith(".")
        for parts in [name.split(".")]
        for end in range(1, len(parts) + 1)
    )


@functools.cache
def _test_tree() -> dict[str, frozenset[str]]:
    """Map each test-tree file to the dotted names it imports."""
    tree = {}
    for path in sorted((REPO_ROOT / "tests").rglob("*.py")):
        relative = path.relative_to(REPO_ROOT).as_posix()
        try:
            tree[relative] = imported_modules(path.read_bytes(), relative)
        except (SyntaxError, ValueError):
            # Newer syntax than this interpreter: assume it imports anything.
            tree[relative] = frozenset({"*"})
    return tree


@functools.cache
def _test_tree_importers() -> dict[str, frozenset[str]]:
    importers: dict[str, set[str]] = {}
    for path, names in _test_tree().items():
        for name in names:
            importers.setdefault(name, set()).add(path)
    return {name: frozenset(paths) for name, paths in importers.items()}


@functools.cache
def _slow_test_paths() -> frozenset[str]:
    return frozenset((REPO_ROOT / "tools/ci/slow-test-paths.txt").read_text().split())


def _collecting_suites(path: str) -> set[str]:
    """Return the shards whose collection includes a test-tree file."""
    if PurePosixPath(path).name == "conftest.py":
        directory = path.rpartition("/")[0] + "/"
        return set().union(
            *(
                _collecting_suites(other)
                for other in _test_tree()
                if other.startswith(directory)
                and PurePosixPath(other).name != "conftest.py"
            )
        )
    suites = {"unit_slow"} if path in _slow_test_paths() else set()
    if path.startswith("tests/unit/workflows/temporal/"):
        suites.add("temporal_boundary")
    elif path.startswith(
        ("tests/unit/api/", "tests/unit/api_service/", "tests/component/api/")
    ):
        suites.add("api_component")
    elif path.startswith("tests/unit/"):
        suites.add("unit_fast")
    elif path.startswith("tests/integration/reliability/"):
        suites.add("reliability_journey")
    elif path in INTEGRATION_LANE_EXACT:
        suites.update(
            "integration_" + lane.replace("-", "_")
            for lane in INTEGRATION_LANE_EXACT[path]
        )
    elif path.startswith("tests/integration/host_update/"):
        suites.update(("integration_hermetic", "integration_controller_journey"))
    elif path.startswith("tests/integration/"):
        suites.add("integration_hermetic")
    return suites


def collecting_suites(path: str) -> frozenset[str]:
    """Return the shards that collect a changed file or a test importing it."""
    suites = _collecting_suites(path) if path.startswith("tests/") else set()
    name = module_name(path)
    if name is None:
        return frozenset(suites)
    importers = _test_tree_importers()
    seen = {path}
    pending = [name]
    while pending:
        for importer in importers.get(pending.pop(), set()) | importers.get("*", set()):
            if importer not in seen:
                seen.add(importer)
                suites |= _collecting_suites(importer)
                if not PurePosixPath(importer).name.startswith("test_") and (
                    importer_name := module_name(importer)
                ):
                    pending.append(importer_name)
    return frozenset(suites)


def _is_force_full_event(event_name: str | None, ref_name: str | None) -> bool:
    if event_name in {"workflow_dispatch", "schedule"}:
        return True
    return event_name == "push" and ref_name in {"main", "refs/heads/main"}


def _is_non_backend_path(path: str) -> bool:
    return path in NON_BACKEND_EXACT or any(
        path.startswith(prefix) for prefix in NON_BACKEND_PREFIXES
    )


def _is_backend_path(path: str) -> bool:
    return (
        path in FORCE_FULL_EXACT
        or path in OMNIGENT_CONFORMANCE_INPUT_EXACT
        or path in API_COMPONENT_EXACT
        or path in TEMPORAL_BOUNDARY_EXACT
        or path in INTEGRATION_CI_EXACT
        or path in RELIABILITY_JOURNEY_EXACT
        or any(path.startswith(prefix) for prefix in BACKEND_PREFIXES)
        or _matches(
            path,
            globs=TEMPORAL_BOUNDARY_GLOBS + RELIABILITY_JOURNEY_GLOBS,
        )
    )


def is_omnigent_contract_owned(path: str) -> bool:
    """Return whether a changed path owns the Omnigent production contract."""
    return _matches(
        path,
        exact=OMNIGENT_CONTRACT_EXACT,
        prefixes=OMNIGENT_CONTRACT_PREFIXES,
        globs=OMNIGENT_CONTRACT_GLOBS,
    )


def is_exact_artifact_owned(path: str) -> bool:
    """Return whether a change must select the Tier-1 exact-artifact gate."""
    return _matches(
        path,
        exact=EXACT_ARTIFACT_EXACT,
        prefixes=EXACT_ARTIFACT_PREFIXES,
        globs=EXACT_ARTIFACT_GLOBS,
    )


def is_omnigent_conformance_input(path: str) -> bool:
    """Return whether a changed path feeds the deterministic conformance runner."""
    return is_omnigent_contract_owned(path) or path in OMNIGENT_CONFORMANCE_INPUT_EXACT


def _is_omnigent_facade_path(path: str) -> bool:
    """Return whether an owned path can affect the compiled native UI/facade."""
    return _matches(
        path,
        exact=OMNIGENT_FACADE_EXACT,
        prefixes=OMNIGENT_FACADE_PREFIXES,
    )


def _elevate_omnigent_contract_gate(
    selection: SuiteSelection, omnigent_paths: Iterable[str]
) -> SuiteSelection:
    """Force the complete Omnigent contract gate for an owned change."""
    updates = {key: True for key in OMNIGENT_CONTRACT_GATE_KEYS}
    if any(_is_omnigent_facade_path(path) for path in omnigent_paths):
        updates["frontend_static"] = True
        updates["frontend_browser_chromium"] = True
    merged = {
        key: getattr(selection, key) or updates.get(key, False)
        for key in selection.__dict__
    }
    return SuiteSelection(**merged)


def _full_backend_selection() -> SuiteSelection:
    return SuiteSelection(
        unit_fast=True,
        unit_slow=True,
        api_component=True,
        temporal_boundary=True,
        integration_ci=True,
        **{"integration_" + lane.replace("-", "_"): True for lane in INTEGRATION_LANES},
        ownership_full=True,
        reliability_journey=True,
        exact_artifact=True,
        host_recovery=True,
        omnigent_conformance=True,
        full_backend=True,
    )


def _full_selection() -> SuiteSelection:
    return SuiteSelection(
        **{
            **_full_backend_selection().__dict__,
            "frontend_static": True,
            "frontend_browser_chromium": True,
            "frontend_browser_firefox": True,
            "full_frontend": True,
        }
    )


def _integration_lanes(paths: list[str], selection: SuiteSelection) -> set[str]:
    """Narrow only audited lane-local inputs; shared boundaries keep every lane.

    A new integration test belongs to the hermetic corpus by default. The
    separately invoked controller tests override that owner.
    Omnigent contracts retain the complete cross-layer gate.
    """
    lanes: set[str] = set()
    for path in paths:
        if _audited_hermetic_test(path):
            lanes.add("hermetic")
        elif path in INTEGRATION_LANE_EXACT:
            lanes.update(INTEGRATION_LANE_EXACT[path])
        elif path.startswith("tests/integration/host_update/"):
            # Standalone lanes invoke only their exact modules. New marked
            # tests and shared fixtures must also reach the hermetic collector.
            lanes.update(("hermetic", "controller-journey"))
        elif (
            path in {"tests/integration/conftest.py", "tests/conftest.py"}
            or is_omnigent_contract_owned(path)
            or is_exact_artifact_owned(path)
        ):
            lanes.update(INTEGRATION_LANES)
        elif path.startswith(INTEGRATION_CI_EXCLUDED_PREFIXES):
            continue
        elif path.startswith("tests/integration/"):
            lanes.add("hermetic")
        elif _matches(
            path, exact=INTEGRATION_CI_EXACT, prefixes=INTEGRATION_CI_PREFIXES
        ):
            lanes.update(INTEGRATION_LANES)
    # Never silently lose an aggregate selection when its owner is extended.
    if selection.integration_ci and not lanes:
        lanes.update(INTEGRATION_LANES)
    return lanes


def _needs_full_ownership(path: str) -> bool:
    return (
        path.startswith("tests/")
        or path in OWNERSHIP_FULL_EXACT
        or PurePosixPath(path).name == "conftest.py"
        or _matches(path, globs=("*pytest*", "*test*plugin*", "requirements*.txt"))
        or path in {"package.json", "package-lock.json"}
    )


def select_suites(
    changed_files: Iterable[str],
    *,
    event_name: str | None = None,
    ref_name: str | None = None,
) -> SuiteSelection:
    raw_paths = list(changed_files)
    paths = [
        path
        for raw_path in raw_paths
        if (path := _normalize_path(raw_path)) is not None
    ]
    # A malformed nonblank entry means the diff is incomplete, even alongside
    # otherwise known paths. Blank stdin lines remain harmless.
    if any(raw.strip() and _normalize_path(raw) is None for raw in raw_paths):
        return _full_selection()

    if _is_force_full_event(event_name, ref_name):
        return _full_selection()
    if not paths:
        return _full_selection()
    if any(
        _matches(path, exact=FORCE_FULL_EXACT, prefixes=FORCE_FULL_PREFIXES)
        for path in paths
    ):
        return _full_selection()

    if any(
        path.startswith(("tests/helpers/", "tests/support/"))
        or PurePosixPath(path).name == "conftest.py"
        or (
            path.startswith(("tests/integration/omnigent/", "tests/unit/omnigent/"))
            and not (REPO_ROOT / path).is_file()
        )
        for path in paths
    ):
        return _full_selection()

    unknown_paths = [
        path
        for path in paths
        if not _is_backend_path(path) and not _is_non_backend_path(path)
    ]
    if unknown_paths:
        return _full_selection()

    backend_paths = [path for path in paths if _is_backend_path(path)]
    static = any(
        _matches(path, exact=FRONTEND_STATIC_EXACT, prefixes=FRONTEND_STATIC_PREFIXES)
        for path in paths
    )
    firefox = any(
        _matches(path, exact=FRONTEND_FIREFOX_EXACT, prefixes=FRONTEND_FIREFOX_PREFIXES)
        for path in paths
    )
    chromium = firefox or any(
        path != "frontend/src/generated/openapi.ts"
        and _matches(path, prefixes=FRONTEND_CHROMIUM_PREFIXES)
        for path in paths
    )
    full_frontend = any(path in {"package.json", "package-lock.json"} for path in paths)

    profile_authoring_changed = any(
        _matches(
            path, exact=PROFILE_AUTHORING_EXACT, prefixes=PROFILE_AUTHORING_PREFIXES
        )
        for path in paths
    )
    collected_by = set().union(*map(collecting_suites, backend_paths))
    selection = SuiteSelection(
        unit_fast=bool(backend_paths) or profile_authoring_changed,
        # A unit test can add a slow marker without changing conftest. The
        # real collection inventory, not the previous file list, owns it.
        unit_slow="unit_slow" in collected_by
        or any(path.startswith("tests/unit/") for path in backend_paths)
        or any(_matches(path, prefixes=UNIT_SLOW_PREFIXES) for path in backend_paths),
        api_component="api_component" in collected_by
        or profile_authoring_changed
        or any(
            _matches(
                path,
                exact=API_COMPONENT_EXACT,
                prefixes=API_COMPONENT_PREFIXES,
            )
            for path in backend_paths
        ),
        temporal_boundary="temporal_boundary" in collected_by
        or any(
            _matches(
                path,
                exact=TEMPORAL_BOUNDARY_EXACT,
                prefixes=TEMPORAL_BOUNDARY_PREFIXES,
                globs=TEMPORAL_BOUNDARY_GLOBS,
            )
            for path in backend_paths
        ),
        integration_ci=any(
            _matches(
                path,
                exact=INTEGRATION_CI_EXACT,
                prefixes=INTEGRATION_CI_PREFIXES,
            )
            for path in backend_paths
        ),
        reliability_journey="reliability_journey" in collected_by
        or any(
            _matches(
                path,
                exact=RELIABILITY_JOURNEY_EXACT,
                prefixes=RELIABILITY_JOURNEY_PREFIXES,
                globs=RELIABILITY_JOURNEY_GLOBS,
            )
            for path in paths
        ),
        # Computed over every path (not just backend paths): dependency locks
        # and frontend Dockerfiles are non-backend but still change the
        # deployable image runtime surface.
        exact_artifact=any(
            is_exact_artifact_owned(path)
            for path in paths
            if not _audited_hermetic_test(path)
        ),
        omnigent_conformance=any(
            is_omnigent_conformance_input(path)
            for path in paths
            if not _audited_hermetic_test(path)
        ),
        frontend_static=static or chromium or profile_authoring_changed,
        frontend_browser_chromium=chromium,
        frontend_browser_firefox=firefox,
        full_frontend=full_frontend,
    )

    omnigent_paths = [
        path
        for path in paths
        if is_omnigent_contract_owned(path) and not _audited_hermetic_test(path)
    ]
    if omnigent_paths:
        selection = _elevate_omnigent_contract_gate(selection, omnigent_paths)

    if selection.omnigent_conformance:
        # The reporter consumes these owners' exact receipts. It cannot
        # silently stand in for an unselected source or frontend owner.
        selection = replace(
            selection,
            unit_fast=True,
            temporal_boundary=True,
            reliability_journey=True,
            integration_ci=True,
            frontend_static=True,
        )

    lanes = _integration_lanes(paths, selection)
    lanes.update(
        lane
        for lane in INTEGRATION_LANES
        if "integration_" + lane.replace("-", "_") in collected_by
    )
    return replace(
        selection,
        host_recovery=selection.exact_artifact or selection.omnigent_conformance,
        integration_ci=bool(lanes),
        ownership_full=selection.omnigent_conformance
        or "hermetic" in lanes
        or any(_needs_full_ownership(path) for path in paths),
        **{
            "integration_" + lane.replace("-", "_"): lane in lanes
            for lane in INTEGRATION_LANES
        },
    )


def for_phase(selection: SuiteSelection, phase: str) -> SuiteSelection:
    """Partition owners, never treat a skipped owner as a successful receipt."""
    if phase == "full":
        return selection
    image_phases = {
        "artifact": {
            "exact_artifact",
            *("integration_" + lane.replace("-", "_") for lane in JOURNEY_LANES),
        },
        "recovery": {"host_recovery"},
    }
    if phase == "source":
        owned = set(selection.__dict__).difference(*image_phases.values())
    elif phase in image_phases:
        owned = image_phases[phase]
    else:
        raise ValueError(f"Unknown verification phase: {phase}")
    values = {key: value and key in owned for key, value in selection.__dict__.items()}
    values["integration_ci"] = any(
        values["integration_" + lane.replace("-", "_")] for lane in INTEGRATION_LANES
    )
    values["full_backend"] = False
    return SuiteSelection(**values)


def emit_outputs(selection: SuiteSelection) -> None:
    lines = [f"{key}={value}" for key, value in selection.as_outputs().items()]
    for line in lines:
        print(line)

    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as output_file:
            for line in lines:
                output_file.write(f"{line}\n")


def main() -> int:
    if sys.stdin.isatty():
        print(
            "Error: This script expects a list of changed files via stdin.\n"
            "Usage example: git diff --name-only | python tools/select_test_suites.py",
            file=sys.stderr,
        )
        return 1

    try:
        phase = os.environ.get("MOONMIND_CI_PHASE", "full")
        plan = os.environ.get("MOONMIND_SOURCE_PLAN")
        if phase == "source" and plan:
            owners = json.loads(plan)
            if not isinstance(owners, list) or any(
                key not in (*OUTPUT_KEYS, "generated_contracts", "full_conformance")
                for key in owners
            ):
                raise ValueError("Invalid release source plan")
            selection = SuiteSelection(
                **{key: True for key in OUTPUT_KEYS if key in owners}
            )
        else:
            selection = select_suites(
                sys.stdin,
                event_name=os.environ.get("GITHUB_EVENT_NAME"),
                ref_name=os.environ.get("GITHUB_REF_NAME")
                or os.environ.get("GITHUB_REF"),
            )
        selection = for_phase(selection, phase)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    emit_outputs(selection)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
