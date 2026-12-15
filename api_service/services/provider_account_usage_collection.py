"""Production account-usage dispatcher: one collection workflow per attempt.

The coordinating service stays in this process; dispatch only starts
``MoonMind.ProviderAccountUsageCollection`` on the workflow fleet and returns.
Credential access, owner requests and idle probes run in worker activities
under the credential authority that workflow acquires, so the API never runs a
CLI or mounts an OAuth home. A runtime/provider with no registered collector
reports ``not_supported``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import timedelta
from typing import Any

from api_service.services.provider_account_usage import (
    AccountUsageProfileRef,
    CollectionRequest,
    DispatchResult,
    ProviderAccountUsageService,
)
from moonmind.provider_profiles.account_usage import (
    RefreshOutcome,
    RefreshTrigger,
)
from moonmind.provider_profiles.usage_collection import (
    UsageCollectorRegistry,
    default_usage_collectors,
)

#: Bounds one attempt's workflow end to end, including cleanup and release.
_EXECUTION_TIMEOUT = timedelta(minutes=15)
_SCHEDULE_CATALOG_WAIT_SECONDS = 15
logger = logging.getLogger(__name__)


class TemporalAccountUsageDispatcher:
    def __init__(
        self,
        *,
        collectors: UsageCollectorRegistry | None = None,
        client_factory: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        self._collectors = collectors or default_usage_collectors()
        self._client_factory = client_factory
        self._adapter: Any = None

    def supports(self, profile: AccountUsageProfileRef | CollectionRequest) -> bool:
        return self._collectors.get(profile.runtime_id, profile.provider_id) is not None

    async def _client(self) -> Any:
        if self._client_factory is not None:
            return await self._client_factory()
        if self._adapter is None:
            from moonmind.workflows.temporal.client import TemporalClientAdapter

            self._adapter = TemporalClientAdapter()
        return await self._adapter.get_client()

    async def dispatch(self, request: CollectionRequest) -> DispatchResult:
        from temporalio.common import (
            SearchAttributeKey,
            SearchAttributePair,
            TypedSearchAttributes,
        )
        from temporalio.exceptions import WorkflowAlreadyStartedError

        from moonmind.workflows.temporal.activity_catalog import get_workflow_task_queue
        from moonmind.workflows.temporal.workflows.provider_account_usage import (
            WORKFLOW_NAME,
            workflow_id_for_attempt,
        )

        if not self.supports(request):
            return DispatchResult.NOT_SUPPORTED
        client = await self._client()
        try:
            await client.start_workflow(
                WORKFLOW_NAME,
                {
                    "profile_id": request.profile_id,
                    "credential_generation": request.credential_generation,
                    "provider_id": request.provider_id,
                    "runtime_id": request.runtime_id,
                    "attempt_id": request.attempt_id,
                    "trigger": request.trigger,
                    "deadline_at": request.deadline_at.isoformat(),
                },
                id=workflow_id_for_attempt(request.profile_id, request.attempt_id),
                task_queue=get_workflow_task_queue(),
                execution_timeout=_EXECUTION_TIMEOUT,
                # The run has no API record, so these are the only record of
                # whose credential home it may read (``workflow_owner_id``).
                search_attributes=TypedSearchAttributes(
                    [
                        SearchAttributePair(
                            SearchAttributeKey.for_keyword("mm_owner_type"), "user"
                        ),
                        SearchAttributePair(
                            SearchAttributeKey.for_keyword("mm_owner_id"),
                            request.owner_id,
                        ),
                    ]
                ),
            )
        except WorkflowAlreadyStartedError:
            # A retried dispatch of the same attempt; it is already collecting.
            pass
        return DispatchResult.DISPATCHED


async def refresh_schedule_model_catalog(
    session: Any, profile: Any, parameters: Mapping[str, Any]
) -> None:
    """Give an automatic Codex OAuth tier a fresh observation before admission.

    Reuse the existing idle probe and its credential lease. A busy account or
    probe outage keeps the available evidence and the exact launch check.
    """
    if (
        getattr(profile, "runtime_id", None) != "codex_cli"
        or profile.provider_id != "openai"
        or getattr(profile, "credential_source", None) != "oauth_volume"
        or not profile.enabled
    ):
        return

    from moonmind.omnigent.bootstrap.provider_revalidation import (
        evidence_observation_is_current,
    )
    from moonmind.provider_profiles.model_families import catalog_rows_from_evidence
    from moonmind.workflows.executions.model_resolver import (
        ModelTierFamilyUnavailableError,
        resolve_recorded_selection,
    )

    def has_current_catalog() -> bool:
        evidence = profile.model_catalog_evidence_json
        return (
            bool(catalog_rows_from_evidence(evidence))
            and evidence.get("credentialGeneration") == profile.credential_generation
            and evidence_observation_is_current(evidence)
        )

    if has_current_catalog():
        return
    try:
        selected = resolve_recorded_selection(parameters, profile=profile)
    except ModelTierFamilyUnavailableError:
        # An old catalog cannot establish that a family is still unavailable.
        pass
    except ValueError:
        # The admission owner reports invalid authored selections.
        return
    else:
        if selected.model_mode != "automatic":
            return

    from api_service.db.base import async_session_maker
    from moonmind.workflows.temporal.workflows.provider_account_usage import (
        workflow_id_for_attempt,
    )

    profile_id = profile.profile_id
    dispatcher = TemporalAccountUsageDispatcher()
    try:
        async with asyncio.timeout(_SCHEDULE_CATALOG_WAIT_SECONDS):
            # Account usage owns its own commits. Do not commit task inputs
            # or schedule authority while waiting for an observation.
            while True:
                async with async_session_maker() as observation_session:
                    [refresh] = await ProviderAccountUsageService(
                        observation_session, dispatcher=dispatcher
                    ).request_refresh([profile_id], trigger=RefreshTrigger.MODEL_CATALOG)
                if (
                    refresh.outcome == RefreshOutcome.DEFERRED_BUSY
                    and refresh.retry_after_seconds == 1
                ):
                    await asyncio.sleep(1)
                    await session.refresh(
                        profile,
                        attribute_names=["model_catalog_evidence_json", "credential_generation"],
                    )
                    if has_current_catalog():
                        break
                    continue
                if refresh.outcome == RefreshOutcome.ACCEPTED and refresh.request_id:
                    client = await dispatcher._client()
                    handle = client.get_workflow_handle(
                        workflow_id_for_attempt(profile_id, refresh.request_id)
                    )
                    await handle.result()
                break
    except Exception as exc:  # noqa: BLE001 - the refresh is advisory
        logger.warning(
            "Schedule model catalog refresh did not complete for profile %s: %s",
            profile_id,
            type(exc).__name__,
        )
    # Even a timed-out wait may have published evidence. A usage observation
    # shared across same-account profiles never supplies a peer's catalog here.
    await session.refresh(
        profile, attribute_names=["model_catalog_evidence_json", "credential_generation"]
    )


__all__ = ["TemporalAccountUsageDispatcher", "refresh_schedule_model_catalog"]
