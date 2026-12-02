"""Provider and host capacity are admitted before the long execution Activity.

Source issues: MoonLadderStudios/MoonMind#3878 (AC4, AC6, AC7, AC10, AC12,
invariants 6, 7, 10, 12) and MoonLadderStudios/MoonMind#3880 (remaining
implementation 1, 3-5; AC1, AC3-AC5).

The behaviour under test is the target flow's ordering: request Provider
Profile capacity, wait durably when unavailable, reserve provisional
generic-host capacity, and only then start ``integration.omnigent.execute``.
The wait must be workflow state — a timer and a signal — never an Activity that
holds an execution slot open.

The ticket that crosses into the Activity is the second half of the contract.
It must bind the committed plan, this run's step and request identity, and the
credential generation admitted against, and the manager must record that same
fence — otherwise the Activity has nothing to inspect and would be back to
acquiring capacity inside the execution slot.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from temporalio.common import RetryPolicy
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    CancelledError,
    TimeoutType,
)
from temporalio.exceptions import TimeoutError as TemporalTimeoutError

from moonmind.omnigent.harness_platform.execution_plan import (
    compute_model_config_digest,
    create_execution_plan_envelope,
)
from moonmind.omnigent.runtime_bindings import stable_binding_id
from moonmind.schemas.agent_runtime_models import (
    ADMITTED_PROVIDER_CAPACITY_SCHEMA_V2,
    AgentExecutionRequest,
    AgentRunResult,
    AgentRuntimeStepExecutionLaunch,
)
from moonmind.schemas.omnigent_session_models import OmnigentSessionAdmissionDecision
from moonmind.workflows.temporal.activities.omnigent_session_activities import (
    _plan_capacity_authority,
)
from moonmind.workflows.temporal.workflows import agent_run as agent_run_module
from moonmind.workflows.temporal.workflows.agent_run import (
    OMNIGENT_MULTI_PROFILE_ADMISSION_REJECTION_PATCH_ID,
    OMNIGENT_PRE_ACTIVITY_CAPACITY_ADMISSION_PATCH_ID,
    MoonMindAgentRun,
)
from moonmind.workflows.temporal.workflows.run import (
    MoonMindRunWorkflow,
    MoonMindUserWorkflow,
)


def _configure_workflow_runtime(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Install a deterministic workflow context and record every timer sleep."""

    slept: list[float] = []

    workflow_info = type(
        "WorkflowInfo",
        (),
        {
            "task_queue": "mm.workflow.user.v2",
            "namespace": "default",
            "workflow_id": "agent-run-1",
            "run_id": "run-1",
            "search_attributes": {},
            "parent": None,
        },
    )
    logger = type(
        "Logger",
        (),
        {
            "info": lambda *a, **k: None,
            "warning": lambda *a, **k: None,
            "error": lambda *a, **k: None,
        },
    )
    monkeypatch.setattr(agent_run_module.workflow, "info", workflow_info)
    monkeypatch.setattr(agent_run_module.workflow, "logger", logger)
    monkeypatch.setattr(agent_run_module.workflow, "patched", lambda _pid: True)
    monkeypatch.setattr(
        agent_run_module.workflow, "now", lambda: datetime.now(timezone.utc)
    )

    async def fake_sleep(duration: timedelta) -> None:
        slept.append(duration.total_seconds())

    monkeypatch.setattr(agent_run_module.workflow, "sleep", fake_sleep)
    return slept


def _capture_release_signals(
    monkeypatch: pytest.MonkeyPatch, run: "_RecordingRun"
) -> None:
    """Route the release path's external handle back into the run's log."""

    def _handle(_workflow_id: str):
        async def signal(name, payload=None):
            run.signals.append((name, dict(payload or {})))

        return SimpleNamespace(signal=signal)

    monkeypatch.setattr(
        agent_run_module.workflow, "get_external_workflow_handle", _handle
    )


PLAN_REF = "omnigent-execution-plan:sha256:" + "1" * 64
OTHER_PLAN_REF = "omnigent-execution-plan:sha256:" + "3" * 64


def _plan_binding(plan_ref: str = PLAN_REF) -> dict[str, Any]:
    """The execution-plan binding the production start path actually authors."""

    digest = "sha256:" + plan_ref.rsplit(":", 1)[-1]
    return {
        "planRef": plan_ref,
        "planDigest": digest,
        "planArtifactRef": "artifact:omnigent-execution-plan",
        "taskInputSnapshotRef": "artifact:omnigent-task-input",
        "taskInputSnapshotDigest": "sha256:" + "2" * 64,
    }


def _omnigent_request(
    *,
    plan_binding: str | None = None,
    plan_ref_parameter: str | None = PLAN_REF,
    **parameters: Any,
) -> AgentExecutionRequest:
    """Build a request in either committed-plan shape.

    ``plan_binding`` is the authority the plan-bound generic-host lane is
    selected by and the only one the API and scheduler start paths author.
    ``plan_ref_parameter`` is the optional workflow-authored parameter that
    ``MoonMindRunWorkflow`` writes only when the caller supplied a
    workflow-level ``executionPlanRef``. Both shapes reach this admission code,
    so both are exercised.
    """

    binding = _plan_binding(plan_binding) if plan_binding else None
    payload: dict[str, Any] = {"publishMode": "none"}
    if plan_ref_parameter:
        payload["executionPlanRef"] = plan_ref_parameter
    if binding is not None:
        # run.py keeps the authored binding in ``parameters`` as well.
        payload["omnigentExecutionPlan"] = dict(binding)
    payload.update(parameters)
    return AgentExecutionRequest(
        agentKind="external" if binding is not None else "managed",
        agentId="omnigent",
        executionProfileRef="opencode-zen-free",
        omnigentExecutionPlan=binding,
        correlationId="corr-1",
        idempotencyKey="idem-1",
        instructionRef="artifact:instructions",
        parameters=payload,
        workspaceSpec={},
    )


def _admission(
    *,
    profile_ref: str | None = "opencode-zen-free",
    runtime_id: str | None = "opencode",
    capacity_scope_ref: str | None = "opencode-zen:contributor-free",
    credential_generation: int | None = 7,
    extra_profiles: tuple[tuple[str, str], ...] = (),
    host_class_ref: str | None = "omnigent-opencode@1",
) -> Any:
    """The frozen admission decision, in the production model's own shape."""

    profiles = []
    if profile_ref and runtime_id:
        profiles.append(
            {
                "providerProfileRef": profile_ref,
                "providerRuntimeId": runtime_id,
                "capacityScopeRef": capacity_scope_ref,
                "credentialGeneration": credential_generation,
            }
        )
    profiles.extend(
        {
            "providerProfileRef": ref,
            "providerRuntimeId": runtime,
            "capacityScopeRef": None,
            "credentialGeneration": 1,
        }
        for ref, runtime in extra_profiles
    )
    return OmnigentSessionAdmissionDecision.model_validate(
        {
            "admitted": True,
            "reasonCode": "enabled",
            "admissionMode": "enabled",
            "executionRealizerRef": "generic-omnigent-host@1",
            "providerProfileRef": profile_ref,
            "providerRuntimeId": runtime_id,
            "capacityScopeRef": capacity_scope_ref,
            "capacityProfiles": profiles,
            "hostClassRef": host_class_ref,
            "capacityAcquisitionOwner": "workflow",
        }
    )


class _RecordingRun(MoonMindAgentRun):
    """An AgentRun whose manager and activity boundaries are observable."""

    def __init__(self) -> None:
        super().__init__()
        self.signals: list[tuple[str, dict[str, Any]]] = []
        self.activity_calls: list[tuple[str, Any]] = []
        self.parent_states: list[tuple[str, str]] = []
        self.host_decisions: list[dict[str, Any]] = []
        self.manager_states: list[dict[str, Any]] = []
        #: Admission decisions the evaluate activity serves, in order. Empty
        #: means every read returns the same authority this run started with.
        self.admission_decisions: list[Any] = []
        self.grant_on_signal = True

    async def _ensure_manager_and_signal(
        self, manager_id, runtime_id, *, request_slot=True, **kwargs
    ):
        if request_slot:
            self.signals.append(("request_slot", dict(kwargs)))
            if self.grant_on_signal:
                self._assigned_profile_id = kwargs.get("execution_profile_ref")
                self.slot_assigned_event.set()

        recorder = self

        class _Handle:
            async def signal(self, name, payload=None):
                recorder.signals.append((name, dict(payload or {})))

        return _Handle()

    async def _sync_manager_profiles(self, **kwargs) -> int:
        return 1

    async def _signal_parent_child_state_changed(self, parent_info, state, reason):
        self.parent_states.append((state, reason))

    async def _inspected_provider_slot_waiting_reason(self, **kwargs) -> str:
        return "Waiting for provider capacity."

    async def _manager_state_for_slot_wait(self, **kwargs) -> dict[str, Any]:
        return self.manager_states.pop(0) if self.manager_states else {}

    async def _execute_routed_activity(self, name, payload=None, **kwargs):
        self.activity_calls.append((name, payload))
        if name == "omnigent.admit_generic_host_capacity":
            return self.host_decisions.pop(0) if self.host_decisions else {
                "admitted": True
            }
        if name == "omnigent.evaluate_session_admission":
            decision = (
                self.admission_decisions.pop(0)
                if self.admission_decisions
                else _admission()
            )
            return decision.model_dump(mode="json", by_alias=True)
        return {}

    def _get_logger(self):
        return SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
        )


@pytest.mark.asyncio
async def test_admission_returns_request_carrying_workflow_owned_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invariant 6 / #3880 requirement 1: the ticket binds the whole authority."""

    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()

    admitted = await run._admit_omnigent_capacity_before_execution(
        request=_omnigent_request(), admission=_admission(), parent_info=None
    )

    capacity = admitted.admitted_provider_capacity
    assert capacity is not None
    assert capacity.schema_version == ADMITTED_PROVIDER_CAPACITY_SCHEMA_V2
    assert capacity.lease_owner_id == "agent-run-1"
    assert capacity.profile_refs == ("opencode-zen-free",)
    assert capacity.profiles[0].provider_runtime_id == "opencode"
    assert capacity.profiles[0].capacity_scope_ref == "opencode-zen:contributor-free"
    assert capacity.profiles[0].credential_generation == 7
    assert capacity.execution_plan_ref == PLAN_REF
    assert capacity.agent_run_workflow_id == "agent-run-1"
    assert capacity.agent_run_run_id == "run-1"
    assert capacity.step_execution_id == "idem-1"
    assert capacity.idempotency_key == "idem-1"
    assert capacity.admission_epoch == 1
    # The ticket carries identity only: no secret, credential or host detail.
    payload = capacity.model_dump(mode="json", by_alias=True)
    assert "secret" not in str(payload).lower()


@pytest.mark.asyncio
async def test_the_manager_records_the_same_fence_the_activity_inspects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3880 requirement 2: without a recorded fence there is nothing to inspect."""

    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()

    await run._admit_omnigent_capacity_before_execution(
        request=_omnigent_request(), admission=_admission(), parent_info=None
    )

    request_slot = next(
        payload for name, payload in run.signals if name == "request_slot"
    )
    assert request_slot["lease_metadata"] == {
        "stepExecutionId": "idem-1",
        "idempotencyKey": "idem-1",
        "executionPlanRef": PLAN_REF,
        "credentialGeneration": 7,
    }


@pytest.mark.asyncio
async def test_a_plan_without_its_committed_plan_ref_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unbound ticket could be replayed against another plan."""

    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()
    request = _omnigent_request()
    request = request.model_copy(update={"parameters": {"publishMode": "none"}})

    with pytest.raises(ApplicationError) as exc_info:
        await run._admit_omnigent_capacity_before_execution(
            request=request, admission=_admission(), parent_info=None
        )

    assert exc_info.value.type == "ProviderProfileCapacityAuthorityMissing"
    assert run.signals == []


@pytest.mark.asyncio
async def test_a_multi_profile_plan_is_rejected_before_any_capacity_is_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3880 requirement 4 / AC4: rejected explicitly, not routed to a side path.

    The ProviderProfileManager ledger holds at most one lease per requester
    workflow, so a workflow-owned all-required admission across several
    profiles cannot be expressed without a second capacity ledger. Saying so
    before execution is the supported behaviour; silently falling back to
    Activity-side queueing is not.

    This is the defense-in-depth guard inside the admission helper. The branch
    a production multi-profile plan actually takes is the workflow gate — see
    ``test_a_new_activity_owned_plan_is_rejected_before_execution`` — because
    ``_plan_capacity_authority`` classifies such a plan as Activity-owned and
    returns no profile refs at all.
    """

    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()

    with pytest.raises(ApplicationError) as exc_info:
        await run._admit_omnigent_capacity_before_execution(
            request=_omnigent_request(),
            admission=_admission(
                extra_profiles=(("second-profile", "opencode"),)
            ),
            parent_info=None,
        )

    assert exc_info.value.type == "MultiProfileCapacityAdmissionUnsupported"
    assert exc_info.value.non_retryable is True
    assert run.signals == []
    assert run.activity_calls == []


@pytest.mark.asyncio
async def test_a_history_recorded_without_capacity_profiles_still_admits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retained histories carry the flat #3878 authority and must keep working."""

    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()
    admission = SimpleNamespace(
        provider_profile_ref="opencode-zen-free",
        provider_runtime_id="opencode",
        capacity_scope_ref="opencode-zen:contributor-free",
    )

    admitted = await run._admit_omnigent_capacity_before_execution(
        request=_omnigent_request(), admission=admission, parent_info=None
    )

    capacity = admitted.admitted_provider_capacity
    assert capacity.profile_refs == ("opencode-zen-free",)
    assert capacity.profiles[0].credential_generation is None


@pytest.mark.asyncio
async def test_host_admission_names_the_reservation_not_a_bare_precheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3880 requirement 5: pre-admission and allocation resolve one host lease."""

    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()

    await run._admit_omnigent_capacity_before_execution(
        request=_omnigent_request(), admission=_admission(), parent_info=None
    )

    _, payload = next(
        item
        for item in run.activity_calls
        if item[0] == "omnigent.admit_generic_host_capacity"
    )
    assert payload["executionPlanRef"] == PLAN_REF
    assert payload["idempotencyKey"] == "idem-1"
    assert payload["hostClassRef"] == "omnigent-opencode@1"


@pytest.mark.asyncio
async def test_provider_capacity_is_requested_before_host_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The target flow's order is load-bearing: a host is reserved after a slot."""

    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()

    await run._admit_omnigent_capacity_before_execution(
        request=_omnigent_request(), admission=_admission(), parent_info=None
    )

    assert run.signals[0][0] == "request_slot"
    assert [name for name, _ in run.activity_calls] == [
        "omnigent.admit_generic_host_capacity"
    ]


@pytest.mark.asyncio
async def test_waiting_for_host_capacity_uses_a_timer_not_an_activity_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invariant 6/7: an oversubscribed machine parks a timer, not an Activity."""

    slept = _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()
    run.host_decisions = [
        {
            "admitted": False,
            "retryAfterSeconds": 30,
            "waitingReason": (
                "Waiting for generic host capacity; "
                "missing_condition=generic_host_capacity."
            ),
        },
        {"admitted": True},
    ]

    await run._await_omnigent_host_capacity(parent_info=None)

    assert slept == [30]
    assert run.parent_states == [
        (
            "awaiting_slot",
            "Waiting for generic host capacity; "
            "missing_condition=generic_host_capacity.",
        )
    ]
    # The admission read is a short control activity, polled — never held open.
    assert [name for name, _ in run.activity_calls] == [
        "omnigent.admit_generic_host_capacity",
        "omnigent.admit_generic_host_capacity",
    ]


@pytest.mark.asyncio
async def test_unreadable_host_admission_payload_does_not_widen_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A malformed decision must block and retry, never be read as admitted."""

    slept = _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()
    run.host_decisions = ["nonsense", {"admitted": True}]

    await run._await_omnigent_host_capacity(parent_info=None)

    assert slept == [agent_run_module._OMNIGENT_HOST_CAPACITY_RETRY_SECONDS]


@pytest.mark.asyncio
async def test_host_capacity_refusal_releases_provider_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Capacity acquired for an execution that never starts goes back at once."""

    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()
    _capture_release_signals(monkeypatch, run)

    async def refuse(**kwargs):
        raise ApplicationError("no host capacity", non_retryable=True)

    run._await_omnigent_host_capacity = refuse  # type: ignore[method-assign]

    with pytest.raises(ApplicationError, match="no host capacity"):
        await run._admit_omnigent_capacity_before_execution(
            request=_omnigent_request(), admission=_admission(), parent_info=None
        )

    assert ("release_slot", {
        "requester_workflow_id": "agent-run-1",
        "profile_id": "opencode-zen-free",
    }) in [(name, payload) for name, payload in run.signals if name == "release_slot"]


@pytest.mark.asyncio
async def test_missing_capacity_authority_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invariant 12: an explicit plan never guesses its capacity ledger."""

    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()

    with pytest.raises(ApplicationError) as exc_info:
        await run._admit_omnigent_capacity_before_execution(
            request=_omnigent_request().model_copy(
                update={"execution_profile_ref": None}
            ),
            admission=_admission(profile_ref=None, runtime_id=None),
            parent_info=None,
        )

    assert exc_info.value.type == "ProviderProfileCapacityAuthorityMissing"
    assert run.activity_calls == []


@pytest.mark.asyncio
async def test_manager_granting_another_profile_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invariant 12: capacity pressure never reroutes an explicit plan."""

    _configure_workflow_runtime(monkeypatch)

    class _WrongProfileRun(_RecordingRun):
        async def _ensure_manager_and_signal(
            self, manager_id, runtime_id, *, request_slot=True, **kwargs
        ):
            handle = await super()._ensure_manager_and_signal(
                manager_id, runtime_id, request_slot=request_slot, **kwargs
            )
            if request_slot:
                self._assigned_profile_id = "some-other-profile"
            return handle

    run = _WrongProfileRun()
    _capture_release_signals(monkeypatch, run)

    with pytest.raises(ApplicationError) as exc_info:
        await run._admit_omnigent_capacity_before_execution(
            request=_omnigent_request(), admission=_admission(), parent_info=None
        )

    assert exc_info.value.type == "ProviderProfileSelectionConflict"
    released = [payload for name, payload in run.signals if name == "release_slot"]
    assert released == [
        {
            "requester_workflow_id": "agent-run-1",
            "profile_id": "some-other-profile",
        }
    ]


@pytest.mark.asyncio
async def test_release_is_a_noop_when_the_workflow_owns_no_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retry loop must not release a lease this workflow no longer owns."""

    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()

    await run._release_omnigent_provider_capacity(request=_omnigent_request())

    assert run.signals == []


@pytest.mark.asyncio
async def test_release_clears_ownership_so_it_happens_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()
    _capture_release_signals(monkeypatch, run)
    await run._admit_omnigent_capacity_before_execution(
        request=_omnigent_request(), admission=_admission(), parent_info=None
    )

    request = _omnigent_request()
    await run._release_omnigent_provider_capacity(request=request)
    signals_after_first = len(run.signals)
    await run._release_omnigent_provider_capacity(request=request)

    assert len(run.signals) == signals_after_first
    assert run._omnigent_capacity_profile_id is None


def test_effective_capacity_suffix_names_the_limiting_layer() -> None:
    """AC11: a lower effective limit is distinguishable from the ceiling."""

    suffix = MoonMindAgentRun._effective_capacity_suffix(
        {"configured_capacity": 8, "effective_capacity": 2}
    )

    assert "effective_capacity=2" in suffix
    assert "limiting_layer=provider_adaptive_backpressure" in suffix


def test_effective_capacity_suffix_is_silent_at_the_ceiling() -> None:
    """No backpressure means no extra reason text to mislead the operator."""

    assert (
        MoonMindAgentRun._effective_capacity_suffix(
            {"configured_capacity": 8, "effective_capacity": 8}
        )
        == ""
    )
    # A pre-#3878 manager reports neither field and must not be guessed at.
    assert MoonMindAgentRun._effective_capacity_suffix({"max_parallel_runs": 8}) == ""


def test_profile_id_from_manager_lease_reads_the_held_profile() -> None:
    """A grant that lands while the signal is in flight must be recognized."""

    assert (
        MoonMindAgentRun._profile_id_from_manager_lease(
            {"requester_profile_id": "opencode-zen-free"}
        )
        == "opencode-zen-free"
    )
    assert MoonMindAgentRun._profile_id_from_manager_lease({}) is None
    assert (
        MoonMindAgentRun._profile_id_from_manager_lease({"requester_profile_id": " "})
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("observation", ["failed", "unknown", "malformed"])
async def test_provider_queue_preserves_request_when_reconciliation_is_inconclusive(
    monkeypatch: pytest.MonkeyPatch,
    observation: str,
) -> None:
    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()
    run.grant_on_signal = False
    waits = []
    inspections = []

    async def wait_for_slot(predicate, timeout):
        waits.append(timeout)
        raise TimeoutError

    async def inspect(**kwargs):
        inspections.append(kwargs)
        if len(inspections) == 1:
            if observation == "failed":
                raise RuntimeError("manager observation timed out")
            if observation == "malformed":
                return {"running": False, "error": "invalid_manager_state_payload"}
            return {"running": True, "inspection_succeeded": False}
        return {
            "running": True,
            "inspection_succeeded": True,
            "requester_profile_id": "opencode-zen-free",
            "requester_fencing_generation": 7,
        }

    monkeypatch.setattr(agent_run_module.workflow, "wait_condition", wait_for_slot)
    monkeypatch.setattr(run, "_manager_state_for_slot_wait", inspect)

    await run._admit_omnigent_provider_capacity(
        request=_omnigent_request(),
        parent_info=None,
        profile_id="opencode-zen-free",
        runtime_id="opencode",
    )

    assert len(waits) == 2
    assert len([name for name, _ in run.signals if name == "request_slot"]) == 1
    assert run._assigned_profile_id == "opencode-zen-free"
    assert run._assigned_slot_fencing_generation == 7


@pytest.mark.asyncio
async def test_inconclusive_provider_queue_reconciliation_keeps_original_wait_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_workflow_runtime(monkeypatch)
    monkeypatch.setattr(
        agent_run_module, "_OMNIGENT_CAPACITY_WAIT_CEILING_SECONDS", 240
    )
    run = _RecordingRun()
    run.grant_on_signal = False
    clock = {"now": datetime(2026, 10, 18, tzinfo=timezone.utc)}
    waits = []
    monkeypatch.setattr(agent_run_module.workflow, "now", lambda: clock["now"])

    async def wait_for_slot(predicate, timeout):
        waits.append(timeout.total_seconds())
        clock["now"] += timeout
        raise TimeoutError

    async def inspect(**kwargs):
        clock["now"] += timedelta(seconds=80)
        raise RuntimeError("manager observation timed out")

    monkeypatch.setattr(agent_run_module.workflow, "wait_condition", wait_for_slot)
    monkeypatch.setattr(run, "_manager_state_for_slot_wait", inspect)

    with pytest.raises(ApplicationError) as failure:
        await run._admit_omnigent_provider_capacity(
            request=_omnigent_request(),
            parent_info=None,
            profile_id="opencode-zen-free",
            runtime_id="opencode",
        )

    assert failure.value.type == "SlotAcquisitionTimeout"
    assert "240s" in str(failure.value)
    assert waits == [120, 40]
    assert len([name for name, _ in run.signals if name == "request_slot"]) == 1


@pytest.mark.asyncio
async def test_canceled_manager_observation_stops_capacity_wait_without_rerequest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()
    run.grant_on_signal = False
    clock = {"now": datetime(2026, 10, 18, tzinfo=timezone.utc)}
    monkeypatch.setattr(agent_run_module.workflow, "now", lambda: clock["now"])
    monkeypatch.setattr(
        agent_run_module, "_OMNIGENT_CAPACITY_WAIT_CEILING_SECONDS", 240
    )
    cancellation = ActivityError(
        "manager observation canceled",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="provider_profile.manager_state",
        activity_id="observation",
        retry_state=None,
    )
    cancellation.__cause__ = CancelledError("workflow canceled")

    async def wait_for_slot(predicate, timeout):
        clock["now"] += timeout
        raise TimeoutError

    async def inspect(**kwargs):
        raise cancellation

    monkeypatch.setattr(agent_run_module.workflow, "wait_condition", wait_for_slot)
    monkeypatch.setattr(run, "_manager_state_for_slot_wait", inspect)
    with pytest.raises(ActivityError) as failure:
        await run._admit_omnigent_provider_capacity(
            request=_omnigent_request(),
            parent_info=None,
            profile_id="opencode-zen-free",
            runtime_id="opencode",
        )

    assert failure.value is cancellation
    assert len([name for name, _ in run.signals if name == "request_slot"]) == 1


@pytest.mark.asyncio
async def test_release_is_ordered_after_the_execution_activity_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invariant 10: capacity goes back only once the Activity's cleanup is done."""

    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()
    _capture_release_signals(monkeypatch, run)
    ordering: list[str] = []

    async def signal(name, payload=None):
        ordering.append(f"release:{name}")

    monkeypatch.setattr(
        agent_run_module.workflow,
        "get_external_workflow_handle",
        lambda _id: SimpleNamespace(signal=signal),
    )

    request = await run._admit_omnigent_capacity_before_execution(
        request=_omnigent_request(), admission=_admission(), parent_info=None
    )
    try:
        ordering.append("activity:start")
        raise ApplicationError("execution failed", non_retryable=True)
    except ApplicationError:
        ordering.append("activity:cleanup-complete")
    finally:
        await run._release_omnigent_provider_capacity(request=request)

    assert ordering == [
        "activity:start",
        "activity:cleanup-complete",
        "release:release_slot",
    ]


@pytest.mark.asyncio
async def test_a_cancelled_workflow_defers_release_to_manager_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Releasing mid-cancellation could free capacity while the host still runs."""

    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()

    async def cancelled_signal(name, payload=None):
        raise asyncio.CancelledError()

    monkeypatch.setattr(
        agent_run_module.workflow,
        "get_external_workflow_handle",
        lambda _id: SimpleNamespace(signal=cancelled_signal),
    )
    request = await run._admit_omnigent_capacity_before_execution(
        request=_omnigent_request(), admission=_admission(), parent_info=None
    )

    with pytest.raises(asyncio.CancelledError):
        await run._release_omnigent_provider_capacity(request=request)

    # No release was signalled; the manager reclaims the lease when this
    # workflow ends, which is never before the Activity stops using its host.
    assert [name for name, _ in run.signals if name == "release_slot"] == []


class _ExecutingRun(_RecordingRun):
    """A run whose execution Activity returns a scripted sequence of results."""

    def __init__(self, results: list[Any]) -> None:
        super().__init__()
        self.results = list(results)
        self.executions: list[AgentExecutionRequest] = []
        self.execution_options: list[dict[str, Any]] = []
        self.capacity_states: list[str] = []

    async def _execute_routed_activity(self, name, payload=None, **kwargs):
        if name.startswith("integration.omnigent."):
            self.executions.append(payload)
            self.execution_options.append(dict(kwargs))
            self.capacity_states.append(self._omnigent_capacity_state)
            return self.results.pop(0)
        return await super()._execute_routed_activity(name, payload, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("timing", "reported_timing"),
    [
        ({}, {}),
        ({"retryAfterSeconds": 14400}, {"retry_after_seconds": 14400}),
        ({"resetAt": "2026-12-02T16:00:00Z"}, {"reset_at": "2026-12-02T16:00:00Z"}),
    ],
)
@pytest.mark.parametrize("metadata_only", [False, True])
async def test_provider_quota_is_reported_before_releasing_admitted_profile(
    monkeypatch, timing, reported_timing, metadata_only
):
    _configure_workflow_runtime(monkeypatch)
    provider_failure = {
        "providerErrorCode": "native_turn_error",
        "providerErrorClass": "rate_limit",
        "retryDisposition": "wait",
        **timing,
    }
    result = {
        "executionState": "failed",
        "failureClass": "integration_error",
        "retryDisposition": "wait",
    }
    if metadata_only:
        result["metadata"] = {"providerFailure": provider_failure}
    else:
        result["providerFailure"] = provider_failure
    run = _ExecutingRun([result])
    _capture_release_signals(monkeypatch, run)

    await _run_execution(run)

    lifecycle = [
        (name, data) for name, data in run.signals
        if name in {"report_cooldown", "release_slot"}
    ]
    assert [name for name, _ in lifecycle] == ["report_cooldown", "release_slot"]
    report, release = (data for _, data in lifecycle)
    assert release["profile_id"] == "opencode-zen-free"
    assert report == {
        "profile_id": release["profile_id"],
        "requester_workflow_id": release["requester_workflow_id"],
        "failure_class": "rate_limit",
        **reported_timing,
    }


@pytest.mark.asyncio
async def test_remediation_lease_identities_survive_the_execution_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replay the long-identity grant that stranded a run after slot assignment."""

    fixture = (
        Path(__file__).resolve().parents[4]
        / "integration/omnigent/fixtures/remediation_lease_grant.json"
    )
    lease = json.loads(fixture.read_text())["leases"][0]
    _configure_workflow_runtime(monkeypatch)
    owner_id = lease["workflow_id"]
    step_id = lease["stepExecutionId"]
    request_id = lease["idempotencyKey"]
    workflow_id = owner_id.split(":agent:", 1)[0]
    run_id = step_id[len(workflow_id) + 1:][:36]
    logical_step_id = step_id[len(workflow_id) + len(run_id) + 2:].removesuffix(
        ":execution:1"
    )
    monkeypatch.setattr(
        agent_run_module.workflow,
        "info",
        lambda: SimpleNamespace(
            task_queue="mm.workflow.user.v2",
            namespace="default", workflow_id=owner_id, run_id="run-1",
            search_attributes={}, parent=None,
        ),
    )
    request = _omnigent_request().model_copy(update={
        "idempotency_key": request_id,
        "step_execution": AgentRuntimeStepExecutionLaunch(
            workflowId=workflow_id, runId=run_id,
            logicalStepId=logical_step_id,
            executionOrdinal=1, stepExecutionId=step_id,
            runtimeContextPolicy="fresh_agent_run",
        ),
    })
    run = _ExecutingRun([{"summary": "completed"}])
    _capture_release_signals(monkeypatch, run)
    admission = await run._evaluate_omnigent_session_admission(
        request, include_execution_plan_ref=True
    )
    await run._execute_omnigent_with_admitted_capacity(
        act_name="integration.omnigent.execute",
        request=request, admission=admission, parent_info=None,
        stc_seconds=600, admit_capacity_before_activity=True,
        execution_plan_admission=True,
    )

    assert len(request_id) > 255
    admission_payload = next(
        payload for name, payload in run.activity_calls
        if name == "omnigent.evaluate_session_admission"
    )
    assert admission_payload["workflowId"] == workflow_id
    assert admission_payload["stepExecutionId"] == step_id
    assert admission_payload["agentRunId"] == owner_id
    assert all(
        len(admission_payload[field]) <= 255
        for field in ("workflowId", "stepExecutionId", "agentRunId")
    )
    assert len(run.executions) == 1
    # Deserialize the same payload shape the Activity receives from Temporal.
    received = AgentExecutionRequest.model_validate_json(
        run.executions[0].model_dump_json(by_alias=True)
    )
    capacity = received.admitted_provider_capacity
    assert capacity.lease_owner_id == owner_id
    assert capacity.agent_run_workflow_id == owner_id
    assert capacity.step_execution_id == step_id
    assert capacity.idempotency_key == received.idempotency_key == request_id
    grant = next(p for name, p in run.signals if name == "request_slot")
    assert grant["lease_metadata"]["idempotencyKey"] == request_id
    assert grant["lease_metadata"]["stepExecutionId"] == step_id
    release = next(p for name, p in run.signals if name == "release_slot")
    assert release["requester_workflow_id"] == owner_id


async def _run_execution(run: _ExecutingRun) -> tuple[Any, Any]:
    return await run._execute_omnigent_with_admitted_capacity(
        act_name="integration.omnigent.execute",
        request=_omnigent_request(),
        admission=_admission(),
        parent_info=None,
        stc_seconds=600,
        admit_capacity_before_activity=True,
        execution_plan_admission=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("resume_enabled", [False, True])
async def test_lost_activity_ack_resumes_exact_admission_before_release(monkeypatch, resume_enabled):
    """Replay the incident's heartbeat loss at the actual admission handoff."""
    _configure_workflow_runtime(monkeypatch)
    monkeypatch.setattr(agent_run_module.workflow, "patched", lambda marker:
        resume_enabled if marker == "omnigent-resume-owned-admission-v1" else True)

    class InterruptedRun(_ExecutingRun):
        async def _execute_routed_activity(self, name, payload=None, **kwargs):
            if name.startswith("integration.omnigent.") and not self.executions:
                self.executions.append(payload)
                raise TimeoutError("captured heartbeat acknowledgment loss")
            return await super()._execute_routed_activity(name, payload, **kwargs)

    run = InterruptedRun([{"summary": "reconciled terminal result"}])
    _capture_release_signals(monkeypatch, run)
    with pytest.raises(TimeoutError):
        await _run_execution(run)
    releases = [name for name, _ in run.signals if name == "release_slot"]
    assert len(releases) == (0 if resume_enabled else 1)
    result, _ = await _run_execution(run)
    assert result["summary"] == "reconciled terminal result"
    first, second = run.executions
    if resume_enabled:
        assert first.model_dump(by_alias=True) == second.model_dump(by_alias=True)
        assert len([name for name, _ in run.signals if name == "request_slot"]) == 1
    else:
        assert second.admitted_provider_capacity.admission_epoch == first.admitted_provider_capacity.admission_epoch + 1
    assert run._omnigent_pending_request is None


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["x" * 40_000, "é" * 20_000], ids=["ascii", "multibyte"])
@pytest.mark.parametrize("preflight_enabled", [True, False])
@pytest.mark.parametrize("activity_name", [
    "integration.omnigent.execute", "integration.omnigent.profile_bound_execute",
])
async def test_capacity_payload_budget_precedes_grant_and_preserves_recorded_path(
    monkeypatch: pytest.MonkeyPatch, key: str, preflight_enabled: bool,
    activity_name: str,
) -> None:
    """The key fits on input but its ticket copy exceeds the handoff budget."""

    _configure_workflow_runtime(monkeypatch)
    monkeypatch.setattr(
        agent_run_module.workflow, "patched",
        lambda marker: (
            preflight_enabled
            if marker == agent_run_module.OMNIGENT_CAPACITY_PAYLOAD_PREFLIGHT_PATCH_ID
            else True
        ),
    )
    request = _production_started_omnigent_request().model_copy(
        update={"idempotency_key": key}
    )
    # Initial deserialization must accept the value; the guard must account for
    # the future ticket, not simply check this smaller initial payload.
    request = AgentExecutionRequest.model_validate_json(
        request.model_dump_json(by_alias=True)
    )
    budget = agent_run_module.OMNIGENT_EXECUTION_HANDOFF_MAX_BYTES
    assert len(request.model_dump_json(by_alias=True).encode("utf-8")) < budget
    run = _ExecutingRun([{"summary": "completed"}])
    _capture_release_signals(monkeypatch, run)

    async def execute():
        return await run._execute_omnigent_with_admitted_capacity(
            act_name=activity_name, request=request, admission=_admission(),
            parent_info=None, stc_seconds=600,
            admit_capacity_before_activity=True, execution_plan_admission=True,
        )

    if preflight_enabled:
        with pytest.raises(ApplicationError) as error:
            await execute()
        assert error.value.type == "AgentExecutionPayloadTooLarge"
        assert error.value.non_retryable
        assert run.signals == []
        assert run.activity_calls == []
        assert run.executions == []
    else:
        # Histories without the marker retain their scheduled invocation. The
        # new size policy cannot strand an already-held lease during replay.
        await execute()
        assert len(run.executions) == 1
        serialized = run.executions[0].model_dump_json(by_alias=True).encode("utf-8")
        assert len(serialized) > budget
        assert run.executions[0].admitted_provider_capacity.idempotency_key == key
        assert [name for name, _ in run.signals] == ["request_slot", "release_slot"]


def _capacity_failure(code: str) -> dict[str, Any]:
    return {
        "summary": f"failed ({code})",
        "failureClass": "integration_error",
        "providerErrorCode": code,
    }


def test_only_recoverable_capacity_codes_return_a_run_to_waiting() -> None:
    """AC5: a lost slot is recoverable; a real failure must stay terminal."""

    for code in (
        "OMNIGENT_HOST_CAPACITY_UNAVAILABLE",
        "OMNIGENT_PROVIDER_LEASE_UNAVAILABLE",
        "OMNIGENT_CREDENTIAL_GENERATION_FENCED",
    ):
        assert (
            MoonMindAgentRun._omnigent_capacity_requeue_reason(
                _capacity_failure(code)
            )
            is not None
        )
    for code in (
        "OMNIGENT_HOST_LAUNCH_FAILED",
        "OMNIGENT_PROVIDER_PROFILE_INCOMPATIBLE",
        "OMNIGENT_MODEL_UNAVAILABLE",
        "",
    ):
        assert (
            MoonMindAgentRun._omnigent_capacity_requeue_reason(
                _capacity_failure(code)
            )
            is None
        )
    assert (
        MoonMindAgentRun._omnigent_capacity_requeue_reason(
            AgentRunResult(
                summary="lost the slot",
                failureClass="integration_error",
                providerErrorCode="OMNIGENT_HOST_CAPACITY_UNAVAILABLE",
            )
        )
        is not None
    )
    assert MoonMindAgentRun._omnigent_capacity_requeue_reason({}) is None


@pytest.mark.asyncio
async def test_a_host_slot_lost_after_admission_requeues_instead_of_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC5: durable requeue, no leaked provider capacity, no duplicate host."""

    _configure_workflow_runtime(monkeypatch)
    run = _ExecutingRun(
        [
            _capacity_failure("OMNIGENT_HOST_CAPACITY_UNAVAILABLE"),
            {"summary": "done"},
        ]
    )
    _capture_release_signals(monkeypatch, run)

    result, admitted_at = await _run_execution(run)

    assert result == {"summary": "done"}
    assert admitted_at is not None
    assert len(run.executions) == 2
    # The lost attempt released its provider capacity before requeueing, and the
    # retry queued for a fresh grant under the same owner.
    releases = [name for name, _ in run.signals if name == "release_slot"]
    assert len(releases) == 2
    requests = [payload for name, payload in run.signals if name == "request_slot"]
    assert len(requests) == 2
    assert {payload["execution_profile_ref"] for payload in requests} == {
        "opencode-zen-free"
    }
    # Both attempts name the same run and request identity, so neither can be
    # confused with another run's demand. The admission epoch separates them:
    # the lost attempt's host reservation was released with it, so the
    # re-admitted attempt asks about its own reservation rather than reading a
    # cleaned row as if it still held a host.
    host_payloads = [
        payload
        for name, payload in run.activity_calls
        if name == "omnigent.admit_generic_host_capacity"
    ]
    assert len({payload["idempotencyKey"] for payload in host_payloads}) == 1
    assert [payload["admissionEpoch"] for payload in host_payloads] == [1, 2]
    waiting_reasons = [
        reason for state, reason in run.parent_states if state == "awaiting_slot"
    ]
    assert len(waiting_reasons) == 3
    assert "waiting for generic host capacity" in waiting_reasons[0]
    assert "generic host capacity was lost after admission" in waiting_reasons[1]
    assert "waiting for generic host capacity" in waiting_reasons[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("seed_lineage_patch", [False, True])
async def test_a_re_admission_is_a_fresh_ticket_not_the_stale_one(
    monkeypatch: pytest.MonkeyPatch, seed_lineage_patch,
) -> None:
    """Requirement 2: re-admission returns to the workflow owner, epoch bumped."""

    _configure_workflow_runtime(monkeypatch)
    monkeypatch.setattr(agent_run_module.workflow, "patched", lambda marker: seed_lineage_patch if marker == "omnigent-codex-seed-lineage-v1" else True)
    run = _ExecutingRun(
        [
            _capacity_failure("OMNIGENT_CREDENTIAL_GENERATION_FENCED"),
            {"summary": "done"},
        ]
    )
    _capture_release_signals(monkeypatch, run)

    await _run_execution(run)

    epochs = [
        item.admitted_provider_capacity.admission_epoch for item in run.executions
    ]
    assert epochs == [1, 2]
    first, second = run.executions
    if not seed_lineage_patch:
        assert "_codexSeedAdmissionLineage" not in second.parameters
        return
    from moonmind.omnigent.runtime_bindings import stable_binding_id
    capacity = first.admitted_provider_capacity
    assert second.parameters["_codexSeedAdmissionLineage"] == [{
        "executionPlanRef": capacity.execution_plan_ref,
        "idempotencyKey": first.idempotency_key,
        "admissionEpoch": capacity.admission_epoch,
        "runtimeBindingRef": stable_binding_id(
            execution_plan_ref=capacity.execution_plan_ref,
            idempotency_key=first.idempotency_key,
            admission_epoch=capacity.admission_epoch,
        ),
    }]


@pytest.mark.asyncio
async def test_requeueing_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A permanently oversubscribed machine reports; it does not loop forever."""

    _configure_workflow_runtime(monkeypatch)
    failure = _capacity_failure("OMNIGENT_HOST_CAPACITY_UNAVAILABLE")
    run = _ExecutingRun([failure] * 12)
    _capture_release_signals(monkeypatch, run)

    result, _ = await _run_execution(run)

    assert result == failure
    assert len(run.executions) == (
        agent_run_module._MAX_OMNIGENT_CAPACITY_REQUEUE_ATTEMPTS + 1
    )


@pytest.mark.asyncio
async def test_capacity_is_marked_consumed_while_the_activity_may_hold_a_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement 3: queued, granted-unconsumed and consumed are distinguished."""

    _configure_workflow_runtime(monkeypatch)
    run = _ExecutingRun([{"summary": "done"}])
    _capture_release_signals(monkeypatch, run)

    assert run._omnigent_capacity_state == "none"
    await _run_execution(run)

    assert run.capacity_states == ["consumed"]
    assert run._omnigent_capacity_state == "released"


@pytest.mark.asyncio
async def test_release_is_refused_while_an_activity_attempt_may_hold_a_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Releasing a consumed lease would hand a live host to the next run."""

    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()
    _capture_release_signals(monkeypatch, run)
    await run._admit_omnigent_capacity_before_execution(
        request=_omnigent_request(), admission=_admission(), parent_info=None
    )
    run._omnigent_capacity_state = "consumed"

    await run._release_omnigent_provider_capacity(request=_omnigent_request())

    assert [name for name, _ in run.signals if name == "release_slot"] == []
    assert run._omnigent_capacity_profile_id == "opencode-zen-free"


class _TimeoutRecordingRun(_ExecutingRun):
    """Records the timeouts the execution Activity is actually scheduled with."""

    def __init__(self, results: list[Any]) -> None:
        super().__init__(results)
        self.timeouts: list[dict[str, Any]] = []

    async def _execute_routed_activity(self, name, payload=None, **kwargs):
        if name.startswith("integration.omnigent."):
            self.timeouts.append(kwargs)
        return await super()._execute_routed_activity(name, payload, **kwargs)


@pytest.mark.asyncio
async def test_worker_handoff_is_bounded_separately_from_the_execution_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement 7: queue time must not be charged to the execution window.

    Temporal's StartToClose already excludes worker-queue wait, but
    ScheduleToClose does not. Setting them equal spends the run's execution
    budget on waiting for a worker, so a saturated fleet produces timeouts that
    look like slow runs.
    """

    _configure_workflow_runtime(monkeypatch)
    run = _TimeoutRecordingRun([{"summary": "done"}])
    _capture_release_signals(monkeypatch, run)

    await run._execute_omnigent_with_admitted_capacity(
        act_name="integration.omnigent.execute",
        request=_omnigent_request(),
        admission=_admission(),
        parent_info=None,
        stc_seconds=3600,
        admit_capacity_before_activity=True,
    )

    scheduled = run.timeouts[0]
    assert scheduled["start_to_close_timeout"] == timedelta(seconds=3600)
    assert scheduled["schedule_to_close_timeout"] == timedelta(
        seconds=3600 + agent_run_module._OMNIGENT_EXECUTION_HANDOFF_SECONDS
    )


@pytest.mark.asyncio
async def test_a_run_without_admitted_capacity_keeps_its_recorded_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retained histories must keep scheduling the shape they recorded."""

    _configure_workflow_runtime(monkeypatch)
    run = _TimeoutRecordingRun([{"summary": "done"}])

    await run._execute_omnigent_with_admitted_capacity(
        act_name="integration.omnigent.execute",
        request=_omnigent_request(),
        admission=_admission(),
        parent_info=None,
        stc_seconds=3600,
        admit_capacity_before_activity=False,
    )

    scheduled = run.timeouts[0]
    assert scheduled["schedule_to_close_timeout"] == timedelta(seconds=3600)
    assert run.signals == []


@pytest.mark.asyncio
async def test_the_wait_the_run_is_actually_in_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement 7: provider wait, host wait and worker wait are distinct."""

    _configure_workflow_runtime(monkeypatch)

    async def wait_condition(_predicate, timeout=None):
        # The provider slot is not free yet, so the durable wait times out and
        # the workflow re-inspects the manager rather than holding a slot.
        raise TimeoutError()

    monkeypatch.setattr(
        agent_run_module.workflow, "wait_condition", wait_condition
    )
    run = _ExecutingRun([{"summary": "done"}])
    run.grant_on_signal = False
    run.host_decisions = [
        {
            "admitted": False,
            "retryAfterSeconds": 5,
            "waitingReason": (
                "Waiting for generic host capacity; "
                "missing_condition=generic_host_capacity."
            ),
        },
        {"admitted": True},
    ]
    _capture_release_signals(monkeypatch, run)

    async def grant_after_first_wait(**kwargs):
        run._assigned_profile_id = "opencode-zen-free"
        run.slot_assigned_event.set()
        return {}

    run._manager_state_for_slot_wait = grant_after_first_wait  # type: ignore

    await _run_execution(run)

    reasons = [reason for _, reason in run.parent_states]
    assert any("Waiting for provider capacity." == reason for reason in reasons)
    assert any("generic_host_capacity" in reason for reason in reasons)
    assert any("waiting for an execution worker" in reason for reason in reasons)


# ---------------------------------------------------------------------------
# The committed plan reference the whole hand-off is fenced on
# (MoonLadderStudios/MoonMind#3880 remaining work 1 and 2).
# ---------------------------------------------------------------------------


def _production_started_omnigent_request() -> AgentExecutionRequest:
    """Build the request the production start path actually produces.

    The API (``api_service/api/routers/executions.py``) and the scheduler
    (``api_service/services/recurring_workflows_service.py``) author only
    ``omnigentExecutionPlan``. ``MoonMindRunWorkflow`` — the real builder used
    here — writes ``parameters['executionPlanRef']`` only when the caller also
    supplied a workflow-level ``executionPlanRef``, so the default run reaches
    admission with the binding and no parameter.
    """

    info = SimpleNamespace(
        namespace="default",
        workflow_id="mm:omnigent-plan-bound",
        run_id="run-1",
        parent=None,
    )
    with (
        patch(
            "moonmind.workflows.temporal.workflows.run.workflow.info",
            return_value=info,
        ),
        patch(
            "moonmind.workflows.temporal.workflows.run.workflow.patched",
            return_value=True,
        ),
    ):
        return MoonMindRunWorkflow()._build_agent_execution_request(
            node_inputs={
                "runtime": {
                    "mode": "omnigent",
                    "executionProfileRef": "opencode-zen-free",
                }
            },
            node_id="omnigent",
            tool_name="auto",
            workflow_parameters={"omnigentExecutionPlan": _plan_binding()},
        )


@pytest.mark.asyncio
async def test_the_production_start_shape_admits_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC1: the default plan-bound run must actually admit capacity.

    The plan-bound generic-host lane is selected by
    ``request.omnigent_execution_plan``, so the committed plan reference the
    ticket, the manager fence and the host reservation are all keyed on has to
    come from that same authority. Reading the optional
    ``parameters['executionPlanRef']`` alone left this shape with no plan
    authority and failed admission before any capacity was requested.
    """

    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()
    request = _production_started_omnigent_request()

    # The shape under test: binding present, parameter absent.
    assert request.omnigent_execution_plan is not None
    assert request.parameters.get("executionPlanRef") is None

    admitted = await run._admit_omnigent_capacity_before_execution(
        request=request, admission=_admission(), parent_info=None
    )

    capacity = admitted.admitted_provider_capacity
    assert capacity is not None
    assert capacity.execution_plan_ref == PLAN_REF
    # The manager records the same fence the Activity inspects.
    request_slot = next(
        payload for name, payload in run.signals if name == "request_slot"
    )
    assert request_slot["lease_metadata"]["executionPlanRef"] == PLAN_REF
    # The pre-admission reservation resolves to the runtime binding the
    # realizer derives from the plan it loads for this binding.
    host_payload = next(
        payload
        for name, payload in run.activity_calls
        if name == "omnigent.admit_generic_host_capacity"
    )
    assert host_payload["executionPlanRef"] == PLAN_REF
    assert host_payload["idempotencyKey"] == request.idempotency_key
    assert stable_binding_id(
        execution_plan_ref=host_payload["executionPlanRef"],
        idempotency_key=host_payload["idempotencyKey"],
        admission_epoch=host_payload["admissionEpoch"],
    ) == stable_binding_id(
        execution_plan_ref=request.omnigent_execution_plan.plan_ref,
        idempotency_key=request.idempotency_key,
        admission_epoch=capacity.admission_epoch,
    )


@pytest.mark.asyncio
async def test_both_committed_plan_shapes_resolve_the_same_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A workflow-authored executionPlanRef stays a supported input."""

    _configure_workflow_runtime(monkeypatch)

    for request in (
        _omnigent_request(),  # parameter only
        _omnigent_request(plan_binding=PLAN_REF, plan_ref_parameter=None),
        _omnigent_request(plan_binding=PLAN_REF),  # both, in agreement
    ):
        run = _RecordingRun()
        admitted = await run._admit_omnigent_capacity_before_execution(
            request=request, admission=_admission(), parent_info=None
        )
        assert admitted.admitted_provider_capacity.execution_plan_ref == PLAN_REF


@pytest.mark.asyncio
async def test_two_disagreeing_plan_authorities_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Picking either one would fence the Activity against an unadmitted plan."""

    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()

    with pytest.raises(ApplicationError) as exc_info:
        await run._admit_omnigent_capacity_before_execution(
            request=_omnigent_request(
                plan_binding=PLAN_REF, plan_ref_parameter=OTHER_PLAN_REF
            ),
            admission=_admission(),
            parent_info=None,
        )

    assert exc_info.value.type == "OmnigentExecutionPlanAuthorityConflict"
    assert exc_info.value.non_retryable is True
    assert run.signals == []
    assert run.activity_calls == []


# ---------------------------------------------------------------------------
# Multi-profile plans: rejected before execution for new runs, retained
# histories keep their classified Activity acquisition
# (MoonLadderStudios/MoonMind#3880 remaining work 3 and 4).
# ---------------------------------------------------------------------------


def _plan_selecting(*profile_refs: str) -> Any:
    """A real generic-host plan envelope selecting the given Provider Profiles."""

    model = "opencode-go/model"
    return create_execution_plan_envelope(
        {
            "endpointRef": "default",
            "agentProfileSnapshotRef": "omnigent-agent-profile:sha256:" + "1" * 64,
            "harnessCatalogRef": "omnigent-harness-catalog:sha256:" + "2" * 64,
            "harnessId": "opencode-native",
            "harnessImplementationRef": (
                "omnigent-harness-implementation:sha256:" + "3" * 64
            ),
            "agentSource": {
                "kind": "upstream",
                "upstreamId": "opencode-native-ui",
                "upstreamVersion": "1",
                "upstreamSnapshotDigest": "sha256:" + "4" * 64,
            },
            "credentialBindingSetRef": (
                "omnigent-credential-bindings:primary@1#sha256:" + "5" * 64
            ),
            "credentialBindings": {
                f"slot-{index}": {
                    "providerProfileRef": profile_ref,
                    "materializerRef": "none@1",
                }
                for index, profile_ref in enumerate(profile_refs)
            },
            "hostClassRef": "omnigent-opencode@1",
            "launchPolicyRef": "omnigent-on-demand@1",
            "executionRealizerRef": "generic-omnigent-host@1",
            "model": {
                "qualifiedId": model,
                "effort": None,
                "routeRef": "opencode-go",
                "normalizedOptions": {},
                "modelConfigDigest": compute_model_config_digest(
                    qualifiedId=model,
                    effort=None,
                    routeRef="opencode-go",
                    normalizedOptions={},
                ),
            },
            "resolvedSkills": {
                "resolvedSkillSetRef": "artifact:skills",
                "resolvedSkillSetDigest": "sha256:" + "6" * 64,
                "skillDeliveryRef": "skill-delivery:sha256:" + "7" * 64,
            },
            "classAdmissionDecision": {
                "allowed": True,
                "requiredSatisfied": [],
                "preferredSatisfied": [],
                "preferredMissing": [],
                "reasons": [],
            },
            "runtimeValidationRequirements": ["live-model-option"],
            "workspaceIntentRef": "workspace-intent:sha256:" + "8" * 64,
            "workspaceMutation": "read_only",
            "capturePolicyRef": None,
            "capturePolicy": {"stream": False, "evidence": False},
            "policySnapshotRef": "omnigent-policy:sha256:" + "9" * 64,
            "supportCombinationKey": (
                "omnigent-support-combination:sha256:" + "0" * 64
            ),
        }
    )


@pytest.mark.asyncio
async def test_a_multi_profile_plan_names_the_activity_as_capacity_owner() -> None:
    """The production admission Activity classifies the plan, not the test.

    ``_plan_capacity_authority`` returns this before touching the database, so
    the value the workflow gate reacts to is the real one.
    """

    authority = await _plan_capacity_authority(
        _plan_selecting("opencode-zen-free", "second-profile"),
        execution_profile_ref="opencode-zen-free",
    )

    assert authority == {"capacityAcquisitionOwner": "activity"}


def _owner_gate_admission(capacity_acquisition_owner: str) -> Any:
    """The frozen admission decision the workflow gate actually reads."""

    return OmnigentSessionAdmissionDecision.model_validate(
        {
            "admitted": True,
            "reasonCode": "enabled",
            "admissionMode": "enabled",
            "executionRealizerRef": "generic-omnigent-host@1",
            "capacityAcquisitionOwner": capacity_acquisition_owner,
        }
    )


def test_a_new_activity_owned_plan_is_rejected_before_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC4: rejected before any slot, host or execution Activity is committed."""

    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()

    with pytest.raises(ApplicationError) as exc_info:
        run._omnigent_admits_capacity_before_activity(
            recorded_plan_realizer="generic-omnigent-host@1",
            admission=_owner_gate_admission("activity"),
        )

    assert exc_info.value.type == "CapacityAdmissionOwnerUnsupported"
    assert exc_info.value.non_retryable is True
    assert run.signals == []
    assert run.activity_calls == []


def test_a_retained_history_keeps_its_activity_owned_acquisition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC8 / Impl 7: replay must reach the ActivityTaskScheduled it recorded.

    Under MoonLadderStudios/MoonMind#3878 the capacity owner was one term of
    the same boolean as the pre-Activity admission marker, so a multi-profile
    run recorded that marker and then scheduled its Activity-owned execution.
    Raising on replay would be non-deterministic against that history, so the
    rejection carries its own marker, which such a history never recorded.
    """

    _configure_workflow_runtime(monkeypatch)
    monkeypatch.setattr(
        agent_run_module.workflow,
        "patched",
        lambda patch_id: (
            patch_id != OMNIGENT_MULTI_PROFILE_ADMISSION_REJECTION_PATCH_ID
        ),
    )
    run = _RecordingRun()

    assert (
        run._omnigent_admits_capacity_before_activity(
            recorded_plan_realizer="generic-omnigent-host@1",
            admission=_owner_gate_admission("activity"),
        )
        is False
    )


def test_a_workflow_owned_plan_admits_before_the_execution_activity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The supported single-profile lane still takes pre-Activity admission."""

    _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()

    assert (
        run._omnigent_admits_capacity_before_activity(
            recorded_plan_realizer="generic-omnigent-host@1",
            admission=_owner_gate_admission("workflow"),
        )
        is True
    )
    # An unrelated realizer never enters this path.
    assert (
        run._omnigent_admits_capacity_before_activity(
            recorded_plan_realizer="unrelated-realizer@1",
            admission=_owner_gate_admission("workflow"),
        )
        is False
    )


def _codex_admission() -> OmnigentSessionAdmissionDecision:
    return _admission(
        profile_ref="codex_openai_oauth",
        runtime_id="codex_cli",
        capacity_scope_ref="provider-profile:codex_openai_oauth",
    ).model_copy(update={"execution_realizer_ref": "codex-profile-bound@1"})


def _execution_timeout(timeout_type: TimeoutType) -> ActivityError:
    error = ActivityError(
        "Execution delivery timed out",
        scheduled_event_id=10,
        started_event_id=0 if timeout_type == TimeoutType.SCHEDULE_TO_START else 11,
        identity="test-worker",
        activity_type="integration.omnigent.execute",
        activity_id="execution-1",
        retry_state=None,
    )
    error.__cause__ = TemporalTimeoutError(
        "Execution delivery timed out",
        type=timeout_type,
        last_heartbeat_details=[],
    )
    return error


class _TimedOutCodexRun(_ExecutingRun):
    async def _execute_routed_activity(self, name, payload=None, **kwargs):
        result = await super()._execute_routed_activity(name, payload, **kwargs)
        if isinstance(result, BaseException):
            raise result
        return result


async def _run_codex_execution(
    run: _ExecutingRun, *, maximum_attempts: int = 1
) -> tuple[Any, Any]:
    return await run._execute_omnigent_with_admitted_capacity(
        act_name="integration.omnigent.execute",
        request=_omnigent_request(plan_binding=PLAN_REF).model_copy(
            update={"execution_profile_ref": "codex_openai_oauth"}
        ),
        admission=_codex_admission(),
        parent_info=None,
        stc_seconds=600,
        admit_capacity_before_activity=True,
        execution_plan_admission=True,
        retry_policy=RetryPolicy(maximum_attempts=maximum_attempts),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout_type", list(TimeoutType))
async def test_codex_handoff_releases_only_a_known_unstarted_delivery(
    monkeypatch: pytest.MonkeyPatch, timeout_type: TimeoutType
) -> None:
    _configure_workflow_runtime(monkeypatch)
    error = _execution_timeout(timeout_type)
    run = _TimedOutCodexRun([error])
    _capture_release_signals(monkeypatch, run)

    with pytest.raises(ActivityError) as raised:
        await _run_codex_execution(run)

    assert raised.value is error
    releases = [name for name, _ in run.signals if name == "release_slot"]
    if timeout_type == TimeoutType.SCHEDULE_TO_START:
        assert releases == ["release_slot"]
        assert run._omnigent_capacity_state == "released"
        assert run._omnigent_pending_request is None
    else:
        assert releases == []
        assert run._omnigent_capacity_state == "consumed"
        assert run._omnigent_pending_request is run.executions[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("reconcile_admission", [False, True])
async def test_codex_handoff_timeout_preserves_an_earlier_uncertain_delivery(
    monkeypatch: pytest.MonkeyPatch,
    reconcile_admission: bool,
) -> None:
    _configure_workflow_runtime(monkeypatch)
    run = _TimedOutCodexRun(
        [
            _execution_timeout(TimeoutType.HEARTBEAT),
            _execution_timeout(TimeoutType.SCHEDULE_TO_START),
        ]
    )
    monkeypatch.setattr(
        run,
        "_workflow_patch_enabled",
        lambda marker: (
            reconcile_admission
            if marker == "omnigent-resume-owned-admission-v1"
            else True
        ),
    )
    _capture_release_signals(monkeypatch, run)

    for _ in range(2):
        with pytest.raises(ActivityError):
            await _run_codex_execution(run)

    assert not any(name == "release_slot" for name, _ in run.signals)
    assert run._omnigent_capacity_state == "consumed"
    if reconcile_admission:
        assert run.executions[0] is run.executions[1]
        assert sum(name == "request_slot" for name, _ in run.signals) == 1
        assert run._omnigent_pending_request is run.executions[0]


@pytest.mark.asyncio
async def test_codex_handoff_timeout_does_not_release_server_side_retry_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_workflow_runtime(monkeypatch)
    run = _TimedOutCodexRun([_execution_timeout(TimeoutType.SCHEDULE_TO_START)])
    _capture_release_signals(monkeypatch, run)

    with pytest.raises(ActivityError):
        await _run_codex_execution(run, maximum_attempts=2)

    assert not any(name == "release_slot" for name, _ in run.signals)
    assert run._omnigent_capacity_state == "consumed"


@pytest.mark.asyncio
async def test_codex_handoff_recovery_preserves_pre_patch_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_workflow_runtime(monkeypatch)
    monkeypatch.setattr(
        agent_run_module.workflow,
        "patched",
        lambda marker: marker != "agent-run-codex-execution-handoff-recovery-v1",
    )
    run = _TimedOutCodexRun([_execution_timeout(TimeoutType.SCHEDULE_TO_START)])
    _capture_release_signals(monkeypatch, run)

    with pytest.raises(ActivityError):
        await _run_codex_execution(run)

    assert not any(name == "release_slot" for name, _ in run.signals)
    assert run._omnigent_capacity_state == "consumed"


@pytest.mark.asyncio
async def test_codex_workflow_retry_reacquires_after_an_unstarted_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_workflow_runtime(monkeypatch)
    run = _TimedOutCodexRun(
        [
            _execution_timeout(TimeoutType.SCHEDULE_TO_START),
            {
                "summary": "completed after a worker became available",
                "metadata": {"admittedProviderCapacityCleanupCompleted": True},
            },
        ]
    )
    _capture_release_signals(monkeypatch, run)

    result, _ = await run._execute_profile_bound_with_remaining_budget(
        act_name="integration.omnigent.execute",
        request=_omnigent_request(plan_binding=PLAN_REF).model_copy(
            update={"execution_profile_ref": "codex_openai_oauth"}
        ),
        admission=_codex_admission(),
        parent_info=None,
        stc_seconds=600,
        admit_capacity_before_activity=True,
        execution_plan_admission=True,
    )

    assert result["summary"] == "completed after a worker became available"
    assert sum(name == "request_slot" for name, _ in run.signals) == 2
    assert sum(name == "release_slot" for name, _ in run.signals) == 2
    tickets = [request.admitted_provider_capacity for request in run.executions]
    assert tickets[1].admission_epoch == tickets[0].admission_epoch + 1
    assert all(
        options["retry_policy"].maximum_attempts == 1
        for options in run.execution_options
    )


@pytest.mark.asyncio
async def test_codex_retry_budget_excludes_durable_capacity_queueing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_workflow_runtime(monkeypatch)
    now = datetime(2026, 10, 2, tzinfo=timezone.utc)
    monkeypatch.setattr(agent_run_module.workflow, "now", lambda: now)
    run = _TimedOutCodexRun(
        [
            _execution_timeout(TimeoutType.SCHEDULE_TO_START),
            {
                "summary": "completed after durable waiting",
                "metadata": {"admittedProviderCapacityCleanupCompleted": True},
            },
        ]
    )
    _capture_release_signals(monkeypatch, run)
    original_admit = run._admit_omnigent_capacity_before_execution
    original_execute = run._execute_routed_activity

    async def admit_after_capacity_wait(**kwargs):
        nonlocal now
        admitted = await original_admit(**kwargs)
        if not run.executions:
            now += timedelta(hours=1)
        return admitted

    async def execute_after_worker_wait(name, payload=None, **kwargs):
        nonlocal now
        if name == "integration.omnigent.execute" and not run.executions:
            now += timedelta(seconds=2)
        return await original_execute(name, payload, **kwargs)

    monkeypatch.setattr(
        run, "_admit_omnigent_capacity_before_execution", admit_after_capacity_wait
    )
    monkeypatch.setattr(run, "_execute_routed_activity", execute_after_worker_wait)
    result, _ = await run._execute_profile_bound_with_remaining_budget(
        act_name="integration.omnigent.execute",
        request=_omnigent_request(plan_binding=PLAN_REF).model_copy(
            update={"execution_profile_ref": "codex_openai_oauth"}
        ),
        admission=_codex_admission(),
        parent_info=None,
        stc_seconds=600,
        admit_capacity_before_activity=True,
        execution_plan_admission=True,
    )

    assert result["summary"] == "completed after durable waiting"
    assert [options["start_to_close_timeout"] for options in run.execution_options] == [
        timedelta(seconds=600),
        timedelta(seconds=598),
    ]


@pytest.mark.parametrize("retained", [False, True])
@pytest.mark.parametrize("admit_capacity", [False, True])
def test_codex_workflow_retry_policy_preserves_retained_histories(
    monkeypatch: pytest.MonkeyPatch, retained: bool, admit_capacity: bool
) -> None:
    _configure_workflow_runtime(monkeypatch)
    monkeypatch.setattr(
        agent_run_module.workflow,
        "patched",
        lambda marker: not (
            retained and marker == "agent-run-codex-execution-handoff-recovery-v1"
        ),
    )
    run = _RecordingRun()
    assert run._omnigent_uses_remaining_budget_retry(
        act_name="integration.omnigent.execute",
        admission=_codex_admission(),
        admit_capacity_before_activity=admit_capacity,
    ) is (admit_capacity and not retained)


@pytest.mark.parametrize("retained", [False, True])
def test_codex_capacity_admission_preserves_retained_histories(
    monkeypatch: pytest.MonkeyPatch,
    retained: bool,
) -> None:
    _configure_workflow_runtime(monkeypatch)
    monkeypatch.setattr(
        agent_run_module.workflow,
        "patched",
        lambda patch_id: not (
            retained
            and patch_id == "agent-run-codex-pre-activity-capacity-admission-v1"
        ),
    )
    run = _RecordingRun()
    assert run._omnigent_admits_capacity_before_activity(
        recorded_plan_realizer="codex-profile-bound@1",
        admission=_codex_admission(),
    ) is (not retained)


@pytest.mark.asyncio
async def test_codex_waits_for_its_profile_before_starting_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_workflow_runtime(monkeypatch)
    run = _ExecutingRun(
        [
            {
                "summary": "completed",
                "metadata": {"admittedProviderCapacityCleanupCompleted": True},
            }
        ]
    )
    _capture_release_signals(monkeypatch, run)
    run.grant_on_signal = False
    request = _omnigent_request(plan_binding=PLAN_REF).model_copy(
        update={"execution_profile_ref": "codex_openai_oauth"}
    )
    from moonmind.workflows.executions.provider_profile_projection import (
        build_provider_profile_projection,
    )

    parent = MoonMindUserWorkflow()
    parent._provider_profile_projection = build_provider_profile_projection(
        {"targetRuntime": "codex_cli"}
    )
    profile_updates = []
    monkeypatch.setattr(agent_run_module.workflow, "upsert_memo", profile_updates.append)
    monkeypatch.setattr(
        agent_run_module.workflow, "upsert_search_attributes", lambda _values: None
    )
    monkeypatch.setattr(parent, "_get_logger", lambda: logging.getLogger(__name__))
    monkeypatch.setattr(run, "_get_logger", lambda: logging.getLogger(__name__))
    parent._active_agent_child_workflow_id = "agent-run-1"
    monkeypatch.setattr(parent, "_update_search_attributes", lambda: None)
    monkeypatch.setattr(parent, "_update_memo", lambda: None)
    run._init_progress_identity(request)

    def parent_and_manager_handle(_workflow_id, **_kwargs):
        async def signal(name, payload=None, args=None):
            if name == "agent_run_progress":
                parent.agent_run_progress(args[0])
            else:
                run.signals.append((name, dict(payload or {})))

        return SimpleNamespace(signal=signal)

    monkeypatch.setattr(
        agent_run_module.workflow,
        "get_external_workflow_handle",
        parent_and_manager_handle,
    )
    monkeypatch.setattr(
        run,
        "_signal_parent_child_state_changed",
        MoonMindAgentRun._signal_parent_child_state_changed.__get__(run),
    )

    async def wait_for_grant(predicate, **_kwargs):
        assert not predicate()
        assert run.executions == []
        assert run.run_status is agent_run_module.RunStatus.awaiting_slot
        assert parent.get_status()["state"] == "awaiting_slot"
        assert parent.get_status()["waiting_reason"] == "provider_capacity"
        run.slot_assigned({"profile_id": "codex_openai_oauth", "fencing_generation": 3})
        assert predicate()

    monkeypatch.setattr(agent_run_module.workflow, "wait_condition", wait_for_grant)
    result, admitted_at = await run._execute_omnigent_with_admitted_capacity(
        act_name="integration.omnigent.execute",
        request=request,
        admission=_codex_admission(),
        parent_info=SimpleNamespace(workflow_id="parent-1", run_id="parent-run-1"),
        stc_seconds=600,
        admit_capacity_before_activity=True,
        execution_plan_admission=True,
    )
    assert profile_updates[-1]["providerProfile"]["profiles"][0]["id"] == "codex_openai_oauth"
    assert result["summary"] == "completed"
    assert admitted_at is not None
    assert len(run.executions) == 1
    ticket = run.executions[0].admitted_provider_capacity
    assert ticket.lease_owner_id == "agent-run-1"
    assert ticket.profiles[0].provider_profile_ref == "codex_openai_oauth"
    assert ticket.execution_plan_ref == PLAN_REF
    grant = next(payload for name, payload in run.signals if name == "request_slot")
    assert grant["lease_purpose"] == "execution_omnigent"
    assert parent.get_status()["state"] == "executing"
    assert parent.get_status()["waiting_reason"] is None
    assert not any(
        name == "omnigent.admit_generic_host_capacity" for name, _ in run.activity_calls
    )
    # The coordinator confirms teardown; its workflow releases capacity last.
    assert sum(name == "release_slot" for name, _ in run.signals) == 1
    assert run._omnigent_capacity_state == "released"
    assert run._omnigent_pending_request is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reconcile_admission", [False, True])
async def test_codex_result_without_confirmed_release_keeps_capacity_owned(
    monkeypatch: pytest.MonkeyPatch,
    reconcile_admission: bool,
) -> None:
    _configure_workflow_runtime(monkeypatch)
    run = _ExecutingRun(
        [
            {
                "summary": "work preserved",
                "metadata": {
                    "admittedProviderCapacityCleanupCompleted": False,
                },
            }
        ]
    )
    monkeypatch.setattr(
        run,
        "_workflow_patch_enabled",
        lambda name: (
            reconcile_admission
            if name == "omnigent-resume-owned-admission-v1"
            else True
        ),
    )
    _capture_release_signals(monkeypatch, run)
    await run._execute_omnigent_with_admitted_capacity(
        act_name="integration.omnigent.execute",
        request=_omnigent_request(plan_binding=PLAN_REF).model_copy(
            update={"execution_profile_ref": "codex_openai_oauth"}
        ),
        admission=_codex_admission(),
        parent_info=None,
        stc_seconds=600,
        admit_capacity_before_activity=True,
        execution_plan_admission=True,
    )
    assert not any(name == "release_slot" for name, _ in run.signals)
    assert run._omnigent_capacity_state == "consumed"
    if reconcile_admission:
        assert run._omnigent_pending_request is not None


def test_a_pre_patch_history_never_admits_before_the_activity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A history recorded before pre-Activity admission keeps its recorded lane."""

    _configure_workflow_runtime(monkeypatch)
    monkeypatch.setattr(
        agent_run_module.workflow,
        "patched",
        lambda patch_id: (
            patch_id != OMNIGENT_PRE_ACTIVITY_CAPACITY_ADMISSION_PATCH_ID
        ),
    )
    run = _RecordingRun()

    assert (
        run._omnigent_admits_capacity_before_activity(
            recorded_plan_realizer="generic-omnigent-host@1",
            admission=_owner_gate_admission("workflow"),
        )
        is False
    )


@pytest.mark.asyncio
async def test_a_re_admission_fences_against_the_current_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC5: the recovery from a rotated credential must be able to succeed.

    The frozen decision still names the pre-rotation generation. Re-admitting
    against it would fence every replacement lease to a generation the profile
    no longer has, so the run would spend its whole requeue budget re-observing
    the same fence and fail as if the work were invalid.
    """

    _configure_workflow_runtime(monkeypatch)
    run = _ExecutingRun(
        [
            _capacity_failure("OMNIGENT_CREDENTIAL_GENERATION_FENCED"),
            {"summary": "done"},
        ]
    )
    run.admission_decisions = [_admission(credential_generation=8)]
    _capture_release_signals(monkeypatch, run)

    result, _ = await _run_execution(run)

    assert result == {"summary": "done"}
    generations = [
        item.admitted_provider_capacity.profiles[0].credential_generation
        for item in run.executions
    ]
    assert generations == [7, 8]
    # The manager's durable lease row records the same refreshed fence, so the
    # Activity's inspection of the replacement grant matches the ticket.
    lease_generations = [
        payload["lease_metadata"]["credentialGeneration"]
        for name, payload in run.signals
        if name == "request_slot"
    ]
    assert lease_generations == [7, 8]


@pytest.mark.asyncio
async def test_a_re_admission_never_moves_the_run_to_another_realizer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refreshing authority is a recovery, never a silent substitution."""

    _configure_workflow_runtime(monkeypatch)
    run = _ExecutingRun(
        [
            _capacity_failure("OMNIGENT_HOST_CAPACITY_UNAVAILABLE"),
            {"summary": "done"},
        ]
    )
    substituted = _admission().model_copy(
        update={"execution_realizer_ref": "codex-profile-bound@1"}
    )
    run.admission_decisions = [substituted]
    _capture_release_signals(monkeypatch, run)

    with pytest.raises(ApplicationError) as exc_info:
        await _run_execution(run)

    assert exc_info.value.type == "OmnigentExecutionRealizerAuthorityConflict"
    # The refused attempt released its capacity before the run failed closed.
    assert [name for name, _ in run.signals if name == "release_slot"] == [
        "release_slot"
    ]


@pytest.mark.asyncio
async def test_a_re_admission_never_adopts_activity_owned_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A capacity owner that changed under a live run is not a recovery."""

    _configure_workflow_runtime(monkeypatch)
    run = _ExecutingRun(
        [
            _capacity_failure("OMNIGENT_PROVIDER_LEASE_UNAVAILABLE"),
            {"summary": "done"},
        ]
    )
    run.admission_decisions = [
        _admission().model_copy(update={"capacity_acquisition_owner": "activity"})
    ]
    _capture_release_signals(monkeypatch, run)

    with pytest.raises(ApplicationError) as exc_info:
        await _run_execution(run)

    assert exc_info.value.type == "CapacityAdmissionOwnerUnsupported"


def test_each_admission_attempt_owns_its_runtime_binding_identity() -> None:
    """A re-admission must not resume the attempt whose host was released.

    The lost attempt's aggregate is terminally ``cleaned`` with no terminal
    result and its host lease row is already cleaned, so reusing that identity
    could only fail as a binding conflict. Retries inside one attempt keep
    sharing an identity; that is what makes them idempotent.
    """

    first = stable_binding_id(
        execution_plan_ref=PLAN_REF, idempotency_key="idem-1", admission_epoch=1
    )
    retry_of_first = stable_binding_id(
        execution_plan_ref=PLAN_REF, idempotency_key="idem-1", admission_epoch=1
    )
    second = stable_binding_id(
        execution_plan_ref=PLAN_REF, idempotency_key="idem-1", admission_epoch=2
    )

    assert first == retry_of_first
    assert first != second
    # A ticket recorded before the epoch existed keeps its original identity,
    # so in-flight runs and their persisted aggregates still resolve.
    assert stable_binding_id(
        execution_plan_ref=PLAN_REF, idempotency_key="idem-1"
    ) == stable_binding_id(
        execution_plan_ref=PLAN_REF, idempotency_key="idem-1", admission_epoch=0
    )


@pytest.mark.asyncio
async def test_the_execution_handoff_bounds_worker_queue_time_not_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement 7: the hand-off allowance must bound the queue, not the run.

    StartToClose never begins while an Activity waits for a free worker, so a
    ScheduleToClose of ``budget + allowance`` alone would let a starved fleet
    keep this Activity queued for the entire execution budget plus the
    allowance -- up to a day -- while the workflow holds the provider lease it
    was admitted for and the lease itself can expire before execution starts.
    ScheduleToStart bounds exactly that queue wait.
    """

    _configure_workflow_runtime(monkeypatch)
    run = _ExecutingRun([{"summary": "done"}])
    _capture_release_signals(monkeypatch, run)

    await _run_execution(run)

    options = run.execution_options[0]
    handoff = timedelta(seconds=agent_run_module._OMNIGENT_EXECUTION_HANDOFF_SECONDS)
    assert options["schedule_to_start_timeout"] == handoff
    assert options["start_to_close_timeout"] == timedelta(seconds=600)
    assert options["schedule_to_close_timeout"] == timedelta(seconds=600) + handoff


@pytest.mark.asyncio
async def test_a_run_that_admits_no_capacity_keeps_its_original_deadlines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Activity-owned queueing waits inside the Activity; bounding it would break it."""

    _configure_workflow_runtime(monkeypatch)
    run = _ExecutingRun([{"summary": "done"}])
    _capture_release_signals(monkeypatch, run)

    await run._execute_omnigent_with_admitted_capacity(
        act_name="integration.omnigent.execute",
        request=_omnigent_request(),
        admission=_admission(),
        parent_info=None,
        stc_seconds=600,
        admit_capacity_before_activity=False,
    )

    options = run.execution_options[0]
    assert "schedule_to_start_timeout" not in options
    assert options["schedule_to_close_timeout"] == timedelta(seconds=600)


@pytest.mark.asyncio
async def test_repeated_host_admission_consumes_one_cumulative_wait_budget(monkeypatch):
    slept = _configure_workflow_runtime(monkeypatch)
    monkeypatch.setattr(agent_run_module, "_OMNIGENT_CAPACITY_WAIT_CEILING_SECONDS", 45)
    run = _RecordingRun()
    wait = {"admitted": False, "retryAfterSeconds": 30}
    run.host_decisions = [wait, {"admitted": True}]
    await run._await_omnigent_host_capacity(parent_info=None)
    run.host_decisions = [wait, wait, {"admitted": True}]
    with pytest.raises(ApplicationError) as error:
        await run._await_omnigent_host_capacity(parent_info=None)
    assert error.value.type == "HostCapacityAcquisitionTimeout"
    assert slept == [30, 15]


@pytest.mark.asyncio
async def test_unsatisfiable_host_demand_fails_without_capacity_retry(monkeypatch):
    slept = _configure_workflow_runtime(monkeypatch)
    run = _RecordingRun()
    run.host_decisions = [{"admitted": False, "unsatisfiable": True}]
    with pytest.raises(ApplicationError) as error:
        await run._await_omnigent_host_capacity(parent_info=None)
    assert error.value.type == "HostCapacityUnsatisfiable"
    assert slept == []


@pytest.mark.asyncio
@pytest.mark.parametrize("retained", [False, True])
async def test_generic_profile_identity_precedes_host_admission_without_starting(
    monkeypatch: pytest.MonkeyPatch,
    retained: bool,
) -> None:
    from moonmind.workflows.executions.provider_profile_projection import (
        build_provider_profile_projection,
    )

    _configure_workflow_runtime(monkeypatch)
    monkeypatch.setattr(
        agent_run_module.workflow,
        "patched",
        lambda name: not (retained and name == "agent-run-profile-grant-host-wait-v1"),
    )
    run = _ExecutingRun([{"summary": "done"}])
    request = _omnigent_request()
    run._init_progress_identity(request)
    run.host_decisions = [
        {"admitted": False, "retryAfterSeconds": 1},
        {"admitted": True},
    ]
    parent = MoonMindUserWorkflow()
    parent._active_agent_child_workflow_id = "agent-run-1"
    parent._provider_profile_projection = build_provider_profile_projection(
        {"targetRuntime": "opencode"}
    )
    parent._trusted_issue_context = {"issueClaimLease": {"attemptId": "claim-attempt"}}
    monkeypatch.setattr(parent, "_update_search_attributes", lambda: None)
    monkeypatch.setattr(parent, "_update_memo", lambda: None)
    monkeypatch.setattr(parent, "_get_logger", lambda: logging.getLogger(__name__))
    monkeypatch.setattr(run, "_get_logger", lambda: logging.getLogger(__name__))
    monkeypatch.setattr(agent_run_module.workflow, "upsert_memo", lambda _value: None)
    monkeypatch.setattr(
        agent_run_module.workflow, "upsert_search_attributes", lambda _value: None
    )

    def handle(_workflow_id, **_kwargs):
        async def signal(name, payload=None, args=None):
            if name == "agent_run_progress":
                parent.agent_run_progress(args[0])
            else:
                run.signals.append((name, dict(payload or {})))

        return SimpleNamespace(signal=signal)

    monkeypatch.setattr(
        agent_run_module.workflow, "get_external_workflow_handle", handle
    )
    monkeypatch.setattr(
        run,
        "_signal_parent_child_state_changed",
        MoonMindAgentRun._signal_parent_child_state_changed.__get__(run),
    )
    execute = run._execute_routed_activity
    host_reads = 0

    async def observe_activity(name, payload=None, **kwargs):
        nonlocal host_reads
        if name == "omnigent.admit_generic_host_capacity":
            host_reads += 1
            assert (
                parent._provider_profile_projection[0]["profiles"][0]["id"]
                == "opencode-zen-free"
            )
            if not retained:
                assert parent._state == "awaiting_slot"
                assert parent._started_at is None
                assert parent._issue_claim_work_started_attempt is None
            else:
                assert parent._started_at is not None
        if name.startswith("integration.omnigent."):
            assert host_reads == 2
            assert parent._state == "executing"
            assert parent._started_at is not None
            assert parent._issue_claim_work_started_attempt == "claim-attempt"
        return await execute(name, payload, **kwargs)

    monkeypatch.setattr(run, "_execute_routed_activity", observe_activity)
    result, _ = await run._execute_omnigent_with_admitted_capacity(
        act_name="integration.omnigent.execute",
        request=request,
        admission=_admission(),
        parent_info=SimpleNamespace(workflow_id="parent-1", run_id="parent-run-1"),
        stc_seconds=600,
        admit_capacity_before_activity=True,
        execution_plan_admission=True,
    )
    assert result["summary"] == "done"
    assert host_reads == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_kind", ["provider", "host"])
async def test_loop_deadline_expires_while_capacity_is_unavailable(
    monkeypatch, wait_kind
):
    from moonmind.schemas.agent_runtime_models import (
        ExecutionBudgetContext,
        resolve_execution_budget,
    )

    _configure_workflow_runtime(monkeypatch)
    now = [datetime(2026, 11, 9, tzinfo=timezone.utc)]
    run = _RecordingRun()
    run.grant_on_signal = False
    run.host_decisions = [{"admitted": False, "retryAfterSeconds": 30}]
    run._execution_budget = ExecutionBudgetContext(
        budget=resolve_execution_budget(timeout_policy={"timeout_seconds": 3600}),
        logicalStepId="verify",
        attemptId="first",
        admittedAt=now[0],
        executionDeadline=now[0] + timedelta(seconds=3),
        suspendedAt=now[0],
    )
    monkeypatch.setattr(agent_run_module.workflow, "now", lambda: now[0])
    waits = []

    async def wait(*args, timeout):
        waits.append(timeout.total_seconds())
        assert timeout.total_seconds() <= 3
        now[0] += timeout
        raise TimeoutError

    async def sleep(duration):
        waits.append(duration.total_seconds())
        assert duration.total_seconds() <= 3
        now[0] += duration

    monkeypatch.setattr(agent_run_module.workflow, "wait_condition", wait)
    monkeypatch.setattr(agent_run_module.workflow, "sleep", sleep)
    with pytest.raises(TimeoutError):
        if wait_kind == "provider":
            await run._admit_omnigent_capacity_before_execution(
                request=_omnigent_request(), admission=_admission(), parent_info=None
            )
        else:
            await run._await_omnigent_host_capacity(parent_info=None)
    assert waits == [3]
