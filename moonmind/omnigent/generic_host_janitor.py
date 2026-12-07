"""Recovery scanner for abandoned generic Omnigent host bindings.

Reconciles whether each abandoned binding's container exists and whether it
stopped, then drives ordinary cleanup of stopped or orphaned containers, host
leases, temporary credentials, and run-owned storage. A live container retains
its lifecycle ownership. Each binding gets its own time budget inside the pass
deadline, so one slow drain or workspace save cannot stop the rest of the pass.
A failure is logged with its original exception. A binding whose owner has
closed also gets the failure code, written within a short allowance so a
stalled store cannot hold up the pass. It never reconciles whether a calculated
machine resource budget is trustworthy: there is no automatic resource
accounting, only fixed per-container limits enforced directly by Docker and the
host-count admission in ``moonmind.omnigent.host_capacity``.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from moonmind.omnigent.runtime_bindings import (
    cleanup_failure_code,
    record_cleanup_failure,
)

logger = logging.getLogger(__name__)

_RUNTIME_BINDING_CONFLICT = "OMNIGENT_RUNTIME_BINDING_CONFLICT"


async def temporal_owner_has_closed(binding):
    """Stale heartbeats are not authority to steal a paused/retrying run."""
    from temporalio.client import WorkflowExecutionStatus
    from moonmind.config.settings import settings
    from moonmind.workflows.temporal.client import get_temporal_client
    owner = (binding.phaseResults or {}).get("owner", {})
    if not all(owner.get(key) for key in ("namespace", "workflowId", "runId")):
        return None
    client = await get_temporal_client(settings.temporal.address, owner["namespace"])
    execution = await client.get_workflow_handle(owner["workflowId"], run_id=owner["runId"]).describe()
    if execution.status == WorkflowExecutionStatus.CONTINUED_AS_NEW:
        return None  # The successor, rather than this stale binding, owns recovery.
    return execution.status not in (None, WorkflowExecutionStatus.RUNNING)


async def list_profile_host_consumers(
    provider_profile_ref: str, *, runtime_bindings: Any, host_leases: Any
) -> list[Any]:
    """Read durable hosts that can still mount this Profile's credential home."""
    bindings = await runtime_bindings.list_recoverable(
        stale_before=datetime.now(UTC) + timedelta(days=1)
    )
    consumers = []
    for binding in bindings:
        if (
            not any(
                isinstance(lease, dict)
                and lease.get("providerProfileRef") == provider_profile_ref
                for lease in binding.providerLeases.values()
            )
            or not binding.hostLeaseRef
        ):
            continue
        host_lease = await host_leases.get(binding.hostLeaseRef)
        if host_lease is not None and host_lease.status != "cleaned":
            consumers.append(binding)
    return consumers


class GenericOmnigentHostJanitor:

    def __init__(
        self,
        *,
        host_leases: Any,
        runtime_bindings: Any,
        realizer: Any,
        stale_after_seconds: int = 300,
        owner_has_closed: Any = temporal_owner_has_closed,
        binding_budget_seconds: float = 120,
        pass_budget_seconds: float = 150,
        failure_record_budget_seconds: float = 10,
    ) -> None:
        self._host_leases = host_leases
        self._runtime_bindings = runtime_bindings
        self._realizer = realizer
        self._stale_after = stale_after_seconds
        self._owner_has_closed = owner_has_closed
        self._binding_budget = binding_budget_seconds
        self._pass_budget = pass_budget_seconds
        self._failure_record_budget = failure_record_budget_seconds

    async def run(self) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + self._pass_budget
        stale_before = datetime.now(UTC) - timedelta(seconds=self._stale_after)
        failures: list[dict[str, str]] = []
        snapshots = []
        for name, repository in (
            ("runtimeBindings", self._runtime_bindings),
            ("hostLeases", self._host_leases),
        ):
            try:
                async with asyncio.timeout_at(deadline):
                    snapshot = await repository.list_recoverable(
                        stale_before=stale_before
                    )
            except Exception as exc:
                logger.warning(
                    "Generic host janitor could not list recoverable %s",
                    name,
                    exc_info=exc,
                )
                snapshot = []
                failures.append({"stage": name, "reason": cleanup_failure_code(exc)})
            snapshots.append(snapshot)
        bindings, leases = snapshots
        outcomes: Counter[str] = Counter()
        examined_bindings = {binding.bindingId for binding in bindings}
        work = [
            ({"runtimeBindingId": binding.bindingId}, binding.bindingId, binding)
            for binding in bindings
        ] + [
            ({"hostLeaseRef": lease.leaseRef}, lease.runtimeBindingId, None)
            for lease in leases
            if lease.runtimeBindingId not in examined_bindings
        ]
        for subject, binding_id, binding in work:
            outcome = await self._reconcile_one(
                subject, binding_id, binding, deadline=deadline
            )
            if isinstance(outcome, dict):
                failures.append(outcome)
            else:
                outcomes[outcome] += 1
        if outcomes["deferred"]:
            # Unreached bindings keep their stale heartbeat for the next pass.
            logger.warning(
                "Generic host janitor pass deadline deferred %d bindings",
                outcomes["deferred"],
            )
        return {
            "examined": len(bindings) + len(leases),
            "runtimeBindingsExamined": len(bindings),
            "hostLeasesExamined": len(leases),
            "reconciled": outcomes["reconciled"],
            "conflicts": outcomes["conflict"],
            "deferred": outcomes["deferred"],
            "failures": failures,
        }

    async def _reconcile_one(
        self,
        subject: dict[str, str],
        binding_id: str,
        binding: Any | None,
        *,
        deadline: float,
    ) -> str | dict[str, str]:
        """Reconcile one binding within its own budget.

        Returns ``reconciled``, ``conflict`` or ``deferred``, or the failure
        entry for the pass result.
        """

        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return "deferred"
        owner_closed = False
        try:
            async with asyncio.timeout(min(self._binding_budget, remaining)):
                if binding is None:
                    binding = await self._runtime_bindings.get(binding_id)
                    if binding is None:
                        logger.warning(
                            "Generic host janitor found host lease %s without "
                            "its runtime binding %s",
                            subject.get("hostLeaseRef"),
                            binding_id,
                        )
                        return {**subject, "reason": "runtime_binding_missing"}
                if await self._owner_has_closed(binding) is not True:
                    return "conflict"
                owner_closed = True
                await self._realizer.reconcile(
                    binding.executionPlanRef, binding.bindingId
                )
        except Exception as exc:
            code = cleanup_failure_code(exc)
            if code == _RUNTIME_BINDING_CONFLICT:
                return "conflict"
            logger.warning(
                "Generic host janitor could not reconcile runtime binding %s (%s)",
                binding_id,
                code,
                exc_info=exc,
            )
            if owner_closed:
                # Only a closed owner's binding is the janitor's to write.
                await self._record_failure(binding_id, code, deadline=deadline)
            return {**subject, "reason": code}
        return "reconciled"

    async def _record_failure(
        self, binding_id: str, code: str, *, deadline: float
    ) -> None:
        """Record a failure code within its own allowance inside the pass.

        A stalled binding store must not hold up the remaining bindings or the
        pass result, so an expired allowance leaves the code unrecorded. The
        failure itself is already logged and reported in the pass result.
        """

        remaining = deadline - asyncio.get_running_loop().time()
        if remaining > 0:
            try:
                async with asyncio.timeout(min(self._failure_record_budget, remaining)):
                    await record_cleanup_failure(
                        self._runtime_bindings, binding_id, code
                    )
                return
            except TimeoutError:
                pass
        logger.warning(
            "Generic host janitor could not record cleanup failure %s on "
            "runtime binding %s within its time budget",
            code,
            binding_id,
        )

    async def drain_profile(self, provider_profile_ref: str) -> dict[str, Any]:
        """Release generic hosts still bound to one Provider Profile.

        Credential maintenance calls this while holding the Profile's exclusive
        maintenance lease, so no execution can admit new work for it. A binding
        whose host lease is not cleaned can still mount the Profile's credential
        home read-write. Ordinary reconciliation releases it once its owning
        workflow has closed. An open owner keeps its lifecycle, so maintenance
        fails closed rather than mutating a home that host may still write.
        """
        from moonmind.omnigent.harness_platform.failures import (
            HarnessPlatformError,
            HarnessPlatformFailure,
        )

        bindings = await list_profile_host_consumers(
            provider_profile_ref,
            runtime_bindings=self._runtime_bindings,
            host_leases=self._host_leases,
        )
        drained = 0
        open_owners: list[str] = []
        for binding in bindings:
            if await self._owner_has_closed(binding) is not True:
                open_owners.append(binding.bindingId)
                continue
            await self._realizer.reconcile(binding.executionPlanRef, binding.bindingId)
            drained += 1
        if open_owners:
            raise HarnessPlatformError(
                "generic hosts of an open workflow still hold this Provider "
                "Profile: " + ", ".join(open_owners),
                code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
            )
        return {"drained": drained}


__all__ = ["GenericOmnigentHostJanitor", "list_profile_host_consumers"]
