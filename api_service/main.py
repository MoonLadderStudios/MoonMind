# main.py
# Configure logging at the very beginning
import asyncio
import logging

from moonmind.config.logging import configure_logging
from moonmind.observability import (
    TelemetrySettings,
    initialize_telemetry,
    instrument_fastapi,
)

configure_logging()
initialize_telemetry(TelemetrySettings.from_env(service_name="moonmind-api"))
logger = logging.getLogger(__name__)  # Get logger after configuration

import os  # For path operations
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, ProgrammingError, SQLAlchemyError

from api_service.api.routers.agent_runs import router as agent_runs_router
from api_service.api.routers.agent_runs import (
    sessions_router as session_resources_router,
)
from api_service.api.routers.container_jobs import router as container_jobs_router
from api_service.api.routers.deployment_operations import (
    router as deployment_operations_router,
)
from api_service.api.routers.executions import router as executions_router
from api_service.api.routers.github_event_webhook import (
    router as github_event_webhook_router,
)
from api_service.api.routers.issue_lifecycle import router as issue_lifecycle_router
from api_service.api.routers.mcp_tools import router as mcp_tools_router
from api_service.api.routers.oauth_sessions import router as oauth_sessions_router
from api_service.api.routers.omnigent_agent_profiles import (
    router as omnigent_agent_profiles_router,
)
from api_service.api.routers.omnigent_bootstrap import (
    router as omnigent_bootstrap_router,
)
from api_service.api.routers.omnigent_bridge import (
    OMNIGENT_BRIDGE_MOUNT_PATH,
    WORKFLOW_CHAT_BINDINGS_MOUNT_PATH,
)
from api_service.api.routers.omnigent_bridge import router as omnigent_bridge_router
from api_service.api.routers.omnigent_bridge import (
    workflow_chat_router as omnigent_workflow_chat_router,
)
from api_service.api.routers.omnigent_catalog import router as omnigent_catalog_router
from api_service.api.routers.omnigent_native_ui import (
    NATIVE_UI_MOUNT_PATH,
    native_ui_router,
)
from api_service.api.routers.omnigent_policies import router as omnigent_policies_router
from api_service.api.routers.omnigent_session_timeline import (
    router as omnigent_session_timeline_router,
)
from api_service.api.routers.omnigent_sign_in import router as omnigent_sign_in_router
from api_service.api.routers.presets import (
    router as presets_router,
)
from api_service.api.routers.provider_profiles import router as provider_profiles_router
from api_service.api.routers.proxy import router as proxy_router
from api_service.api.routers.recurring_workflows import (
    router as recurring_workflows_router,
)
from api_service.api.routers.repository_connections import (
    router as repository_connections_router,
)
from api_service.api.routers.secrets import router as secrets_router
from api_service.api.routers.settings import router as settings_router
from api_service.api.routers.system_operations import (
    router as system_operations_router,
)
from api_service.api.routers.temporal_artifacts import (
    router as temporal_artifacts_router,
)
from api_service.api.routers.workflow_console import router as workflow_console_router
from api_service.dashboard_static import DashboardStaticFiles

# NOTE: the operator-boundary demonstration routers
# (tests.helpers.operator_boundary) are test scaffolding for the
# shared admission primitive and are intentionally NOT mounted: a parallel
# /operator/* API would compete with the product routes. Real consumers use
# that boundary directly (get_instance_access / require_operator),
# while machine callers verify their own scoped capabilities at their routes.
from api_service.db.base import get_async_session_context
from api_service.response_compression import add_response_compression
from api_service.services.presets.catalog import PresetCatalogService
from api_service.services.provider_profile_seeding import seed_provider_profiles
from api_service.temporal_client import temporal_reachable
from api_service.ui_assets import resolve_dashboard_dist_root
from moonmind.config.settings import settings
from moonmind.workflows.temporal.client import TemporalClientAdapter
from moonmind.utils.logging import SecretRedactor

logger.info("Starting FastAPI...")

_PRESET_SEED_DIR = Path(__file__).resolve().parent / "data" / "presets"


async def _sync_env_managed_secrets() -> int:
    """Seed or refresh managed secrets from environment values.

    GitHub tokens are not copied: migration ``391_legacy_github_cred_4023``
    records the deployment's GitHub credential as a reference on the default
    repository connection, and launches read that reference directly
    (MoonLadderStudios/MoonMind#4023).
    """

    def _read_value_from_dotenv(name: str) -> str | None:
        from moonmind.config.paths import ENV_FILE

        env_file = ENV_FILE

        try:
            if not env_file.exists():
                return None
            for raw_line in env_file.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line.removeprefix("export ").strip()
                if "=" not in line:
                    continue
                key, value = line.split("=", 1)
                if key.strip() != name:
                    continue
                value = value.strip()
                if (value.startswith('"') and value.endswith('"')) or (
                    value.startswith("'") and value.endswith("'")
                ):
                    return value[1:-1]
                return value
        except Exception:
            logger.debug(
                "Failed to read candidate managed secret from .env file",
                slug=name,
                env_file=str(env_file),
                exc_info=True,
            )
            return None
        return None

    def _env_value(name: str) -> str | None:
        value = os.environ.get(name)
        if value is None:
            value = _read_value_from_dotenv(name)
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None

    from api_service.services.secrets import SecretsService

    candidate_env_secrets: dict[str, str] = {}
    atlassian_key = _env_value("ATLASSIAN_API_KEY")
    if atlassian_key:
        candidate_env_secrets["ATLASSIAN_API_KEY"] = atlassian_key

    if not candidate_env_secrets:
        logger.debug("No managed secret values found in environment; skipping sync.")
        return 0

    try:
        async with get_async_session_context() as session:
            imported = await SecretsService.import_from_env(
                session,
                candidate_env_secrets,
                overwrite_active=True,
            )
            if imported:
                logger.info(
                    "Synced managed secrets from environment on startup: imported_count=%s",
                    imported,
                )
            return imported
    except Exception as exc:
        # Keep startup resilient: this is convenience migration behavior, not a hard
        # startup dependency.
        redacted_error = SecretRedactor.from_environ(
            extra_secrets=list(candidate_env_secrets.values())
        ).scrub(str(exc))
        logger.warning(
            "Failed to sync managed secrets from environment during startup: %s",
            redacted_error,
        )
        return 0


async def _sweep_secret_invalidation_outbox() -> int:
    """Deliver leftover secret invalidation outbox rows (restart recovery).

    Registers a process-level logging subscriber so the sweep can mark rows
    delivered instead of leaving them permanently pending, then replays the
    outbox through :meth:`SecretsService.sweep_invalidations`. Acquisition
    always checks the authoritative revision, so this only repairs cache
    freshness after restarts or delivery failures.
    """
    try:
        from api_service.db.base import get_async_session_context
        from api_service.services.secrets import (
            SecretsService,
            subscribe_secret_invalidations,
        )

        async def _log_invalidation(event: dict) -> None:
            logger.info(
                "secret_invalidation_replayed",
                slug=event.get("slug"),
                credential_revision=event.get("credential_revision"),
                policy_revision=event.get("policy_revision"),
                cause=event.get("cause"),
            )

        try:
            subscribe_secret_invalidations(_log_invalidation)
        except Exception:
            # Startup replay is idempotent; a duplicate subscriber
            # registration is safe to ignore and continue the sweep.
            pass
        async with get_async_session_context() as session:
            swept = await SecretsService.sweep_invalidations(session)
            if swept:
                logger.info(
                    "Replayed secret invalidation outbox on startup: swept=%s",
                    swept,
                )
            return swept
    except Exception as exc:
        logger.warning(
            "Secret invalidation sweep deferred: %s",
            type(exc).__name__,
        )
        return 0


async def _run_guarded_single_user_upgrade() -> dict:
    """Run the #4346 shared guarded upgrade entrypoint on startup.

    Single-user design, sections 9-10: this is the only startup upgrade
    route that may publish a conversion candidate. It runs preflight plus
    apply through versioned migration 386 + ledger idempotency with the
    registered production subsystem transforms (``profile_secrets`` via
    #4349). Alembic revision 386 creates only the ledger table and never
    applies a destructive conversion as a schema-upgrade side effect, so
    CLI, worker, and HTTP startup routes all converge here instead of
    invoking subsystem conversions directly. Refusals (multi-person,
    unresolved evidence, missing transform coverage) perform no
    conversion-side writes. Startup records a redacted result for diagnostics;
    product access requires certified completion. Returns a metadata-only summary.
    """
    try:
        from api_service.services.single_user_conversion import (
            completed_guarded_upgrade,
            run_guarded_upgrade,
        )
        from moonmind.security.operator_admission import (
            OperatorAdmissionError,
            validate_replacement_operator_admission,
        )

        try:
            validate_replacement_operator_admission()
        except OperatorAdmissionError:
            logger.warning(
                "Single-user guarded upgrade deferred: replacement_admission_unavailable; "
                "product access remains gated."
            )
            return {"deferred": True, "reason": "replacement_admission_unavailable"}

        async with get_async_session_context() as session:
            reconciled_after = None
            try:
                result = await run_guarded_upgrade(
                    session, operator_authorized=True
                )
            except Exception as exc:
                original_error = type(exc).__name__
                logger.warning(
                    "Single-user guarded upgrade deferred: %s",
                    original_error,
                )
                # A lost commit acknowledgment is not proof of rollback.
                # Observe the existing owner's certified completion through a
                # new session before any future mutation; never replay here.
                try:
                    await session.rollback()
                except Exception as rollback_error:  # noqa: BLE001
                    logger.warning(
                        "Single-user upgrade rollback unavailable (%s); original error: %s",
                        type(rollback_error).__name__,
                        original_error,
                    )
                try:
                    async with get_async_session_context() as observer:
                        result = await completed_guarded_upgrade(observer)
                except Exception as observation_error:  # noqa: BLE001
                    logger.warning(
                        "Single-user completion observation unavailable (%s); original error: %s",
                        type(observation_error).__name__,
                        original_error,
                    )
                    result = None
                if result is None:
                    return {"deferred": True, "reason": original_error}
                reconciled_after = original_error
            summary = result.to_sanitized_dict()
            if reconciled_after:
                summary["reconciledAfter"] = reconciled_after
            if result.published:
                logger.info(
                    "Single-user guarded upgrade published (%s)",
                    result.decision.disposition,
                )
            else:
                # The sanitized detail (for example which subsystems lack a
                # registered transform) tells an operator why the source
                # did not publish without reading the database.
                reason = result.decision.reason_code
                if result.decision.detail:
                    reason = f"{reason}: {result.decision.detail}"
                logger.warning(
                    "Single-user guarded upgrade blocked (%s); preserving "
                    "source data without conversion-side mutation; "
                    "product access remains gated.",
                    reason,
                )
            return summary
    except Exception as exc:  # pragma: no cover - bounded startup conversion
        logger.warning(
            "Single-user guarded upgrade deferred: %s",
            type(exc).__name__,
        )
        return {"deferred": True, "reason": type(exc).__name__}


def _single_user_conversion_status(summary: Any) -> dict | None:
    """Compact, redacted startup conversion disposition for ``/healthz``.

    The deployment controller records this as the update's conversion
    result, so a refusal reaches the deployment record without a database
    read. Only metadata leaves the process: the sanitized detail (subsystem
    and settings-key names) stays in the API startup log.
    """
    if not isinstance(summary, dict):
        return None
    if summary.get("deferred"):
        return {"deferred": True, "reason": str(summary.get("reason") or "")}
    decision = summary.get("decision")
    if not isinstance(decision, dict):
        return None
    result = {
        "published": bool(summary.get("published")),
        "disposition": str(decision.get("disposition") or ""),
        "reasonCode": str(decision.get("reason_code") or ""),
        "personCount": int(decision.get("person_count") or 0),
    }
    if summary.get("reconciledAfter"):
        result["reconciledAfter"] = str(summary["reconciledAfter"])
    return result


async def _sync_omnigent_bootstrap_agent_profile() -> bool:
    """Synchronize observed inventory before activating the bootstrap profile."""

    try:
        from api_service.services.omnigent_agent_bootstrap_service import (
            reconcile_bootstrap_agent_profile,
        )
        from moonmind.omnigent.bridge_config import (
            HOST_PROTOCOL_MODE_PROXY,
            resolve_bridge_config,
        )
        from moonmind.omnigent.settings import (
            build_omnigent_gate,
            resolved_api_token,
            resolved_server_url,
        )
        from moonmind.workflows.adapters.omnigent_client import OmnigentHttpClient

        if not build_omnigent_gate().enabled:
            return True
        config = resolve_bridge_config()
        if config.host_protocol_mode != HOST_PROTOCOL_MODE_PROXY:
            # Retired (#3955): only a disabled bridge can still declare the
            # embedded literal (for retained-row decoding). A disabled bridge
            # owns no inventory sync; the stock local bootstrap applies only
            # to proxy mode.
            return True
        inventory = await OmnigentHttpClient(
            base_url=resolved_server_url(),
            api_token=resolved_api_token(),
            timeout_seconds=5,
        ).list_agents()

        async with get_async_session_context() as session:
            return await reconcile_bootstrap_agent_profile(
                session,
                inventory=inventory,
            )
    except (OperationalError, ProgrammingError, SQLAlchemyError, OSError) as exc:
        logger.warning(
            "Omnigent bootstrap agent synchronization deferred: %s",
            exc,
        )
        return False
    except Exception as exc:  # pragma: no cover - bounded startup reconciliation
        logger.warning(
            "Omnigent bootstrap agent synchronization deferred: %s",
            exc,
        )
        return False


async def _sync_omnigent_bootstrap_policies(
    *,
    refresh_images: bool,
) -> bool:
    """Acquire immutable stock images and reconcile the built-in policies."""

    try:
        from api_service.services.omnigent_policies import (
            bootstrap_policies_ready,
            resolve_local_bootstrap_image_ref,
            seed_bootstrap_policies,
        )
        from moonmind.omnigent.bootstrap.image_resolution import (
            operator_image_configuration,
        )
        from moonmind.omnigent.bootstrap.store import load_resolved_state

        # This is the only leg allowed to acquire images from the registry, and
        # it keys on the configured refs. Reading the live environment would
        # hand it a digest the image leg published, which is indistinguishable
        # from an operator pin and would silently disable tag refresh.
        configuration = operator_image_configuration()
        resolved_state = load_resolved_state()
        if resolved_state is not None and resolved_state.opencode_host_image_ref:
            # The image leg already compatibility-qualified this exact pair.
            # Re-resolving the mutable OpenCode tag here could pin a different
            # digest than the Host Class and deployment evidence authorize.
            configuration = {
                **configuration,
                "OMNIGENT_OPENCODE_HOST_IMAGE_REF": (
                    resolved_state.opencode_host_image_ref
                ),
            }
        async with get_async_session_context() as session:
            if refresh_images:
                await seed_bootstrap_policies(session, env=configuration)
            else:
                await seed_bootstrap_policies(
                    session,
                    env=configuration,
                    image_resolver=resolve_local_bootstrap_image_ref,
                )
            return await bootstrap_policies_ready(session)
    except (OperationalError, ProgrammingError, SQLAlchemyError, OSError) as exc:
        logger.warning("Omnigent policy bootstrap deferred: %s", exc)
        return False
    except Exception as exc:  # pragma: no cover - bounded startup reconciliation
        logger.warning("Omnigent policy bootstrap deferred: %s", exc)
        return False


async def _sync_managed_bootstrap_recurring_schedules() -> bool:
    """Advance recurring actions to the active managed bootstrap snapshot."""

    try:
        from api_service.services.recurring_workflows_service import (
            RecurringWorkflowsService,
        )

        async with get_async_session_context() as session:
            outcome = await RecurringWorkflowsService(
                session,
                temporal_client_adapter=app.state.temporal_client_adapter,
            ).refresh_managed_bootstrap_schedules(limit=500)
        if outcome.refreshed:
            logger.info(
                "Refreshed managed bootstrap recurring schedules: count=%s",
                outcome.refreshed,
            )
        return True
    except Exception:
        logger.warning(
            "Managed bootstrap recurring schedule refresh deferred",
            exc_info=True,
        )
        return False


async def _sync_omnigent_harness_catalog() -> bool:
    """Keep the authenticated harness catalog synchronized automatically.

    The execution-readiness gate fails closed when the Omnigent endpoint
    inventory has never been synchronized or no longer attests to the current
    build, so this boundary refreshes the catalog on the same bounded startup
    and maintenance cadence as the rest of the bootstrap reconciliation.
    """

    try:
        from api_service.services.omnigent_agent_profile_service import (
            synchronize_omnigent_harness_catalog,
        )
        from moonmind.omnigent.settings import (
            build_omnigent_gate,
            generic_host_enabled,
        )

        if not build_omnigent_gate().enabled or not generic_host_enabled():
            # Without the runtime gate there is no endpoint to authenticate
            # against; without the generic host plane there is nothing that
            # consumes the catalog. Neither state should block readiness.
            return True

        async with get_async_session_context() as session:
            result = await synchronize_omnigent_harness_catalog(session)
        logger.info(
            "Synchronized Omnigent harness catalog: catalogRef=%s "
            "harnessCount=%s pluginLoadErrors=%s",
            result.get("catalogRef"),
            result.get("harnessCount"),
            len(result.get("pluginLoadErrors") or []),
        )
        return True
    except (OperationalError, ProgrammingError, SQLAlchemyError, OSError) as exc:
        logger.warning(
            "Omnigent harness catalog synchronization deferred: %s",
            exc,
        )
        return False
    except Exception as exc:  # pragma: no cover - bounded startup reconciliation
        logger.warning(
            "Omnigent harness catalog synchronization deferred: %s",
            exc,
        )
        return False


async def _sync_omnigent_deployment_images() -> bool:
    """Resolve and export the deployment's digest-pinned Omnigent images.

    Host Class selection, launch policy compilation, and Provider Profile
    runtime validation all read digest-pinned refs from the process environment,
    and the canonical Compose path deliberately leaves
    ``OMNIGENT_OPENCODE_HOST_IMAGE_REF`` unset so the deployment resolves its own
    digests from the configured image and tag. Without this leg those digests
    only ever existed inside a console bootstrap request, so a restart left Host
    Class selection with nothing to select.
    """

    try:
        from moonmind.omnigent.bootstrap.image_resolution import (
            pending_host_remediation,
            publish_resolved_omnigent_images,
        )
        from moonmind.omnigent.settings import (
            build_omnigent_gate,
            generic_host_enabled,
            opencode_support_enabled,
        )

        if not build_omnigent_gate().enabled or not generic_host_enabled():
            return True

        state = await publish_resolved_omnigent_images()
        # Fresh OpenCode work launches the shared image (omnigent-opencode@2);
        # a distinct shared image carries its own OpenCode verdict.
        for evidence_key in (
            "opencodeHostCompatibility",
            "sharedHostOpencodeCompatibility",
        ):
            verdict = state.details.get(evidence_key)
            if (
                isinstance(verdict, dict)
                and verdict.get("status") == "blocked"
                and opencode_support_enabled()
            ):
                logger.warning(
                    "Omnigent image resolution quarantined the OpenCode host: %s",
                    verdict.get("failureCode") or "omnigent_server_host_incompatible",
                )
                return False
        compatibility = state.details.get("opencodeHostCompatibility")
        if not state.opencode_host_image_ref and opencode_support_enabled():
            # Only a deployment that actually runs OpenCode depends on this
            # digest. An operator who turned the harness off must not inherit
            # its registry dependency, or the kill switch would leave bootstrap
            # readiness retrying forever on an image nothing will launch.
            logger.warning(
                "Omnigent image resolution incomplete: no digest-pinned OpenCode "
                "host image is available for the configured image and tag",
            )
            return False
        pending_host = (
            compatibility.get("pendingHost")
            if isinstance(compatibility, dict)
            else None
        )
        if isinstance(pending_host, dict) and pending_host.get("imageRef"):
            # The registry published a host the running server cannot admit.
            # The compatible admitted host stays launch authority; the
            # remediation depends on why the newer host failed, and MoonMind
            # never performs it itself.
            logger.warning(
                "Omnigent host image %s is pending: %s (host build %s, omnigent %s) "
                "against the running server %s (omnigent %s). Keeping the "
                "compatible host %s; %s.",
                pending_host.get("imageRef"),
                pending_host.get("failureCode"),
                pending_host.get("buildDigest"),
                pending_host.get("version"),
                compatibility.get("serverImageRef"),
                compatibility.get("serverVersion"),
                state.opencode_host_image_ref,
                pending_host_remediation(pending_host.get("failureCode")),
            )
        logger.info(
            "Resolved Omnigent deployment images: serverImageRef=%s "
            "opencodeHostImageRef=%s",
            state.server_image_ref,
            state.opencode_host_image_ref,
        )
        return True
    except (OperationalError, ProgrammingError, SQLAlchemyError, OSError) as exc:
        logger.warning("Omnigent image resolution deferred: %s", exc)
        return False
    except Exception as exc:  # pragma: no cover - bounded startup reconciliation
        logger.warning("Omnigent image resolution deferred: %s", exc)
        return False


async def _sync_omnigent_provider_readiness(*, allow_enrollment: bool) -> bool:
    """Keep the deployment-configured OpenCode credential launchable.

    Two failures used to require a console action. A configured
    ``OPENCODE_API_KEY`` was never enrolled, and evidence recorded against an
    earlier host image was never refreshed after the deployment re-resolved that
    image. Either one strands the operator behind a "connect and validate a
    compatible Provider Profile" gate for a deployment that already has
    everything it needs.
    """

    try:
        from api_service.db.base import async_session_maker
        from moonmind.omnigent.bootstrap.provider_revalidation import (
            reconcile_opencode_provider_readiness,
        )
        from moonmind.omnigent.settings import (
            build_omnigent_gate,
            generic_host_enabled,
            opencode_support_enabled,
        )

        if (
            not build_omnigent_gate().enabled
            or not generic_host_enabled()
            or not opencode_support_enabled()
        ):
            # No OpenCode execution plane means no credential to keep current.
            return True

        outcome = await reconcile_opencode_provider_readiness(
            session_factory=async_session_maker,
            allow_enrollment=allow_enrollment,
        )
        if outcome.enrolled:
            logger.info(
                "Enrolled the deployment-configured OpenCode Provider Profile",
            )
        if outcome.refreshed:
            logger.info(
                "Refreshed OpenCode Provider Profile model evidence: profiles=%s",
                ",".join(outcome.refreshed),
            )
        if not outcome.ready and outcome.reason:
            logger.warning(
                "OpenCode Provider Profile readiness deferred: %s",
                outcome.reason,
            )
        return outcome.ready
    except (OperationalError, ProgrammingError, SQLAlchemyError, OSError) as exc:
        logger.warning(
            "OpenCode Provider Profile readiness deferred: %s",
            exc,
        )
        return False
    except Exception as exc:  # pragma: no cover - bounded startup reconciliation
        logger.warning(
            "OpenCode Provider Profile readiness deferred: %s",
            exc,
        )
        return False


async def _sync_omnigent_deployment_qualification() -> bool:
    """Refresh signed execution evidence after managed authority drift.

    The built-in OpenCode Agent Profile is compiled from authenticated catalog
    inventory and can legitimately advance after a deployment refresh. Keep the
    qualification entries bound to that new immutable profile for every
    launch-ready materializer class instead of requiring an operator to change
    the runtime default or repeat bootstrap for an already-enrolled API key.
    """

    try:
        from api_service.db.base import async_session_maker
        from moonmind.omnigent.bootstrap.controller import BootstrapController
        from moonmind.omnigent.settings import (
            build_omnigent_gate,
            generic_host_enabled,
            opencode_support_enabled,
        )

        if (
            not build_omnigent_gate().enabled
            or not generic_host_enabled()
            or not opencode_support_enabled()
        ):
            return True
        return await BootstrapController(
            session_factory=async_session_maker
        ).reconcile_deployment_qualification()
    except (OperationalError, ProgrammingError, SQLAlchemyError, OSError) as exc:
        logger.warning(
            "OpenCode deployment qualification reconciliation deferred: %s",
            exc,
        )
        return False
    except Exception as exc:  # pragma: no cover - bounded startup reconciliation
        logger.warning(
            "OpenCode deployment qualification reconciliation deferred: %s",
            exc,
        )
        return False


@dataclass(frozen=True)
class OmnigentBootstrapReadiness:
    """Per-leg outcome of one bootstrap reconciliation pass.

    Retry policy differs per leg: only the image-policy leg may re-acquire
    images from the registry, so its readiness is tracked separately from the
    aggregate readiness that drives the backoff schedule.
    """

    images_ready: bool
    policies_ready: bool
    agent_ready: bool
    catalog_ready: bool
    schedules_ready: bool
    provider_ready: bool
    qualification_ready: bool

    @property
    def ready(self) -> bool:
        return (
            self.images_ready
            and self.policies_ready
            and self.agent_ready
            and self.catalog_ready
            and self.schedules_ready
            and self.provider_ready
            and self.qualification_ready
        )


async def _reconcile_omnigent_bootstrap_once(
    *,
    refresh_images: bool,
) -> OmnigentBootstrapReadiness:
    # Image identities come first: every downstream leg selects Host Classes and
    # validates credentials against the digests this leg exports.
    images_ready = await _sync_omnigent_deployment_images()
    policies_ready = await _sync_omnigent_bootstrap_policies(
        refresh_images=refresh_images
    )
    agent_ready = await _sync_omnigent_bootstrap_agent_profile()
    catalog_ready = await _sync_omnigent_harness_catalog()
    schedules_ready = (
        await _sync_managed_bootstrap_recurring_schedules()
        if policies_ready and agent_ready
        else False
    )
    # First-time enrollment runs the full bootstrap and gets one attempt per
    # configuration, so it waits for the image and catalog authorities it depends
    # on. Re-validating an already-enrolled credential only needs the pinned
    # image.
    provider_ready = (
        await _sync_omnigent_provider_readiness(
            allow_enrollment=images_ready and catalog_ready
        )
        if images_ready
        else False
    )
    qualification_ready = (
        await _sync_omnigent_deployment_qualification()
        if images_ready and catalog_ready
        else False
    )
    return OmnigentBootstrapReadiness(
        images_ready=images_ready,
        policies_ready=policies_ready,
        agent_ready=agent_ready,
        catalog_ready=catalog_ready,
        schedules_ready=schedules_ready,
        provider_ready=provider_ready,
        qualification_ready=qualification_ready,
    )


async def _maintain_omnigent_bootstrap_reconciliation() -> None:
    """Own bootstrap and refresh work without blocking HTTP availability."""

    ready = False
    retry_delay_seconds = 5
    # Registry-acquiring image refresh is bound to image-policy readiness
    # alone. An unrelated catalog or schedule outage must not re-pull images
    # on every bounded retry just because aggregate readiness is false.
    refresh_images = True
    while True:
        await asyncio.sleep(120 if ready else retry_delay_seconds)
        outcome = await _reconcile_omnigent_bootstrap_once(
            refresh_images=refresh_images
        )
        ready = outcome.ready
        refresh_images = not outcome.policies_ready
        if ready:
            retry_delay_seconds = 5
        else:
            retry_delay_seconds = min(retry_delay_seconds * 2, 120)


_OMNIGENT_INVENTORY_REFRESH_INTERVAL_SECONDS = 120


async def _maintain_omnigent_inventory() -> None:
    """Keep discovery fresh even while bootstrap waits on credential authority."""
    from api_service.services.omnigent_agent_profile_service import (
        refresh_upstream_inventory,
    )

    while True:
        try:
            await refresh_upstream_inventory()
        except Exception as exc:
            logger.warning(
                "Omnigent inventory refresh deferred (%s)", type(exc).__name__
            )
        await asyncio.sleep(_OMNIGENT_INVENTORY_REFRESH_INTERVAL_SECONDS)


async def _initialize_operator_admission(app: FastAPI):
    """Validate the installed access boundary before retiring predecessor access."""
    from moonmind.security.operator_admission import (
        validate_replacement_operator_admission,
    )

    validate_replacement_operator_admission()
    app.state.operator_admission_ready = True


_SCHEDULE_OBSERVER_INTERVAL_SECONDS = 30


async def _observe_manual_schedule_requests(temporal: TemporalClientAdapter):
    """API-owned read reconciliation survives unavailable workflow routing.

    Each cycle makes at most one bounded Temporal connect attempt; while
    Temporal is unreachable the cycle's schedule work waits for the next one.
    """
    from api_service.services.recurring_workflows_service import (
        RecurringWorkflowsService,
    )

    while True:
        if await temporal_reachable(
            temporal,
            deferred=(
                "Deferred schedule registration and manual run observation retry in "
                f"{_SCHEDULE_OBSERVER_INTERVAL_SECONDS} s."
            ),
        ):
            if not getattr(app.state, "omnigent_host_janitor_schedule_ready", False):
                await ensure_omnigent_oauth_host_janitor_schedule_started(temporal)
            if not getattr(app.state, "github_claim_recovery_schedule_ready", False):
                await _ensure_github_claim_recovery_schedule(temporal)
            try:
                async with asyncio.timeout(25), get_async_session_context() as session:
                    await RecurringWorkflowsService(
                        session, temporal_client_adapter=temporal
                    ).reconcile_manual_runs()
            except Exception:
                logger.warning("Manual schedule request observation deferred")
        await asyncio.sleep(_SCHEDULE_OBSERVER_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup logic
    await startup_event()
    app.state.manual_schedule_observer_task = asyncio.create_task(
        _observe_manual_schedule_requests(app.state.temporal_client_adapter),
        name="manual-schedule-observer",
    )
    from moonmind.omnigent.settings import build_omnigent_gate

    if build_omnigent_gate().enabled:
        app.state.omnigent_bootstrap_reconciliation_task = asyncio.create_task(
            _maintain_omnigent_bootstrap_reconciliation(),
            name="omnigent-bootstrap-reconciliation",
        )
        app.state.omnigent_inventory_task = asyncio.create_task(
            _maintain_omnigent_inventory(), name="omnigent-inventory-refresh"
        )
    try:
        yield
    finally:
        maintenance_tasks = [
            task
            for name in (
                "omnigent_bootstrap_reconciliation_task",
                "omnigent_inventory_task",
                "manual_schedule_observer_task",
            )
            if (task := getattr(app.state, name, None)) is not None
        ]
        for task in maintenance_tasks:
            task.cancel()
        await asyncio.gather(*maintenance_tasks, return_exceptions=True)
        # The pooled Omnigent HTTP/SSE transport lives for the process, so
        # this process closes it (MoonLadderStudios/MoonMind#3878).
        from moonmind.omnigent.production import close_omnigent_transport_pool

        await close_omnigent_transport_pool()


app = FastAPI(
    title="MoonMind API",
    description=(
        "API for MoonMind - LLM-powered documentation search and chat interface. "
        "The operator interface uses transport and trusted-ingress admission. "
        "Application-account login is retired. Machine and provider credentials "
        "remain scoped to their owning endpoints."
    ),
    version="0.1.0",
    docs_url="/openapi",
    openapi_url="/openapi.json",
    lifespan=lifespan,
)
instrument_fastapi(app)

# Setup templates
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")
STATIC_DIR = os.path.join(BASE_DIR, "static")
DASHBOARD_STATIC_DIST_DIR = resolve_dashboard_dist_root()

templates = Jinja2Templates(directory=TEMPLATES_DIR)

# Mount the dashboard's Vite output separately so compose bind mounts of
# /app/api_service do not hide the image-baked fallback bundle.
if DASHBOARD_STATIC_DIST_DIR.is_dir():
    app.mount(
        "/static/workflow_console/dist",
        DashboardStaticFiles(directory=str(DASHBOARD_STATIC_DIST_DIR)),
        name="workflow-console-dist",
    )

# Mount static files directory (optional, if you have CSS/JS files). Create the
# static directory if it doesn't exist, or ensure your deployment process does.
if not os.path.exists(STATIC_DIR):
    os.makedirs(STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# Healthz router
health_router = APIRouter()

_api_start_time = time.monotonic()

# API-process startup code identity (MoonLadderStudios/MoonMind#4224): recorded
# once at import so /healthz can report stale_code when a host git pull
# rewrites the bind-mounted sources under a long-lived API process.
try:
    from moonmind.workflows.temporal.worker_code_identity import (
        record_worker_startup_identity as _record_api_code_identity,
    )

    # Record through the shared process-wide startup identity so
    # current_worker_code_revision() (used for AgentRun/UserWorkflow
    # metadata) reports this process's actual import-time identity instead
    # of lazily resolving a possibly newer on-disk checkout.
    _API_STARTUP_CODE_IDENTITY = _record_api_code_identity()
except Exception:  # pragma: no cover - best-effort startup snapshot
    _API_STARTUP_CODE_IDENTITY = None


@health_router.get("/healthz")
async def health_check():
    """Health endpoint with database probe and distinguishable auth readiness."""
    uptime = int(time.monotonic() - _api_start_time)
    try:
        async with get_async_session_context() as session:
            await session.execute(text("SELECT 1"))
        db_status = "connected"
        db_reachable = True
    except Exception:
        db_status = "unreachable"
        db_reachable = False
    conversion = getattr(app.state, "single_user_conversion", None) or {}
    migration_required = not bool(conversion.get("published"))
    readiness = {
        "auth_readiness": "conversion_required" if migration_required else "ready",
        "operator_admission_ready": bool(
            getattr(app.state, "operator_admission_ready", False)
        ),
    }
    # Worker code freshness (MoonLadderStudios/MoonMind#4224): compare the
    # API process's startup-recorded identity and each reachable worker's
    # /readyz identity with the checkout on disk. A host `git pull` alone is
    # not a deployment — stale workers must be restarted before new runs are
    # admitted (see docs/Steps/DockerComposeUpdateSystem.md).
    code_freshness: dict[str, Any] = {}
    try:
        from moonmind.workflows.temporal.worker_code_identity import (
            UNKNOWN as _CODE_UNKNOWN,
        )
        from moonmind.workflows.temporal.worker_code_identity import (
            WorkerCodeIdentity as _WorkerCodeIdentity,
        )
        from moonmind.workflows.temporal.worker_code_identity import (
            collect_worker_code_freshness,
            evaluate_worker_freshness,
            readiness_urls_from_env,
            resolve_checkout_code_identity,
        )

        checkout = await asyncio.to_thread(resolve_checkout_code_identity)
        if _API_STARTUP_CODE_IDENTITY is not None:
            api_freshness = evaluate_worker_freshness(
                name="api",
                startup=_API_STARTUP_CODE_IDENTITY,
                current=checkout,
            )
        else:
            # No startup snapshot (import-time failure): report unknown, never
            # healthy — there is no evidence the modules match the checkout.
            api_freshness = evaluate_worker_freshness(
                name="api",
                startup=_WorkerCodeIdentity(
                    revision=None, digest=None, source=_CODE_UNKNOWN
                ),
                current=checkout,
            )
        code_freshness["api"] = api_freshness.to_payload()
        workers = [
            item.to_payload()
            for item in await asyncio.to_thread(
                collect_worker_code_freshness,
                readiness_urls_from_env(),
                current=checkout,
            )
        ]
        code_freshness["workers"] = workers
        stale = [
            item for item in [api_freshness.to_payload(), *workers]
            if item.get("status") == "stale"
        ]
        if stale:
            code_freshness["reasonCode"] = "stale_code"
            code_freshness["staleCode"] = [
                {
                    "worker": item.get("worker"),
                    "startupRevision": item.get("startupRevision"),
                    "currentRevision": item.get("currentRevision"),
                }
                for item in stale
            ]
    except Exception as exc:
        logger.warning("Worker code freshness probe degraded: %s", exc)
    body = {
        "status": "ok" if db_reachable and not migration_required else "degraded",
        "db": db_status,
        "uptime_seconds": uptime,
        **readiness,
    }
    if code_freshness:
        body["workerCodeFreshness"] = code_freshness
    conversion = _single_user_conversion_status(
        getattr(app.state, "single_user_conversion", None)
    )
    if conversion is not None:
        body["singleUserConversion"] = conversion
    if not db_reachable or migration_required:
        return JSONResponse(status_code=503, content=body)
    return body


@app.get("/", include_in_schema=False)
async def docs_redirect() -> RedirectResponse:
    """Redirect root path to the dashboard."""
    return RedirectResponse(url="/workflows")


app.include_router(health_router, tags=["health"])
app.include_router(omnigent_sign_in_router)

# Include workflow-oriented and operational routers.
app.include_router(mcp_tools_router)
app.include_router(container_jobs_router)
app.include_router(provider_profiles_router, prefix="/api/v1")
app.include_router(omnigent_agent_profiles_router)
app.include_router(oauth_sessions_router, prefix="/api/v1")
app.include_router(secrets_router, prefix="/api/v1/secrets")
app.include_router(
    repository_connections_router, prefix="/api/v1/repository-connections"
)
app.include_router(github_event_webhook_router)
app.include_router(settings_router, prefix="/api/v1")
app.include_router(proxy_router, prefix="/api/v1")
app.include_router(system_operations_router)
app.include_router(deployment_operations_router)
app.include_router(executions_router)
app.include_router(issue_lifecycle_router)

app.include_router(recurring_workflows_router)
app.include_router(agent_runs_router, prefix="/api")
app.include_router(session_resources_router, prefix="/api")
app.include_router(omnigent_bridge_router, prefix=OMNIGENT_BRIDGE_MOUNT_PATH)
app.include_router(
    omnigent_workflow_chat_router, prefix=WORKFLOW_CHAT_BINDINGS_MOUNT_PATH
)
# Serve the native Omnigent web app through MoonMind-scoped routes
# (MoonLadderStudios/MoonMind#3638). The browser loads native UI assets and all
# application traffic exclusively through this binding-scoped mount.
app.include_router(native_ui_router, prefix=NATIVE_UI_MOUNT_PATH)
app.include_router(omnigent_catalog_router)
app.include_router(omnigent_policies_router)
app.include_router(omnigent_session_timeline_router)
app.include_router(omnigent_bootstrap_router)
app.include_router(workflow_console_router)
app.include_router(presets_router)
app.include_router(temporal_artifacts_router)
# Every product router uses the shared instance admission boundary. Provider
# OAuth and scoped machine endpoints retain their own authorities.


def _resolve_cors_allowed_origins() -> list[str]:
    """Resolve explicit credentialed CORS origins (#4121 req 5).

    Credentialed browsers must enumerate trusted origins explicitly via
    ``MOONMIND_CORS_ALLOWED_ORIGINS`` (comma separated) and/or
    ``MOONMIND_PUBLIC_BASE_URL`` (its scheme://host[:port] origin). A
    configured ``"*"`` with credentials fails closed at startup rather
    than silently allowing any site to issue credentialed mutations.
    """
    from urllib.parse import urlsplit

    from moonmind.security.operator_admission import resolve_credentialed_cors_origins

    raw = os.environ.get("MOONMIND_CORS_ALLOWED_ORIGINS", "")
    explicit = [part.strip() for part in raw.split(",") if part.strip()]
    public_base = os.environ.get("MOONMIND_PUBLIC_BASE_URL", "").strip()
    if public_base:
        try:
            parts = urlsplit(public_base)
            if parts.scheme and parts.hostname:
                port = f":{parts.port}" if parts.port else ""
                explicit.append(f"{parts.scheme}://{parts.hostname}{port}")
        except ValueError:
            # Invalid port in MOONMIND_PUBLIC_BASE_URL: base-URL validation
            # in lifespan startup reports the misconfiguration; CORS simply
            # skips deriving an origin from it here.
            pass
    if any(origin == "*" for origin in explicit):
        raise RuntimeError(
            "MOONMIND_CORS_ALLOWED_ORIGINS cannot be '*' with credentialed "
            "requests: enumerate explicit trusted origins for "
            "cookie-authenticated browsers (#4121)."
        )
    return resolve_credentialed_cors_origins(explicit, allow_credentials=True)

add_response_compression(app)

app.add_middleware(
    CORSMiddleware,
    # #4121: credentialed wildcard CORS ("*" + allow_credentials) would let
    # any site issue credentialed cross-origin cookie mutations. Resolve
    # explicit trusted origins from MOONMIND_CORS_ALLOWED_ORIGINS (comma
    # separated) plus MOONMIND_PUBLIC_BASE_URL; wildcard is only honored
    # for non-credentialed deployments.
    allow_origins=_resolve_cors_allowed_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)


async def reconcile_provider_profile_isolation_at_startup():
    """#3821: bounded startup reconciliation of launch-safety isolation policy.

    Normalizes order-equivalent derived values, preserves intentional legacy
    custom behavior, and flags unsafe profiles for repair via readiness
    diagnostics. It needs only the database, so it runs even when Temporal is
    unreachable, and it never fails startup.
    """
    from api_service.db.base import get_async_session_context

    try:
        from api_service.services.provider_profile_service import (
            reconcile_provider_profile_isolation_policies,
        )

        async with get_async_session_context() as session:
            await reconcile_provider_profile_isolation_policies(session=session)
            await session.commit()
    except Exception as exc:  # pragma: no cover - bounded startup reconciliation
        logger.warning(
            "Provider profile isolation reconciliation deferred: %s",
            exc,
        )


async def ensure_provider_profile_managers_started(temporal: TemporalClientAdapter):
    """Ensure ProviderProfileManager workflows are running for all distinct runtime families."""
    from sqlalchemy import select
    from temporalio.exceptions import WorkflowAlreadyStartedError

    from api_service.db.base import get_async_session_context
    from api_service.db.models import ManagedAgentProviderProfile
    from moonmind.workflows.temporal.activity_catalog import get_workflow_task_queue
    from moonmind.workflows.temporal.workflows.provider_profile_manager import (
        WORKFLOW_NAME,
        ProviderProfileManagerInput,
        workflow_id_for_runtime,
    )

    logger.info("Ensuring ProviderProfileManager workflows are started...")
    try:
        async with get_async_session_context() as session:
            stmt = select(ManagedAgentProviderProfile.runtime_id).distinct()
            result = await session.execute(stmt)
            runtime_ids = result.scalars().all()

        if not runtime_ids:
            logger.info(
                "No managed agent provider profiles found. Skipping ProviderProfileManager startup."
            )
            return

        temporal_client = await temporal.get_client()

        for runtime_id in runtime_ids:
            workflow_id = workflow_id_for_runtime(runtime_id)
            try:
                await temporal_client.start_workflow(
                    WORKFLOW_NAME,
                    ProviderProfileManagerInput(runtime_id=runtime_id),
                    id=workflow_id,
                    task_queue=get_workflow_task_queue(),
                )
                logger.info(f"Started ProviderProfileManager for runtime: {runtime_id}")
            except WorkflowAlreadyStartedError:
                logger.debug(
                    f"ProviderProfileManager already running for runtime: {runtime_id}"
                )
            except Exception as e:
                logger.error(
                    f"Failed to start ProviderProfileManager for {runtime_id}: {e}",
                    exc_info=True,
                )

            try:
                from api_service.services.provider_profile_service import (
                    sync_provider_profile_manager,
                )

                async with get_async_session_context() as session:
                    await sync_provider_profile_manager(
                        session=session,
                        runtime_id=runtime_id,
                        temporal_client_adapter=temporal,
                    )
                logger.debug(f"Synced ProviderProfileManager for runtime: {runtime_id}")
            except Exception as e:
                logger.error(
                    f"Failed to sync ProviderProfileManager for {runtime_id}: {e}",
                    exc_info=True,
                )
    except Exception as e:
        logger.error(
            f"Error ensuring ProviderProfileManager workflows: {e}", exc_info=True
        )


async def ensure_managed_session_reconcile_schedule_started(
    temporal: TemporalClientAdapter,
) -> None:
    """Best-effort startup install for the managed-session reconcile schedule."""

    try:
        schedule_id = await temporal.ensure_managed_session_reconcile_schedule(
            enabled=True
        )
    except Exception:
        logger.warning(
            "Failed to ensure managed session reconcile schedule during API startup",
            exc_info=True,
        )
        return
    logger.info(
        "Ensured managed session reconcile schedule during API startup: %s",
        schedule_id,
    )


async def ensure_managed_runtime_workspace_cleanup_schedule_started(
    temporal: TemporalClientAdapter,
) -> None:
    """Best-effort startup install for the retained-state janitor schedule."""
    from moonmind.workflows.temporal.runtime.cleanup import ManagedRuntimeCleanupConfig

    config = ManagedRuntimeCleanupConfig.from_env()

    try:
        schedule_id = await temporal.ensure_managed_runtime_workspace_cleanup_schedule(
            enabled=config.enabled
        )
    except Exception:
        logger.warning(
            "Failed to ensure managed runtime workspace cleanup schedule during API "
            "startup: janitor_enabled=%s schedule_enabled=%s dry_run=%s",
            config.enabled,
            config.enabled,
            config.dry_run,
            exc_info=True,
        )
        return
    logger.info(
        "Managed runtime cleanup startup reconciliation: schedule_id=%s "
        "janitor_enabled=%s schedule_enabled=%s dry_run=%s "
        "workspace_retention_days=%s artifact_retention_days=%s "
        "record_retention_days=%s grace_seconds=%s max_delete_paths=%s "
        "max_delete_bytes=%s",
        schedule_id,
        config.enabled,
        config.enabled,
        config.dry_run,
        config.workspace_retention.days,
        config.artifact_retention.days,
        config.record_retention.days if config.record_retention else None,
        int(config.grace.total_seconds()),
        config.max_delete_paths,
        config.max_delete_bytes,
    )


async def ensure_omnigent_oauth_host_janitor_schedule_started(
    temporal: TemporalClientAdapter,
) -> None:
    """Register host cleanup; the API observer retries deferred registration."""

    try:
        async with asyncio.timeout(25):
            await temporal.ensure_omnigent_oauth_host_janitor_schedule(enabled=True)
        app.state.omnigent_host_janitor_schedule_ready = True
    except Exception:
        # This boundary can surface credential-derived provider errors. Keep
        # registration observable without logging the exception or credentials.
        app.state.omnigent_host_janitor_schedule_ready = False
        logger.warning(
            "Omnigent host janitor schedule registration deferred; API observer will retry"
        )
        return
    logger.info("Ensured Omnigent OAuth host janitor schedule")


async def _ensure_github_claim_recovery_schedule(temporal: TemporalClientAdapter) -> None:
    """The existing API schedule observer retries transient startup failures."""

    try:
        async with asyncio.timeout(25):
            await temporal.ensure_github_issue_reconcile_schedule(enabled=True)
        app.state.github_claim_recovery_schedule_ready = True
    except Exception:
        app.state.github_claim_recovery_schedule_ready = False
        logger.warning("Automatic GitHub claim recovery registration deferred; API observer will retry")


async def ensure_recurring_workflow_schedules_reconciled(
    temporal: TemporalClientAdapter,
) -> None:
    """Best-effort repair for persisted recurring workflow Temporal schedules."""
    from api_service.db.base import get_async_session_context
    from api_service.services.recurring_workflows_service import (
        RecurringWorkflowsService,
    )

    await _ensure_github_claim_recovery_schedule(temporal)

    try:
        async with get_async_session_context() as session:
            reconciled = await RecurringWorkflowsService(
                session,
                temporal_client_adapter=temporal,
            ).reconcile_schedules(limit=500)
    except Exception:
        logger.warning(
            "Failed to reconcile recurring workflow schedules during API startup",
            exc_info=True,
        )
        return
    logger.info(
        "Reconciled recurring workflow schedules during API startup: count=%s",
        reconciled,
    )


def _install_account_usage_dispatcher(temporal: TemporalClientAdapter) -> None:
    """Collect provider account usage over the process's Temporal client."""
    from api_service.services.provider_account_usage import (
        install_account_usage_dispatcher,
    )
    from api_service.services.provider_account_usage_collection import (
        TemporalAccountUsageDispatcher,
    )

    install_account_usage_dispatcher(
        TemporalAccountUsageDispatcher(client_factory=temporal.get_client)
    )


def _register_settings_change_subscribers(temporal: TemporalClientAdapter) -> None:
    """Wire the default SettingsChangePublisher subscribers once per process.

    Production wiring attaches concrete hooks so worker_reload / next_launch
    apply modes drive observable cross-process side effects (Temporal signals,
    structured broadcast log) beyond the in-process intent ledgers.
    """

    try:
        from api_service.services.settings_change_hooks import (
            make_operational_mode_hook,
            make_provider_profile_refresh_hook,
            make_worker_reload_broadcast_hook,
        )
        from api_service.services.settings_change_subscribers import (
            register_default_subscribers,
        )

        worker_reload_logger = logging.getLogger(
            "api_service.settings_change.worker_reload_broadcast"
        )
        operational_logger = logging.getLogger(
            "api_service.settings_change.operational_mode"
        )

        async def _structured_worker_reload_broadcaster(payload: dict) -> None:
            # Records a structured INFO event that ops dashboards and worker
            # health scrapers can observe out-of-process. Real cross-host
            # broadcast (Redis, Temporal control workflow, etc.) can be plugged
            # in by replacing this callable.
            worker_reload_logger.info(
                "settings.worker_reload_broadcast",
                extra={"settings_worker_reload_broadcast": payload},
            )

        async def _structured_operational_mode_handler(payload: dict) -> None:
            operational_logger.info(
                "settings.operational_mode_change",
                extra={"settings_operational_mode_change": payload},
            )

        register_default_subscribers(
            worker_on_reload=make_worker_reload_broadcast_hook(
                broadcaster=_structured_worker_reload_broadcaster,
            ),
            provider_profile_on_refresh=make_provider_profile_refresh_hook(
                temporal_client_provider=temporal.get_client,
            ),
            operational_on_refresh=make_operational_mode_hook(
                handler=_structured_operational_mode_handler,
            ),
        )
    except Exception as exc:  # noqa: BLE001 — defensive at startup
        logger.warning(
            "Failed to register default settings change subscribers: %s",
            exc,
        )


def _assert_omnigent_configuration_is_current() -> None:
    """Fail fast (or warn) on obsolete configuration.

    Source issues: MoonLadderStudios/MoonMind#3835 required work section 10,
    MoonLadderStudios/MoonMind#5341. A retired environment name must never be
    silently ignored: during its deprecation window the operator gets an
    actionable warning naming the replacement, and after removal startup is
    rejected outright.

    MoonLadderStudios/MoonMind#3955 additionally detects a retired embedded
    transport selection here: the deployment still boots so in-flight
    sessions drain, but the operator gets an actionable warning naming the
    supported proxy alternative (new admission is rejected at the API
    boundary).

    The API is one of several separately restartable consumers, so it invokes
    the shared check rather than owning its own copy.
    """

    from moonmind.config.obsolete_configuration import (
        enforce_obsolete_configuration_at_startup,
    )

    enforce_obsolete_configuration_at_startup(logger, env=os.environ)
    try:
        from moonmind.omnigent.bridge_config import (
            BridgeConfigError,
            embedded_transport_retirement_notice,
            resolve_bridge_config,
            retired_capture_setting_notice,
        )

        bridge_config = resolve_bridge_config()
        notice = embedded_transport_retirement_notice(bridge_config)
        capture_notice = retired_capture_setting_notice(bridge_config)
    except BridgeConfigError as exc:
        # An unreadable/invalid bridge document is already a hard failure at
        # router import; startup detection must not add a second crash path.
        logger.warning("Omnigent bridge configuration could not be resolved: %s", exc)
        return
    if notice:
        logger.warning("Retired Omnigent transport selected: %s", notice)
    if capture_notice:
        logger.warning("Retired Omnigent bridge setting: %s", capture_notice)


async def startup_event():
    """Defines the application's startup events."""
    logger.info("Executing application startup events...")
    # Initialize state object if it doesn't exist
    if not hasattr(app, "state"):
        # In modern FastAPI, `app.state` exists by default, but this is a safeguard.
        from starlette.datastructures import State

        app.state = State()

    _assert_omnigent_configuration_is_current()
    await _initialize_operator_admission(app)
    # The process's one Temporal client. Building the adapter opens no
    # connection; the bounded attempt below connects it, routes receive it
    # through get_temporal_client_adapter, and background work receives it as
    # an argument.
    temporal = app.state.temporal_client_adapter = TemporalClientAdapter()
    _install_account_usage_dispatcher(temporal)
    _register_settings_change_subscribers(temporal)
    # Single-user (#4346): conversion eligibility runs before the
    # deployment preset seed sync. The sync creates instance presets with
    # created_by=None, and evaluating the guard first keeps those
    # deployment-owned rows from ever gating the cutover; the unowned
    # probe additionally excludes seed-stamped rows on later restarts.
    app.state.single_user_conversion = await _run_guarded_single_user_upgrade()
    await _sync_preset_seed_catalog()
    # Provider defaults are input authority for the Omnigent bootstrap. Seed
    # them before the first reconciliation pass so a fresh restart can validate
    # and advertise the credentialless OpenCode Zen route immediately.
    await seed_provider_profiles()
    # Omnigent reconciliation belongs to the lifespan-owned background task.
    # Image resolution, provider validation and qualification can wait on
    # external services or leases held by active workflows. None may hold the
    # HTTP listener closed; execution admission still requires their evidence.
    await _sync_env_managed_secrets()
    await _sweep_secret_invalidation_outbox()
    # The guarded upgrade already ran (and logged its decision) before the
    # preset seed sync above. Neither it nor the read-only guard is repeated
    # here: re-reading retained history only held the listener closed.
    # MoonLadderStudios/MoonMind#3955 retired the experimental embedded host
    # transport: startup no longer runs an embedded host-auth preflight or
    # gates on it. Proxy mode is the only supported transport; retained
    # embedded sessions drain through the janitor-owned terminal-cleanup
    # probes after startup instead of blocking it.

    await reconcile_provider_profile_isolation_at_startup()
    # One bounded connect attempt covers every Temporal step below, so an
    # outage costs one timeout rather than one per step.
    if await temporal_reachable(
        temporal,
        deferred=(
            "Skipped startup Temporal setup (ProviderProfileManager workflows, "
            "managed session reconcile, workspace cleanup and recurring schedule "
            "repair); the schedule observer retries host janitor and GitHub claim "
            f"recovery registration every {_SCHEDULE_OBSERVER_INTERVAL_SECONDS} s."
        ),
    ):
        await ensure_provider_profile_managers_started(temporal)
        await ensure_managed_session_reconcile_schedule_started(temporal)
        await ensure_managed_runtime_workspace_cleanup_schedule_started(temporal)
        await ensure_omnigent_oauth_host_janitor_schedule_started(temporal)
        await ensure_recurring_workflow_schedules_reconciled(temporal)
    else:
        app.state.omnigent_host_janitor_schedule_ready = False
        app.state.github_claim_recovery_schedule_ready = False
    logger.info("Application startup events completed.")


async def _sync_preset_seed_catalog() -> None:
    """Ensure YAML-backed default task presets exist in the catalog."""

    if not settings.feature_flags.preset_catalog:
        return
    if not _PRESET_SEED_DIR.exists():
        logger.info(
            "Preset seed sync skipped: seed directory missing at %s",
            _PRESET_SEED_DIR,
        )
        return

    try:
        async with get_async_session_context() as session:
            service = PresetCatalogService(session)
            result = await service.sync_seed_templates(seed_dir=_PRESET_SEED_DIR)
    except (OperationalError, ProgrammingError) as exc:
        logger.warning(
            "Preset seed sync skipped because preset tables are unavailable: %s",
            exc,
        )
        return
    except Exception as exc:
        logger.warning("Preset seed sync failed: %s", exc, exc_info=True)
        return

    if result.created or result.updated:
        logger.info(
            "Preset seeds synchronized from %s (created=%s updated=%s).",
            _PRESET_SEED_DIR,
            result.created,
            result.updated,
        )
