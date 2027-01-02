"""Recover local terminal claims through the existing scheduled reconciler.

Age requests observation; Temporal history and the runtime's saved-work proof
authorize release. Remote-only comments never become locally owned receipts.
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy import select
from temporalio.client import WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from api_service.db.models import (
    GitHubIssueClaim,
    OmnigentRuntimeBindingRecord,
    ProviderProfileSlotLease,
)
from moonmind.provider_profiles.lease_client import DurableLeaseState
from moonmind.workflows.executions.repository_contract import (
    github_repository_name_from_value,
)
from moonmind.workflows.temporal.github_issue_attempts import (
    OUTCOME_RUNTIME_UNAVAILABLE,
    parse_attempt_comment,
    reconstruct_from_comments,
)
from moonmind.workflows.temporal.issue_claim_store import (
    ClaimReceipt,
    IssueClaimStore,
    inspect_claim_comments,
)

CLEANUP_GRACE = timedelta(minutes=5)
MAX_CLAIMS = 25
MAX_EXECUTIONS = 64
MAX_HISTORY_EVENTS = 25000
MAX_CLAIM_SECONDS = 30
MAX_SWEEP_SECONDS = 120

# These Activities inspect admission/capacity or renew the issue reservation;
# none can dispatch provider work. Unknown Activities remain possible work.
# This positive evidence also covers retained runs that predate the typed
# ISSUE_CLAIM_CAPACITY_BLOCKED failure and instead died when their lease expired.
PRE_DISPATCH_ACTIVITIES = frozenset(
    {
        "github_issue.renew_claim",
        "integration.resolve_adapter_metadata",
        "omnigent.evaluate_session_admission",
        "provider_profile.list",
        "provider_profile.manager_state",
        "provider_profile.ensure_manager",
    }
)


#: Activities that dispatch an admitted plan through the generic Omnigent
#: realizer, which records its runtime binding before any host, credential or
#: workspace exists.
GENERIC_DISPATCH_ACTIVITIES = frozenset(
    {"integration.omnigent.execute", "integration.omnigent.profile_bound_execute"}
)
GENERIC_DISPATCH_FAILED = "OMNIGENT_GENERIC_DISPATCH_FAILED"
#: Managed runtime launches; these lanes record no runtime binding.
OTHER_RUNTIME_ACTIVITIES = frozenset(
    {"agent_runtime.launch", "agent_runtime.launch_session", "agent_runtime.send_turn"}
)


def _starts_other_runtime(name):
    return name in OTHER_RUNTIME_ACTIVITIES or (
        name.startswith("integration.")
        and name.endswith((".start", ".execute"))
        and name not in GENERIC_DISPATCH_ACTIVITIES
    )


def _generic_dispatch_failed(result):
    """Read a completed dispatch Activity's typed result, never its prose.

    Only the generic realizer path returns ``OMNIGENT_GENERIC_DISPATCH_FAILED``
    as a result; an unreadable payload proves nothing.
    """
    import json

    payloads = list(result.payloads)
    if len(payloads) != 1 or payloads[0].metadata.get("encoding") != b"json/plain":
        return False
    try:
        value = json.loads(payloads[0].data)
    except ValueError:
        return False
    return (
        isinstance(value, dict)
        and value.get("providerErrorCode") == GENERIC_DISPATCH_FAILED
    )


def _capacity_wait_expired(failure):
    """Recognize the closed AgentRun's capacity failure, never arbitrary errors.

    Legacy lease expiry was an untyped ApplicationError. A configuration error
    can occur after requesting a slot, so acknowledgment alone is not enough.
    An unexpected nested cause remains evidence requiring recovery.
    """
    if not failure.HasField("application_failure_info"):
        return False
    info = failure.application_failure_info
    if not info.non_retryable:
        return False
    if info.type == "SlotAcquisitionTimeout":
        # Raised inside `except TimeoutError` by AgentRun. Temporal preserves
        # that Python exception context, unlike the cause-free legacy expiry.
        return not failure.HasField("cause") or (
            failure.cause.HasField("application_failure_info")
            and failure.cause.application_failure_info.type == "TimeoutError"
            and not failure.cause.HasField("cause")
        )
    return (
        not failure.HasField("cause")
        and info.type in {"", "ApplicationError"}
        and failure.message == "GitHub issue claim lease expired"
    )


def _lease_unavailable_before_launch(failure):
    """Recognize the lease owner's exit before any launch or capacity request.

    Recorded histories raised it as retryable and current ones as
    non-retryable; either way it is the owner's own cause-free failure.
    """
    return (
        failure.HasField("application_failure_info")
        and not failure.HasField("cause")
        and failure.application_failure_info.type in {"", "ApplicationError"}
        and failure.message == "GitHub issue claim lease unavailable before launch"
    )


def _repository_identity(value):
    """Compare canonical repository identities, not authored spellings."""
    slug = github_repository_name_from_value(value)
    return (slug or str(value or "")).casefold()


async def _continue_as_new_chain(client, workflow_id):
    """Terminal-first ``(workflow_id, run_id)`` chain across continue-as-new.

    Resolving ``(workflow_id, None)`` inspects only the latest execution, so
    histories from earlier runs — including their ``MoonMind.AgentRun``
    children and runtime bindings — would never be visited. Follow the exact
    continue-as-new chain before authorizing release.
    """
    handle = client.get_workflow_handle(workflow_id)
    described = await handle.describe()
    terminal_run_id = getattr(described, "run_id", None)
    chain = [(workflow_id, terminal_run_id)]
    seen = {terminal_run_id}
    run_id = terminal_run_id
    while run_id:
        scoped = client.get_workflow_handle(workflow_id, run_id=run_id)
        first_event = None
        events = scoped.fetch_history_events(page_size=1)
        try:
            async for event in events:
                first_event = event
                break
        finally:
            aclose = getattr(events, "aclose", None)
            if aclose is not None:
                await aclose()
        previous = ""
        if first_event is not None and first_event.HasField(
            "workflow_execution_started_event_attributes"
        ):
            previous = (
                first_event.workflow_execution_started_event_attributes.continued_execution_run_id
                or ""
            )
        if not previous or previous in seen:
            break
        seen.add(previous)
        chain.append((workflow_id, previous))
        if len(chain) > MAX_EXECUTIONS:
            raise ValueError("execution_scan_incomplete")
        run_id = previous
    return chain


async def _closed_execution_tree(client, receipt, now, *, outcome_recorded=False):
    """Return ``(agents, completed, undispatched, runtimeless)`` for a closed owner tree.

    Raises while any execution is still running, inside the cleanup grace, or
    held by cancellation, and whenever the history cannot prove every child
    start and shared mutation settled. A completed owner whose attempt already
    recorded its outcome (*outcome_recorded*) is left to that journey before
    any history is read. An undispatched agent has a complete initial-run
    history containing only known admission Activities and no child starts,
    and either a confirmed capacity request with no grant and a capacity-wait
    failure, or no capacity request and the lease owner's pre-launch failure.
    A runtimeless agent started no other runtime lane, and every generic
    Omnigent dispatch it scheduled completed with the generic dispatch failure;
    together with an absent runtime binding that proves no host ever existed.
    The workflow's existence or an absent runtime binding alone proves nothing.
    """
    namespace, workflow_id = receipt.owner.split("/", 1)
    chain = await _continue_as_new_chain(client, workflow_id)
    chain_ids = set(chain)
    terminal = chain[0]
    pending = list(chain)
    executions = set()
    agents = set()
    undispatched_agents = set()
    runtimeless_agents = set()
    completed = False
    total_events = 0
    while pending:
        identity = pending.pop()
        if identity in executions:
            continue
        executions.add(identity)
        if len(executions) > MAX_EXECUTIONS:
            raise ValueError("execution_scan_incomplete")
        handle = client.get_workflow_handle(identity[0], run_id=identity[1])
        described = await handle.describe()
        is_historical = (
            identity in chain_ids and identity != terminal and identity[1] is not None
        )
        if is_historical:
            # Historical continue-as-new link: the terminal liveness holds
            # below do not apply, but the link must itself be closed via
            # continue-as-new for the chain to authorize release. Its history
            # still scans below for prior-run children and shared effects.
            # Grace is inherited: the link closed before the terminal run
            # started, so a terminal that clears the grace window implies the
            # link does too.
            if described.status in {
                None,
                WorkflowExecutionStatus.RUNNING,
            }:
                raise ValueError("owner_or_child_running")
            if described.status != WorkflowExecutionStatus.CONTINUED_AS_NEW:
                raise ValueError("continued_chain_broken")
        elif described.status in {
            None,
            WorkflowExecutionStatus.RUNNING,
            WorkflowExecutionStatus.CONTINUED_AS_NEW,
        }:
            raise ValueError("owner_or_child_running")
        if not is_historical:
            if not described.close_time or now - described.close_time < CLEANUP_GRACE:
                raise ValueError("cleanup_grace")
            if identity == terminal:
                if described.status == WorkflowExecutionStatus.CANCELED:
                    raise ValueError("cancellation_hold")
                if described.status == WorkflowExecutionStatus.COMPLETED:
                    if outcome_recorded:
                        # The successful owner recorded its outcome (for
                        # example awaiting review); that journey owns it.
                        raise ValueError("successful_owner_recorded_outcome")
                    # Otherwise, once every descendant is closed, no finalizer
                    # is left to record this attempt's outcome.
                    completed = True
        if described.workflow_type == "MoonMind.AgentRun":
            agents.add((identity[0], described.run_id))
        initiated = {}
        settled_starts = set()
        shared_effects = set()
        shared_started = set()
        initial_run = False
        admission_only = True
        capacity_requests = set()
        capacity_requested = False
        capacity_granted = False
        capacity_wait_expired = False
        lease_unavailable_before_launch = False
        dispatches = set()
        failed_dispatches = set()
        other_runtime = False

        def _scheduled_id(attrs, *names):
            for name in names:
                value = getattr(attrs, name, None)
                if value:
                    return value
            return None

        def _terminal_scheduled_id(event, *field_names):
            for field_name in field_names:
                try:
                    if not event.HasField(field_name):
                        continue
                except Exception:
                    continue
                attrs = getattr(event, field_name, None)
                if attrs is None:
                    continue
                scheduled_id = _scheduled_id(
                    attrs, "scheduled_event_id", "scheduled_eventId"
                )
                if scheduled_id:
                    return scheduled_id
            return None

        async for event in handle.fetch_history_events(page_size=500):
            total_events += 1
            if total_events > MAX_HISTORY_EVENTS:
                raise ValueError("history_scan_incomplete")
            if event.HasField("workflow_execution_started_event_attributes"):
                initial_run = not (
                    event.workflow_execution_started_event_attributes.continued_execution_run_id
                )
            if event.HasField(
                "signal_external_workflow_execution_initiated_event_attributes"
            ):
                signal = (
                    event.signal_external_workflow_execution_initiated_event_attributes
                )
                if signal.signal_name == "request_slot" and signal.namespace in {
                    "",
                    namespace,
                }:
                    capacity_requests.add(event.event_id)
            if event.HasField("external_workflow_execution_signaled_event_attributes"):
                if (
                    event.external_workflow_execution_signaled_event_attributes.initiated_event_id
                    in capacity_requests
                ):
                    capacity_requested = True
            if event.HasField("workflow_execution_signaled_event_attributes"):
                if (
                    event.workflow_execution_signaled_event_attributes.signal_name
                    == "slot_assigned"
                ):
                    capacity_granted = True
            if event.HasField("workflow_execution_failed_event_attributes"):
                failure = event.workflow_execution_failed_event_attributes.failure
                capacity_wait_expired = _capacity_wait_expired(failure)
                lease_unavailable_before_launch = _lease_unavailable_before_launch(
                    failure
                )
            if event.HasField("activity_task_failed_event_attributes"):
                # Do not replace failed admission/configuration with a refund,
                # even if the lease maintainer subsequently reports expiry.
                admission_only = False
            if event.HasField(
                "start_child_workflow_execution_initiated_event_attributes"
            ):
                initiated[event.event_id] = (
                    event.start_child_workflow_execution_initiated_event_attributes
                )
            if event.HasField("child_workflow_execution_started_event_attributes"):
                child = event.child_workflow_execution_started_event_attributes
                start = initiated.get(child.initiated_event_id)
                if start is None or start.namespace not in {"", namespace}:
                    raise ValueError("child_authority_unknown")
                pending.append(
                    (
                        child.workflow_execution.workflow_id,
                        child.workflow_execution.run_id,
                    )
                )
                settled_starts.add(child.initiated_event_id)
            if event.HasField("start_child_workflow_execution_failed_event_attributes"):
                settled_starts.add(
                    event.start_child_workflow_execution_failed_event_attributes.initiated_event_id
                )
            if event.HasField("activity_task_scheduled_event_attributes"):
                name = event.activity_task_scheduled_event_attributes.activity_type.name
                if name not in PRE_DISPATCH_ACTIVITIES:
                    admission_only = False
                if name in GENERIC_DISPATCH_ACTIVITIES:
                    dispatches.add(event.event_id)
                elif _starts_other_runtime(name):
                    other_runtime = True
                # These are the production shared-mutation boundaries. A
                # failed/unknown call cannot be inferred absent from labels.
                if name == "mm.tool.execute" or name.startswith(
                    ("github_issue.", "merge_automation.")
                ):
                    shared_effects.add(event.event_id)
            if event.HasField("activity_task_completed_event_attributes"):
                completion = event.activity_task_completed_event_attributes
                shared_effects.discard(completion.scheduled_event_id)
                if completion.scheduled_event_id in dispatches and (
                    _generic_dispatch_failed(completion.result)
                ):
                    failed_dispatches.add(completion.scheduled_event_id)
            started_id = _terminal_scheduled_id(
                event, "activity_task_started_event_attributes"
            )
            if started_id:
                shared_started.add(started_id)
            for terminal_field in (
                "activity_task_timed_out_event_attributes",
                "activity_task_cancelled_event_attributes",
                "activity_task_canceled_event_attributes",
            ):
                terminal_id = _terminal_scheduled_id(event, terminal_field)
                if terminal_id and terminal_id not in shared_started:
                    # Scheduled but never started: a schedule-to-start timeout
                    # (for example renew_claim waiting for an unavailable
                    # worker) proves no activity code ran, so it cannot hold
                    # shared-mutation uncertainty. Activities that started
                    # before timing out or canceling may still have executed.
                    shared_effects.discard(terminal_id)
        if set(initiated) - settled_starts:
            raise ValueError("child_start_unsettled")
        if shared_effects:
            raise ValueError("shared_mutation_outcome_unknown")
        if (
            described.workflow_type == "MoonMind.AgentRun"
            and initial_run
            and admission_only
            and not initiated
            and (
                (capacity_requested and not capacity_granted and capacity_wait_expired)
                or (not capacity_requests and lease_unavailable_before_launch)
            )
        ):
            undispatched_agents.add((identity[0], described.run_id))
        if (
            described.workflow_type == "MoonMind.AgentRun"
            and not initiated
            and not other_runtime
            and dispatches
            and failed_dispatches == dispatches
        ):
            runtimeless_agents.add((identity[0], described.run_id))
    return agents, completed, undispatched_agents, runtimeless_agents


#: MoonMind's own low-cardinality harness codes that mean the deployment could
#: not give the attempt a runtime at all (``harness_platform.failures``). These
#: say nothing about the issue: they apply identically to every candidate, so a
#: single launcher outage must not be charged to the whole backlog. Failures
#: that describe the work itself (bad profile, unavailable model, failed
#: verification) are deliberately absent and still cost an attempt.
#: Bound on the failure cause chain inspected for a typed code.
MAX_FAILURE_CAUSE_DEPTH = 10

RUNTIME_PROVISIONING_FAILURES: tuple[str, ...] = (
    "OMNIGENT_HOST_LAUNCH_FAILED",
    "OMNIGENT_HOST_CAPACITY_UNAVAILABLE",
    "OMNIGENT_HOST_REGISTRATION_TIMEOUT",
    "OMNIGENT_HOST_HARNESS_NOT_READY",
    "OMNIGENT_HOST_HARNESS_NEEDS_AUTH",
    "OMNIGENT_HOST_CLASS_UNAVAILABLE",
    "OMNIGENT_GENERIC_REALIZER_NOT_READY",
    "OMNIGENT_EXECUTION_REALIZER_UNAVAILABLE",
    # A required external service (GitHub) stayed unavailable before any
    # session started; the failure says nothing about the issue.
    "OMNIGENT_EXTERNAL_SERVICE_UNAVAILABLE",
)


def runtime_provisioning_failure(detail: Any) -> bool:
    """Return True when *detail* carries a typed host-provisioning failure.

    These are MoonMind's own enumerated codes, not vendor log text: the
    taxonomy exists precisely so decisions key on a bounded code instead of
    provider prose. A test asserts this tuple stays a subset of the enum.

    A capacity-blocked issue-claim backoff (no provider slot was ever
    granted, so no agent could have started) is the same class of deployment
    fault: it says nothing about the issue and must not spend the retry
    allowance either.
    """
    from moonmind.workflows.temporal.github_issue_lease_workflow import (
        CAPACITY_BLOCKED_CODE,
    )

    text = str(detail or "")
    if CAPACITY_BLOCKED_CODE in text:
        return True
    return any(code in text for code in RUNTIME_PROVISIONING_FAILURES)


async def _capacity_backoff_failed(client, receipt) -> bool:
    """Return True when the controlling run backed off without ever holding capacity.

    Best-effort and read-only like :func:`_runtime_provisioning_failed`, but
    matches only the capacity-blocked code. An ``ISSUE_CLAIM_CAPACITY_BLOCKED``
    failure is raised inside ``MoonMind.AgentRun`` before any provider slot
    was granted, so the AgentRun workflow itself started yet no provider
    execution began. Callers use this to exempt the attempt from the retry
    allowance even though ``_closed_execution_tree`` already lists the
    AgentRun in ``agents``.
    """
    from moonmind.workflows.temporal.github_issue_lease_workflow import (
        CAPACITY_BLOCKED_CODE,
    )

    _namespace, workflow_id = receipt.owner.split("/", 1)
    try:
        handle = client.get_workflow_handle(workflow_id)
        await handle.result()
    except Exception as exc:  # noqa: BLE001 - the failure itself is the evidence
        parts = [str(exc)]
        cause = getattr(exc, "cause", None)
        for _ in range(MAX_FAILURE_CAUSE_DEPTH):
            if cause is None:
                break
            parts.append(str(cause))
            cause = getattr(cause, "cause", None)
        return CAPACITY_BLOCKED_CODE in " ".join(parts)
    return False


async def _runtime_provisioning_failed(client, receipt) -> bool:
    """Return True when the controlling run failed for want of a runtime.

    Best-effort and read-only: an unreadable or differently-shaped failure
    keeps the ordinary accounting, so an attempt is never excused from the
    allowance on a guess.
    """
    _namespace, workflow_id = receipt.owner.split("/", 1)
    try:
        handle = client.get_workflow_handle(workflow_id)
        await handle.result()
    except Exception as exc:  # noqa: BLE001 - the failure itself is the evidence
        parts = [str(exc)]
        cause = getattr(exc, "cause", None)
        # Bounded walk: a typed code sits at the top of the chain, and a
        # self-referential cause must not spin inside the recovery sweep.
        for _ in range(MAX_FAILURE_CAUSE_DEPTH):
            if cause is None:
                break
            parts.append(str(cause))
            cause = getattr(cause, "cause", None)
        return runtime_provisioning_failure(" ".join(parts))
    return False


def recovery_disposition_evidence(*, agent_started: bool, remaining: int, runtime_unavailable: bool = False) -> dict[str, Any]:
    """Build the terminal disposition evidence for one recovered claim.

    A typed host-provisioning failure with no agent runtime started (no child,
    or children that never received a provider session or workspace) means
    the deployment could not run this attempt and nothing was learned about
    the issue. That is a runtime fault, not an exhausted issue budget:
    reporting it as exhaustion escalated whole backlogs to needs-attention
    during a single launcher outage.
    """
    if runtime_unavailable and not agent_started:
        return {
            "trustworthyNoWork": True,
            "runtimeUnavailable": True,
            "freshRetryAllowed": True,
            "retryRemaining": max(0, int(remaining)),
        }
    return {
        "trustworthyNoWork": True,
        "freshRetryAllowed": remaining > 0,
        "budgetExhausted": remaining <= 0,
        "retryRemaining": remaining,
    }


#: Comparison verdicts kept across sweeps; oldest are dropped beyond this.
MAX_COMPARE_VERDICTS = 500


def _remember_compare_verdict(verdicts, key, *, contained, etag):
    verdicts.pop(key, None)
    verdicts[key] = {"contained": contained, "etag": etag}
    for stale in list(verdicts)[: max(0, len(verdicts) - MAX_COMPARE_VERDICTS)]:
        verdicts.pop(stale, None)


async def _runtime_no_work(
    store,
    agents,
    receipt,
    service,
    *,
    undispatched_agents=frozenset(),
    runtimeless_agents=frozenset(),
    compare_verdicts=None,
    accepted_head=None,
):
    from moonmind.omnigent.runtime_bindings import DbRuntimeBindingStore

    if not agents:
        return []  # Full controlling history proves no agent child started.
    async with store.sessions() as session:
        rows = (
            (
                await session.execute(
                    select(OmnigentRuntimeBindingRecord).where(
                        OmnigentRuntimeBindingRecord.phase_results_json["owner"][
                            "workflowId"
                        ]
                        .as_string()
                        .in_([owner for owner, _ in agents])
                    )
                )
            )
            .scalars()
            .all()
        )
    covered = set()
    checkpoints = []
    for row in rows:
        binding = DbRuntimeBindingStore._from_row(row)
        phases = binding.phaseResults or {}
        owner = phases.get("owner") or {}
        identity = (owner.get("workflowId"), owner.get("runId"))
        if (
            identity not in agents
            or owner.get("namespace") != receipt.owner.split("/", 1)[0]
        ):
            raise ValueError("runtime_owner_mismatch")
        covered.add(identity)
        if row.state != "cleaned":
            raise ValueError("runtime_cleanup_pending")
        if not row.session_id and not phases.get("workspace"):
            continue  # Fenced cleanup completed before a provider/workspace existed.
        saved = phases.get("saved") or {}
        proof = saved.get("recoveryEvidence") or {}
        if (
            proof.get("schemaVersion") != "repository-worktree-state/v1"
            or proof.get("worktreeClean") is not True
            or _repository_identity(proof.get("repository"))
            != _repository_identity(receipt.repository)
            or not saved.get("checkpointRef")
            or not saved.get("archiveDigest")
            or proof.get("checkpointArchiveDigest") != saved.get("archiveDigest")
            or not saved.get("headCommit")
            or proof.get("headSha") != saved.get("headCommit")
            or any(key.startswith("publication_failure:") for key in phases)
        ):
            raise ValueError("saved_work_requires_recovery")
        # A stopped clean checkout can still contain unique commits. Re-read
        # GitHub on every sweep so outage recovery needs no host or agent turn,
        # as a conditional request: GitHub does not count a 304 against the
        # shared rate limit, and it means the stored verdict still holds.
        head = proof["headSha"]
        base = proof.get("baseBranch")
        if (
            not re.fullmatch(r"[0-9a-f]{40,64}", head)
            or not isinstance(base, str)
            or not base
        ):
            raise ValueError("saved_work_requires_recovery")
        if accepted_head and head == accepted_head:
            # The exact same clean checkpoint is already preserved by the PR
            # which the caller verified through the admitted repository reader.
            checkpoints.append(saved["checkpointRef"])
            continue
        verdict_key = f"{_repository_identity(receipt.repository)}:{head}...{base}"
        known = (compare_verdicts or {}).get(verdict_key)
        if not isinstance(known, dict):
            known = {}
        token, _ = await service.resolve_github_token(
            repo=receipt.repository, operations=("read",)
        )
        if not token:
            raise ValueError("remote_preservation_unavailable")
        headers = service._github_headers(token)
        if known.get("etag"):
            headers = {**headers, "If-None-Match": known["etag"]}
        async with httpx.AsyncClient(timeout=20) as http:
            response = await http.get(
                f"https://api.github.com/repos/{receipt.repository}/compare/{head}...{quote(base, safe='')}",
                params={"per_page": 1},
                headers=headers,
            )
            if response.status_code == 304 and known:
                contained = known.get("contained") is True
            else:
                response.raise_for_status()
                compared = response.json()
                contained = (
                    compared.get("status") in {"identical", "ahead"}
                    and (compared.get("base_commit") or {}).get("sha") == head
                    and (compared.get("merge_base_commit") or {}).get("sha") == head
                )
                if compare_verdicts is not None:
                    _remember_compare_verdict(
                        compare_verdicts,
                        verdict_key,
                        contained=contained,
                        etag=response.headers.get("ETag", ""),
                    )
        if not contained:
            raise ValueError("saved_work_requires_recovery")
        checkpoints.append(saved["checkpointRef"])
    uncovered = agents - covered
    if uncovered:
        # No binding row covers these agents: an Omnigent run that failed
        # before binding creation, or a managed/external run whose runtime
        # never writes this table. A missing or released slot lease proves no
        # provider capacity needs MoonMind cleanup, but it proves nothing about
        # repository work the agent may have edited or committed before
        # failing. Only a complete pre-dispatch history, or a generic dispatch
        # that failed before recording its binding, can replace checkpoint
        # evidence here; either must also wait for any capacity cleanup below.
        missing = sorted({owner for owner, _ in uncovered})
        async with store.sessions() as session:
            leases = (
                (
                    await session.execute(
                        select(ProviderProfileSlotLease).where(
                            ProviderProfileSlotLease.workflow_id.in_(missing)
                        )
                    )
                )
                .scalars()
                .all()
            )
        for lease in leases:
            if lease.lease_state != DurableLeaseState.RELEASED.value:
                # Held, cleanup-requested, or unreconciled: the slot manager
                # owns the wait and reaps leases of dead owners, so recovery
                # retries on a later sweep instead of releasing now.
                raise ValueError("runtime_cleanup_pending")
        if uncovered - undispatched_agents - runtimeless_agents:
            raise ValueError("saved_work_requires_recovery")
    return checkpoints


async def _read_accepted_review_candidate(receipt, publication, service):
    """Validate the durable candidate against current admitted GitHub facts."""
    from moonmind.workflows.temporal.publication_recovery import pull_request_matches_candidate
    from moonmind.workflows.temporal.story_output_tools import _read_bound_issue_pull_request

    if (
        publication.get("repository") != receipt.repository
        or publication.get("issueNumber") != receipt.issue_number
        or publication.get("attemptId") != receipt.attempt_id
        or (receipt.finalization_json or {}).get("publication_gate") != publication
    ):
        raise ValueError("publication_review_evidence_incomplete")
    from moonmind.workflows.temporal.artifacts import (
        TemporalArtifactUnavailableError, TemporalArtifactError,
    )
    try:
        pr, reason = await _read_bound_issue_pull_request(
            service, repository=receipt.repository, url=publication["prUrl"],
            issue_ref=f"{receipt.repository}#{receipt.issue_number}",
            head_sha=publication["headSha"], branch=publication["branch"],
            admitted_workflow_id=receipt.owner.split("/", 1)[1],
            propagate_read_errors=True,
        )
    except TemporalArtifactUnavailableError as exc:
        raise ValueError(f"publication_review_{exc.code}: {exc.operation}") from None
    except TemporalArtifactError:
        raise ValueError("publication_review_artifact_rejected") from None
    except httpx.HTTPStatusError as exc:
        raise ValueError(f"publication_review_github_http_{exc.response.status_code}") from None
    except (httpx.TransportError, ValueError):
        raise ValueError("publication_review_candidate_unavailable") from None
    if reason:
        raise ValueError("publication_review_candidate_unavailable")
    head, base = pr.get("head") or {}, pr.get("base") or {}
    if (
        pr.get("state") != "open" or pr.get("merged") is True
        or pr.get("draft") is not False
        or str(pr.get("number")) != publication["prUrl"].rsplit("/", 1)[-1]
        or not pull_request_matches_candidate(
            expected_head_ref=publication["branch"],
            expected_base_ref=publication["baseBranch"],
            expected_head_sha=publication["headSha"],
            observed_head_ref=head.get("ref"), observed_base_ref=base.get("ref"),
            observed_head_sha=head.get("sha"), observed_url=publication["prUrl"],
        )
    ):
        raise ValueError("publication_review_candidate_changed")


async def _reconcile_accepted_review(store, receipt, publication, service):
    """Resume only the closed owner's exact review handoff, never agent work."""
    from dataclasses import replace
    from moonmind.workflows.temporal.github_issue_attempts import render_attempt_comment
    from moonmind.workflows.temporal.github_issue_lifecycle import (
        STATUS_CODE_REVIEW, STATUS_IN_PROGRESS, interpret_issue,
    )
    from moonmind.workflows.temporal.issue_claim_store import (
        publish_claim_comment, read_claim_comments, reconcile_claim_comment,
    )

    async def observe(current):
        actor = await service.issue_claim_actor(repo=current.repository)
        if not actor.get("ok") or actor.get("actorId") != current.actor_id:
            raise ValueError("publication_review_actor_unavailable")
        comments = await read_claim_comments(service, current.repository, current.issue_number)
        comment_id = inspect_claim_comments(current, comments)
        if not comment_id or not comment_id.isdigit():
            raise ValueError("claim_evidence_conflict")
        # Even a retired later attempt can have published competing work.
        for item in comments:
            parsed = parse_attempt_comment(item.get("body"))
            if parsed.status == "no_marker" or parsed.attempt_id == current.attempt_id:
                continue
            identifier = str(item.get("id") or "")
            if not identifier.isdigit() or int(identifier) > int(comment_id):
                raise ValueError("publication_review_successor_observed")
            if parsed.handoff and parsed.handoff.operator_hold:
                raise ValueError("publication_review_hold")
        issue = await service.get_issue(repo=current.repository, issue_number=current.issue_number)
        if not issue.get("ok") or not isinstance(issue.get("issue"), dict):
            raise ValueError("publication_review_issue_unavailable")
        payload = issue["issue"]
        labels = {
            str(item.get("name") if isinstance(item, dict) else item).casefold()
            for item in payload.get("labels", [])
        }
        settled = interpret_issue(payload)
        if "manual-only" in labels or settled.github_state != "open":
            raise ValueError("publication_review_hold")
        mixed = labels & {STATUS_CODE_REVIEW, STATUS_IN_PROGRESS} == {
            STATUS_CODE_REVIEW, STATUS_IN_PROGRESS
        }
        intent = (current.finalization_json or {}).get("publication_label_intent")
        if settled.settled not in {"available", "in_progress", "code_review"} and not (
            mixed and settled.canonical_present == {STATUS_CODE_REVIEW, STATUS_IN_PROGRESS}
            and not settled.unknown_status_labels and not settled.done_present
            and intent == publication
        ):
            raise ValueError("publication_review_ambiguous_status")
        return labels

    handoff = parse_attempt_comment(receipt.comment_body).handoff
    terminal_intent = ((receipt.finalization_json or {}).get("intent") or {}).get("executionEvent")
    if handoff is None or handoff.operator_hold or terminal_intent in {"blocked", "cancelled", "canceled"}:
        raise ValueError("publication_review_hold")
    if handoff.pr_url and handoff.pr_url != publication["prUrl"]:
        raise ValueError("publication_review_candidate_changed")
    await observe(receipt)
    await _read_accepted_review_candidate(receipt, publication, service)
    if receipt.pending_comment_body:
        pending = parse_attempt_comment(receipt.pending_comment_body).handoff
        # Renewal may have lost its acknowledgement while publication was
        # being recorded. Permit only the exact pending lease-only change to
        # this same confirmed handoff, never another lifecycle/PR intent.
        lease_only = pending is not None and bool(pending.lease_expires_at) and (
            replace(pending, lease_renewed_at=handoff.lease_renewed_at,
                    lease_expires_at=handoff.lease_expires_at) == handoff
        )
        if not lease_only and (
            pending is None or pending.pr_url != publication["prUrl"]
            or pending.pr_head != publication["headSha"]
            or pending.pr_base != publication["baseBranch"]
            or pending.activity != "awaiting-review" or pending.operator_hold
        ):
            raise ValueError("publication_review_pending_conflict")
        wanted = receipt.pending_comment_body
        receipt = await reconcile_claim_comment(store, receipt, service)
        if receipt.pending_comment_body:
            await publish_claim_comment(store, receipt, service, wanted)
        receipt = await store.get(receipt.owner)
        handoff = parse_attempt_comment(receipt.comment_body).handoff
    # Confirm the existing accepted candidate on this very same attempt.
    gap = (receipt.finalization_json or {}).get("publication_gap") or {}
    if gap and (gap.get("prUrl"), gap.get("headSha")) != (publication["prUrl"], publication["headSha"]):
        raise ValueError("publication_review_gap_conflict")
    remaining = tuple(dict.fromkeys((*handoff.remaining_requirements, *(gap.get("remainingRequirements") or ()))))[:20]
    wanted = render_attempt_comment(replace(
        handoff, activity="awaiting-review", outcome="implemented",
        next_action="verify" if remaining else "continue_review", pending_disposition="to_code_review",
        remaining_requirements=remaining,
        verification_summary=gap.get("verificationSummary") or handoff.verification_summary,
        pr_url=publication["prUrl"], pr_head=publication["headSha"],
        pr_base=publication["baseBranch"], saved_branch="", saved_sha="",
        writers_stopped=True,
    ))
    if receipt.comment_body != wanted:
        await publish_claim_comment(store, receipt, service, wanted)
        receipt = await store.get(receipt.owner)
    labels = await observe(receipt)
    await _read_accepted_review_candidate(receipt, publication, service)
    if STATUS_CODE_REVIEW not in labels:
        ready = await service.check_issue_label_readiness(
            repo=receipt.repository, issue_number=receipt.issue_number,
            required_labels=[STATUS_CODE_REVIEW],
        )
        if not ready.get("ready"):
            raise ValueError("publication_review_label_unavailable")
        await store.record_finalization(receipt.owner, "publication_label_intent", publication)
        added = await service.add_issue_labels(
            repo=receipt.repository, issue_number=receipt.issue_number, labels=[STATUS_CODE_REVIEW]
        )
        if not added.get("ok"):
            raise ValueError("publication_review_label_pending")
    receipt = await store.get(receipt.owner)
    labels = await observe(receipt)
    if STATUS_CODE_REVIEW not in labels:
        raise ValueError("publication_review_label_pending")
    if STATUS_IN_PROGRESS in labels:
        removed = await service.remove_issue_label(
            repo=receipt.repository, issue_number=receipt.issue_number, label=STATUS_IN_PROGRESS
        )
        if not removed.get("ok"):
            raise ValueError("publication_review_label_pending")
    labels = await observe(receipt)
    if STATUS_CODE_REVIEW not in labels or STATUS_IN_PROGRESS in labels:
        raise ValueError("publication_review_label_pending")
    if receipt.project_binding_json:
        from moonmind.workflows.temporal.github_project import sync_claim_project

        await sync_claim_project(
            store, receipt, service, lifecycle_result={
                "lifecycleSettled": "code_review", "mutationOutcome": "applied",
                "attemptHandoff": {
                    "prUrl": publication["prUrl"], "prHead": publication["headSha"],
                    "prBase": publication["baseBranch"],
                },
            },
        )
    await store.record_finalization(receipt.owner, "publication_review", publication)
    await store.end_ownership(receipt.owner, receipt.attempt_id, reason="publication_review_confirmed")


async def _merged_partial_preservation(receipt, handoff, service, *, verification_only=False, released_verification=False, continued_verification=False, admitted_workflow_id=None):
    """Verify a historical PR is integrated, not a branch to resume."""
    from moonmind.workflows.temporal.github_issue_lifecycle import (
        SETTLED_RECOVERY_NEEDED,
        SETTLED_CODE_REVIEW,
        SETTLED_IN_PROGRESS,
        interpret_issue,
    )

    if (
        handoff.activity not in ({"preparing", "active"} if continued_verification else {"released"} if released_verification else {"awaiting-review"})
        or handoff.outcome != ("in_progress" if continued_verification else "implemented")
        or handoff.next_action not in ({"continue_review", "verify"} if verification_only else {"continue_review"})
        or handoff.saved_branch
        or handoff.saved_sha
    ):
        raise ValueError("existing_handoff_requires_recovery")
    issue = await service.get_issue(repo=receipt.repository, issue_number=receipt.issue_number)
    if not issue.get("ok"):
        raise ValueError("merged_partial_issue_unavailable")
    expected = (SETTLED_IN_PROGRESS if continued_verification else
        SETTLED_CODE_REVIEW if verification_only and not released_verification else SETTLED_RECOVERY_NEEDED)
    labels = (issue.get("issue") or {}).get("labels") or []
    if any((label.get("name") if isinstance(label, dict) else label) == "manual-only" for label in labels):
        raise ValueError("existing_handoff_requires_recovery")
    if interpret_issue(issue.get("issue") or {}).settled != expected:
        raise ValueError("existing_handoff_requires_recovery")
    workflow_id = admitted_workflow_id or receipt.owner.split("/", 1)[1]
    try:
        pr = await service.read_pull_request(
            receipt.repository, handoff.pr_url, admitted_workflow_id=workflow_id
        )
        base = (pr.get("base") or {}).get("ref")
        head = (pr.get("head") or {}).get("sha")
        merge = pr.get("merge_commit_sha")
        if (
            pr.get("state") != "closed"
            or pr.get("merged") is not True
            or not base
            or not re.fullmatch(r"[0-9a-f]{40,64}", str(head or ""))
            or not re.fullmatch(r"[0-9a-f]{40,64}", str(merge or ""))
            or (handoff.pr_head and handoff.pr_head != head)
            or (
                handoff.pr_base
                and re.sub(r"^(?:refs/remotes/origin/|refs/heads/|origin/)", "", handoff.pr_base)
                != base
            )
        ):
            raise ValueError("merged_partial_not_preserved")
        target = await service.read_repository_target(
            receipt.repository, admitted_workflow_id=workflow_id
        )
        if (
            target.get("ref") != f"refs/heads/{base}"
            or not re.fullmatch(r"[0-9a-f]{40,64}", str(target.get("revision") or ""))
            or not (
                target["revision"] == merge
                or await service.commit_is_ancestor(
                    receipt.repository, merge, target["revision"],
                    admitted_workflow_id=workflow_id,
                )
            )
        ):
            raise ValueError("merged_partial_not_preserved")
    except httpx.HTTPError:
        raise ValueError("merged_partial_pr_unavailable") from None
    return {
        "saveMethod": "pr_head_verified",
        "prUrl": handoff.pr_url,
        "prHeadSha": head,
        "prBase": base,
        "preservationVerified": True,
        **({"mergeSha": merge} if verification_only else {}),
    }


async def _completed_verification_subject(client, receipt, handoff, now, store, service, state):
    """Observe the completed owner and exact merged gap without granting a new claim."""
    workflow_id = receipt.owner.split("/", 1)[1]
    described = await client.get_workflow_handle(workflow_id).describe()
    if described.status != WorkflowExecutionStatus.COMPLETED or not callable(getattr(described, "memo", None)):
        raise ValueError("successful_owner_recorded_outcome")
    memo = await described.memo()
    if memo.get("objectiveOutcome") != "verification_blocked":
        raise ValueError("successful_owner_recorded_outcome")
    agents, completed, undispatched, runtimeless = await _closed_execution_tree(client, receipt, now)
    if not completed:
        raise ValueError("successful_owner_recorded_outcome")
    preserved = await _merged_partial_preservation(receipt, handoff, service, verification_only=True)
    await _runtime_no_work(store, agents, receipt, service, undispatched_agents=undispatched,
        runtimeless_agents=runtimeless, compare_verdicts=state.setdefault("compareVerdicts", {}),
        accepted_head=preserved["prHeadSha"])
    from moonmind.workflows.temporal.story_output_tools import _disclosure_preview, redact_comment_body
    disclosure = await service.read_pull_request_verification_disclosure(
        receipt.repository, handoff.pr_url, head_sha=preserved["prHeadSha"],
        admitted_workflow_id=workflow_id,
    )
    from moonmind.workflows.skills.acceptance_contract import retained_verification_bindings

    requirements = list(handoff.remaining_requirements)
    gap_record = (receipt.finalization_json or {}).get("publication_gap") or {}
    typed = ()
    if (gap_record.get("prUrl"), gap_record.get("headSha")) == (handoff.pr_url, preserved["prHeadSha"]):
        requirements.extend(gap_record.get("remainingRequirements") or ())
        typed = gap_record.get("retainedObligations") or ()
        requirements.extend(gap_record.get("unboundRequirements") or ())
    if disclosure:
        gap = _disclosure_preview("Exact revision disclosure", disclosure, preserved["mergeSha"])
        # The portable comment's preview is bounded, but the local typed
        # ledger must not silently drop the 21st or a later disclosed ID.
        requirements.extend([
            redact_comment_body(line[2:].strip()) for line in disclosure.splitlines()
            if line.startswith("- ") and line[2:].strip()
        ] or (gap.remaining_evidence[:300],))
    if not requirements:
        raise ValueError("merged_verification_requirements_unavailable")
    await _verify_current_verification_lineage(receipt, handoff, service, now)
    return {
        "repository": receipt.repository, "issueNumber": receipt.issue_number,
        "attemptId": receipt.attempt_id, "ownerRunId": str(described.run_id),
        "prUrl": handoff.pr_url, "headSha": preserved["prHeadSha"],
        "mergeSha": preserved["mergeSha"], "baseRef": f'refs/heads/{preserved["prBase"]}',
        "remainingRequirements": list(dict.fromkeys(row[:300] for row in requirements))[:20],
        **retained_verification_bindings(requirements, typed),
        "writersStopped": True, "preservationVerified": True,
    }


async def _verify_current_verification_lineage(receipt, handoff, service, now, *, settling=False):
    comments = await service.list_issue_comments(repo=receipt.repository, issue_number=receipt.issue_number)
    if not comments.get("ok") or not isinstance(comments.get("comments"), list):
        raise ValueError("retry_lineage_unavailable")
    all_comments = comments["comments"]
    # Exact actor, comment identity and body are necessary even on a released
    # receipt. A successor of any activity invalidates this historical subject.
    own = [comment for comment in all_comments if str(comment.get("id")) == receipt.comment_id]
    if len(own) != 1 or str((own[0].get("user") or {}).get("id")) != receipt.actor_id or own[0].get("body") != receipt.comment_body:
        raise ValueError("merged_verification_comment_changed")
    if not receipt.released:
        inspect_claim_comments(receipt, all_comments)
    lineage = reconstruct_from_comments(all_comments, expected_repository=receipt.repository,
        expected_issue_number=receipt.issue_number, trusted_posters=[
            (comment.get("user") or {}).get("login", "") for comment in all_comments
            if str((comment.get("user") or {}).get("id")) == receipt.actor_id
        ], max_attempts=handoff.retry_allowance, now_epoch=now.timestamp(), reset_authorizer_id=receipt.actor_id,
        pending_outcome=(receipt.attempt_id, "implemented") if settling else None)
    allowed = {"allowed", "budget_exhausted", "cooling_down"} if settling else {"allowed"}
    if lineage.operator_hold or lineage.reason_code not in allowed or not lineage.lineage or lineage.lineage[-1].get("attemptId") != receipt.attempt_id:
        raise ValueError("merged_verification_lineage_changed")
    return lineage


async def _settle_verification_subject(receipt, subject, *, from_settled, store, service, retry_remaining=None):
    """Commit the immutable continuation subject before any shared release."""
    from moonmind.workflows.temporal.activities.github_issue_finalization_activities import finalize_failed_attempt

    await store.record_finalization(receipt.owner, "merged_verification_subject", subject)
    receipt = await store.get(receipt.owner)
    return await finalize_failed_attempt(
        repository=receipt.repository, issue_number=receipt.issue_number,
        execution_event="completed", from_settled=from_settled,
        writer_evidence={
            "writersStopped": True, "stopMethod": "runtime_quiescence",
            "stopEvidence": f"Closed owner and descendants with preserved exact merged source: {receipt.owner}",
        },
        mutation_evidence={"pushOutcome": "confirmed", "prOutcome": "confirmed", "mergeOutcome": "confirmed"},
        preservation_evidence={"saveMethod": "pr_head_verified", "prUrl": subject["prUrl"],
            "prHeadSha": subject["headSha"], "prBase": subject["baseRef"].removeprefix("refs/heads/"), "preservationVerified": True},
        disposition_evidence={"portableWorkSafe": True, "preservationVerified": True,
            "mergedVerificationPreserved": True, "ownerEnded": True, "nextActionRecorded": True,
            **({"retryRemaining": retry_remaining} if retry_remaining is not None else {})},
        remaining_requirements=subject["remainingRequirements"], next_action="verify",
        reason=f"Confirmed merge {subject['mergeSha']}; outstanding verification only. Preserve the exact subject and resume proof without another source PR.",
        review_owner_ended=True, service=service, claim_store=store, claim_receipt=receipt,
    )


async def _continued_verification_subject(client, receipt, handoff, now, store, service, state):
    """A stopped successor can retain the same subject, never grant fresh implementation."""
    original = (receipt.finalization_json or {})["verification_input"]
    if (
        handoff is None or not receipt.confirmed or handoff.operator_hold
        or handoff.predecessor_attempt_id != original.get("attemptId")
        or (handoff.pr_url, handoff.pr_head) != (original.get("prUrl"), original.get("headSha"))
        or (receipt.repository, receipt.issue_number) != (original.get("repository"), original.get("issueNumber"))
    ):
        raise ValueError("merged_verification_lineage_changed")
    agents, _, undispatched, runtimeless = await _closed_execution_tree(client, receipt, now)
    observed = await _merged_partial_preservation(receipt, handoff, service,
        verification_only=True, continued_verification=True)
    if (observed["mergeSha"], observed["prHeadSha"], observed["prBase"]) != (
        original["mergeSha"], original["headSha"], original["baseRef"].removeprefix("refs/heads/")
    ):
        raise ValueError("merged_verification_candidate_changed")
    await _runtime_no_work(store, agents, receipt, service,
        undispatched_agents=undispatched, runtimeless_agents=runtimeless,
        compare_verdicts=state.setdefault("compareVerdicts", {}), accepted_head=observed["prHeadSha"])
    lineage = await _verify_current_verification_lineage(receipt, handoff, service, now, settling=True)
    described = await client.get_workflow_handle(receipt.owner.split("/", 1)[1]).describe()
    from moonmind.workflows.skills.acceptance_contract import retained_verification_bindings

    requirements = list(original["remainingRequirements"])
    requirements.extend(handoff.remaining_requirements)
    bindings = retained_verification_bindings(requirements, original.get("retainedObligations") or ())
    bindings["unboundRequirements"] = list(dict.fromkeys([
        *original.get("unboundRequirements", ()), *bindings["unboundRequirements"],
    ]))
    return {
        **original, **bindings, "sourceAttemptId": original.get("sourceAttemptId", original["attemptId"]),
        "attemptId": receipt.attempt_id, "ownerRunId": str(described.run_id),
        "remainingRequirements": list(dict.fromkeys(requirements))[:20],
    }, min(lineage.retry_remaining, handoff.retry_remaining)


async def released_verification_subject(repository, issue_number, store, service, *, completion_target="", admitted_workflow_id=None):
    """Admit a candidate only from the positively released predecessor receipt."""
    candidates = await store.released_verification_for_issue(repository, issue_number)
    if not candidates:
        return None
    actor = await service.issue_claim_actor(repo=repository)
    for receipt in candidates:
        if not actor.get("ok") or actor.get("actorId") != receipt.actor_id:
            continue
        handoff = parse_attempt_comment(receipt.comment_body).handoff
        subject = (receipt.finalization_json or {}).get("merged_verification_subject")
        if (handoff is None or handoff.activity != "released" or not handoff.writers_stopped
            or handoff.pending_disposition != "to_recovery_needed" or handoff.next_action != "verify"
            or handoff.operator_hold or not subject or subject["attemptId"] != receipt.attempt_id
            or (handoff.pr_url, handoff.pr_head) != (subject["prUrl"], subject["headSha"])
            or (completion_target and completion_target != subject["baseRef"])):
            continue
        try:
            await _verify_current_verification_lineage(receipt, handoff, service, datetime.now(UTC))
            observed = await _merged_partial_preservation(receipt, handoff, service,
                verification_only=True, released_verification=True, admitted_workflow_id=admitted_workflow_id)
            if observed["mergeSha"] != subject["mergeSha"] or observed["prHeadSha"] != subject["headSha"]:
                continue
        except (ValueError, httpx.HTTPError):
            continue
        return dict(subject)
    return None


async def reconcile_local_claims(
    *,
    state: dict[str, Any],
    repository: str = "",
    store=None,
    service=None,
    client_factory=None,
    now=None,
):
    """Bounded, rotating sweep of receipts, including missing-status-label cases."""
    from moonmind.config.settings import settings
    from moonmind.workflows.adapters.github_service import GitHubService
    from moonmind.workflows.temporal.activities.github_issue_finalization_activities import (
        finalize_failed_attempt,
    )
    from moonmind.workflows.temporal.client import get_temporal_client

    store = store or IssueClaimStore()
    client_factory = client_factory or get_temporal_client
    now = now or datetime.now(UTC)
    query = select(GitHubIssueClaim).where(GitHubIssueClaim.released.is_(False))
    if repository:
        query = query.where(GitHubIssueClaim.repository == repository.casefold())
    cursor_key = repository.casefold() or "*"
    cursor = (state.get("localClaimCursor") or {}).get(cursor_key, "")
    async with store.sessions() as session:
        rows = (
            (
                await session.execute(
                    query.where(GitHubIssueClaim.owner > cursor)
                    .order_by(GitHubIssueClaim.owner)
                    .limit(MAX_CLAIMS)
                )
            )
            .scalars()
            .all()
        )
        receipts = [ClaimReceipt.from_row(row) for row in rows]
    results = []
    started = time.monotonic()
    for receipt in receipts:
        if time.monotonic() - started >= MAX_SWEEP_SECONDS:
            break
        result = {
            "owner": receipt.owner,
            "issueNumber": receipt.issue_number,
            "repository": receipt.repository,
            "released": False,
        }
        try:
            async with asyncio.timeout(MAX_CLAIM_SECONDS):
                client = await client_factory(
                    settings.temporal.address, receipt.owner.split("/", 1)[0]
                )
                unannounced = (
                    not receipt.announcement_started and not receipt.comment_id
                )
                recorded = parse_attempt_comment(receipt.comment_body).handoff
                saved_subject = (receipt.finalization_json or {}).get("merged_verification_subject")
                saved_plan = (receipt.finalization_json or {}).get("plan")
                if (
                    saved_subject and saved_plan
                    and (saved_plan.get("transition") or {}).get("fromSettled") in {"code_review", "in_progress"}
                    and saved_plan.get("disposition") == "to_recovery_needed"
                    and (saved_plan.get("attempt_handoff") or {}).get("outcome") == "implemented"
                ):
                    result.update(await finalize_failed_attempt(
                        repository=receipt.repository, issue_number=receipt.issue_number,
                        from_settled=saved_plan["transition"]["fromSettled"], service=service or GitHubService(claim_owner=receipt.owner),
                        claim_store=store, claim_receipt=receipt,
                    ))
                    continue
                if (
                    recorded is not None and recorded.activity == "awaiting-review"
                    and recorded.outcome == "implemented" and recorded.pr_url
                    and not recorded.operator_hold
                    and not ((receipt.finalization_json or {}).get("publication") and not (receipt.finalization_json or {}).get("publication_review"))
                    and (await client.get_workflow_handle(receipt.owner.split("/", 1)[1]).describe()).status == WorkflowExecutionStatus.COMPLETED
                ):
                    claim_service = service or GitHubService(claim_owner=receipt.owner)
                    subject = await _completed_verification_subject(
                        client, receipt, recorded, now, store, claim_service, state,
                    )
                    result.update(await _settle_verification_subject(
                        receipt, subject, from_settled="code_review", store=store, service=claim_service,
                    ))
                    continue
                if (
                    receipt.confirmed
                    and (receipt.finalization_json or {}).get("verification_input")
                    and not (receipt.finalization_json or {}).get("publication")
                    and not saved_plan
                ):
                    claim_service = service or GitHubService(claim_owner=receipt.owner)
                    subject, remaining = await _continued_verification_subject(
                        client, receipt, recorded, now, store, claim_service, state,
                    )
                    result.update(await _settle_verification_subject(
                        receipt, subject, from_settled="in_progress", store=store,
                        service=claim_service, retry_remaining=remaining,
                    ))
                    continue
                completed = False
                undispatched_agents = set()
                runtimeless_agents = set()
                try:
                    agents, completed, undispatched_agents, runtimeless_agents = (
                        await _closed_execution_tree(
                            client,
                            receipt,
                            now,
                            outcome_recorded=recorded is not None
                            and (
                                recorded.outcome != "in_progress"
                                or recorded.activity not in {"preparing", "active"}
                            ),
                        )
                    )
                except ValueError as exc:
                    if (
                        not unannounced
                        or str(exc).split(":", 1)[0]
                        != "shared_mutation_outcome_unknown"
                    ):
                        raise
                    # Proven-unannounced: the receipt proves no claim write
                    # was authorized — announcement intent is committed before
                    # any POST, and abandon_unannounced re-verifies the row
                    # under lock. A tool failure before announcement must not
                    # retain the reservation forever.
                    agents = []
                # A capacity-blocked AgentRun never admitted provider execution:
                # its failure proves no agent work began even though the
                # AgentRun workflow itself started. Detect it before requiring
                # binding evidence (there is none to inspect) and treat the
                # run as having started no agent, so the retry allowance is
                # not spent. The exemption keys on admitted provider work,
                # not on whether the AgentRun workflow exists.
                capacity_backoff = bool(agents) and await _capacity_backoff_failed(
                    client, receipt
                )
                if capacity_backoff:
                    agents = []
                claim_service = service or GitHubService(claim_owner=receipt.owner)
                receipts_json = receipt.finalization_json or {}
                publication = receipts_json.get("publication")
                if publication and not receipts_json.get("publication_review"):
                    await _read_accepted_review_candidate(receipt, publication, claim_service)
                    await _runtime_no_work(
                        store, agents, receipt, claim_service,
                        undispatched_agents=undispatched_agents,
                        runtimeless_agents=runtimeless_agents,
                        compare_verdicts=state.setdefault("compareVerdicts", {}),
                        accepted_head=publication["headSha"],
                    )
                    await _reconcile_accepted_review(store, receipt, publication, claim_service)
                    result.update(ownershipEnded=True, reasonCode="publication_review_confirmed")
                    continue
                checkpoints = await _runtime_no_work(
                    store,
                    agents,
                    receipt,
                    claim_service,
                    undispatched_agents=undispatched_agents,
                    runtimeless_agents=runtimeless_agents,
                    compare_verdicts=state.setdefault("compareVerdicts", {}),
                )
                # ``_runtime_no_work`` returns a checkpoint for every started
                # agent that had a provider session or workspace and raises for
                # any it cannot account for, so no checkpoint means no agent
                # runtime ever existed -- including an AgentRun that promoted
                # the claim to active and then failed to launch its host. The
                # pre-dispatch history or a typed provisioning failure then
                # explains why the attempt must not spend the issue allowance.
                runtime_started = bool(checkpoints)
                if capacity_backoff:
                    runtime_unavailable = True
                else:
                    runtime_unavailable = (not runtime_started) and (
                        bool(undispatched_agents)
                        or await _runtime_provisioning_failed(client, receipt)
                    )
                if unannounced:
                    released = await store.abandon_unannounced(
                        receipt.owner, receipt.attempt_id
                    )
                    result.update(
                        released=released,
                        reasonCode="unannounced_reservation_released"
                        if released
                        else "announcement_changed",
                    )
                else:
                    handoff = recorded
                    if (
                        handoff is None
                        or handoff.operator_hold
                        or (not handoff.pr_url and handoff.saved_branch)
                    ):
                        raise ValueError("existing_handoff_requires_recovery")
                    merged_partial = bool(handoff.pr_url)
                    saved = (receipt.finalization_json or {}).get("plan") or {}
                    resume_merged_release = bool(
                        merged_partial
                        and (saved.get("transition") or {}).get("fromSettled") == "recovery_needed"
                        and saved.get("disposition") == "to_available"
                        and (saved.get("attempt_handoff") or {}).get("outcome") == "implemented"
                    )
                    listed = await claim_service.list_issue_comments(
                        repo=receipt.repository, issue_number=receipt.issue_number
                    )
                    if not listed.get("ok") or not isinstance(
                        listed.get("comments"), list
                    ):
                        raise ValueError("retry_lineage_unavailable")
                    comments = listed["comments"]
                    inspect_claim_comments(receipt, comments)
                    lineage = reconstruct_from_comments(
                        comments,
                        expected_repository=receipt.repository,
                        expected_issue_number=receipt.issue_number,
                        trusted_posters=[
                            (comment.get("user") or {}).get("login", "")
                            for comment in comments
                            if str((comment.get("user") or {}).get("id"))
                            == receipt.actor_id
                        ],
                        max_attempts=handoff.retry_allowance,
                        # The same clock and reset authority admission uses,
                        # so a lapsed announcement or an audited reset is read
                        # the same way here as when the next attempt is admitted.
                        now_epoch=now.timestamp(),
                        reset_authorizer_id=receipt.actor_id,
                        pending_outcome=None if merged_partial else (
                            receipt.attempt_id,
                            OUTCOME_RUNTIME_UNAVAILABLE if runtime_unavailable else "no_work",
                        ),
                    )
                    if lineage.reason_code not in {
                        "allowed",
                        "budget_exhausted",
                        "cooling_down",
                    }:
                        raise ValueError("retry_lineage_requires_recovery")
                    if merged_partial and (
                        not lineage.lineage
                        or lineage.lineage[-1].get("attemptId") != receipt.attempt_id
                    ):
                        raise ValueError("merged_partial_successor_observed")
                    if resume_merged_release:
                        # The ordinary finalizer revalidates its exact destination
                        # and resumes the immutable label/comment operation.
                        result.update(await finalize_failed_attempt(
                            repository=receipt.repository,
                            issue_number=receipt.issue_number,
                            from_settled="recovery_needed",
                            service=claim_service,
                            claim_store=store,
                            claim_receipt=receipt,
                        ))
                        continue
                    remaining = min(handoff.retry_remaining, lineage.retry_remaining)
                    intent = (receipt.finalization_json or {}).get("intent")
                    if not isinstance(intent, dict):
                        intent = {}
                    blocked_intent = str(intent.get("executionEvent") or "").strip() == "blocked"
                    intent_reason = str(intent.get("reason") or "").strip()
                    assessment_ref = str(intent.get("assessmentArtifactRef") or "").strip()
                    if intent_reason and assessment_ref and assessment_ref not in intent_reason:
                        intent_reason += f" Assessment ref: {assessment_ref}."
                    retained_requirements = intent.get("remainingRequirements")
                    if not isinstance(retained_requirements, list):
                        retained_requirements = None
                    recovery_reason = intent_reason or (
                        (
                            "Automatic recovery: controlling run completed without recording this attempt's outcome and left no unpublished repository work; saved checkpoints: "
                            if completed
                            else "Automatic recovery: controlling run stopped without new repository work; saved checkpoints: "
                        )
                        + (", ".join(checkpoints) or "no agent runtime started")
                    )
                    disposition_evidence = recovery_disposition_evidence(
                        agent_started=runtime_started,
                        remaining=remaining,
                        runtime_unavailable=runtime_unavailable,
                    )
                    if blocked_intent:
                        disposition_evidence.update(
                            blockedPrerequisite=True,
                            freshRetryAllowed=False,
                            blockingReason=recovery_reason,
                        )
                    preservation_evidence = {
                        "saveMethod": "explicit_no_work",
                        "trustworthyNoWork": True,
                    }
                    mutation_outcome = "verified_absent"
                    if merged_partial:
                        if blocked_intent or remaining <= 0 or lineage.reason_code != "allowed":
                            raise ValueError("merged_partial_retry_not_allowed")
                        preservation_evidence = await _merged_partial_preservation(
                            receipt, handoff, claim_service
                        )
                        mutation_outcome = "confirmed"
                        disposition_evidence = {
                            "mergedPartialPreserved": True,
                            "freshRetryAllowed": True,
                            "retryRemaining": remaining,
                        }
                        recovery_reason = (
                            f"Partial work from {handoff.pr_url} is integrated into the current "
                            "default branch. The original writer and descendants stopped and "
                            "their workspace preservation was verified. Reassess the remaining "
                            "requirements from current source; this is not completion or a retry reset."
                        )
                    next_action = (
                        "obtain_attention"
                        if blocked_intent or not (remaining or runtime_unavailable)
                        else "fresh_retry"
                    )
                    result.update(
                        await finalize_failed_attempt(
                            repository=receipt.repository,
                            issue_number=receipt.issue_number,
                            execution_event=(
                                str(intent.get("executionEvent") or "").strip()
                                or ("completed" if completed else "failed")
                            ),
                            primary_outcome=str(intent.get("executionEvent") or "").strip(),
                            from_settled="recovery_needed" if merged_partial else "in_progress",
                            writer_evidence={
                                "writersStopped": True,
                                "stopMethod": "runtime_quiescence",
                                "stopEvidence": f"Temporal owner and descendants closed; runtime cleanup verified: {receipt.owner}",
                            },
                            mutation_evidence={
                                "pushOutcome": mutation_outcome,
                                "prOutcome": mutation_outcome,
                                "mergeOutcome": mutation_outcome,
                            },
                            preservation_evidence=preservation_evidence,
                            disposition_evidence=disposition_evidence,
                            remaining_requirements=retained_requirements,
                            reason=recovery_reason,
                            next_action=next_action,
                            service=claim_service,
                            claim_store=store,
                            claim_receipt=receipt,
                        )
                    )
        except Exception as exc:  # noqa: BLE001 -- one claim must not starve the sweep
            # Exact owner/issue and typed disposition survive serialization;
            # credential/transport messages never enter the result or GitHub.
            code = str(exc).split(":", 1)[0]
            if isinstance(exc, RPCError) and exc.status == RPCStatusCode.NOT_FOUND:
                # Retention expiry or a replaced Temporal store: the execution
                # evidence this sweep needs is gone and will not come back, so
                # only an audited retry reset can finish this attempt's accounting.
                result["reasonCode"] = "execution_history_unavailable"
            else:
                result["reasonCode"] = (
                    code
                    if isinstance(exc, ValueError)
                    and re.fullmatch(r"[a-z][a-z0-9_]{0,80}", code)
                    else type(exc).__name__
                )
        finally:
            results.append(
                {
                    key: result[key]
                    for key in (
                        "owner",
                        "issueNumber",
                        "repository",
                        "released",
                        # Ownership can end while the terminal bookkeeping is still
                        # pending; the sweep must report both facts, not one.
                        "ownershipEnded",
                        "reasonCode",
                    )
                    if key in result
                }
            )
    state.setdefault("localClaimCursor", {})[cursor_key] = (
        results[-1]["owner"]
        if results and (len(receipts) == MAX_CLAIMS or len(results) < len(receipts))
        else ""
    )
    return {
        "repositories": sorted({receipt.repository for receipt in receipts}),
        "examined": len(results),
        "released": sum(bool(item["released"]) for item in results),
        "ownershipEnded": sum(bool(item.get("ownershipEnded")) for item in results),
        "results": results,
    }
