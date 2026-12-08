"""Issue reservations are expiring, advisory, and independent of cleanup.

These exercise the production tools and helpers rather than nearby doubles:
an announced reservation that never starts lapses in minutes, withdrawing one
never waits for contention to clear, ending ownership never waits for
bookkeeping, and a version-1 reservation without a lease stops reserving once
GitHub's own timestamp shows it is older than one lease.
"""

# ruff: noqa: F811 -- imported pytest fixture

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio.exceptions import ApplicationError

from api_service.db.models import GitHubIssueClaim
from moonmind.workflows.temporal import github_issue_claim_lease as leases
from moonmind.workflows.temporal import github_issue_lease_workflow as owner
from moonmind.workflows.temporal import story_output_tools as tools
from moonmind.workflows.temporal.activities.github_issue_finalization_activities import (
    finalize_failed_attempt,
)
from moonmind.workflows.temporal.github_issue_attempts import (
    AttemptHandoff,
    parse_attempt_comment,
    render_attempt_comment,
)
from moonmind.workflows.temporal.issue_claim_store import (
    ActiveIssueClaimConflict,
    ClaimReceipt,
    IssueClaimStore,
    publish_claim_comment,
    verify_claim,
)
from tests.unit.workflows.temporal.test_issue_claim_journey import journey  # noqa: F401

_JOURNEY_FIXTURE = journey  # noqa: F841 -- referenced below to keep fixture registration explicit
assert _JOURNEY_FIXTURE is journey

REPOSITORY = "example/repo"
ISSUE = 3970


def _legacy_comment(**overrides):
    """A version-1 announcement: no lease, because none existed then."""
    handoff = AttemptHandoff.from_dict(
        {
            "formatVersion": 1,
            "attemptId": "att-stranded-legacy",
            "deploymentId": "inst-old-deployment",
            "repository": REPOSITORY,
            "issueNumber": ISSUE,
            "workflowId": "default/mm:07161650-2026-09-13T00:00:00Z",
            "activity": "preparing",
            "writersStopped": False,
            "outcome": "in_progress",
            "nextAction": "continue_implementation",
            **overrides,
        }
    )
    return {
        "id": 91,
        "body": render_attempt_comment(handoff),
        "user": {"id": 123, "login": "fixture-owner"},
        "author_association": "COLLABORATOR",
        "created_at": "2026-09-13T00:00:00Z",
    }


async def _announce(service, owner, *, inputs=None):
    return await tools.load_github_issue_preset_brief(
        inputs or {"repository": REPOSITORY, "issueSearch": ""},
        {"execution_owner": owner},
        github_service_factory=lambda: service,
    )


async def _independent_store(tmp_path, name):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / name}")
    async with engine.begin() as connection:
        await connection.run_sync(GitHubIssueClaim.__table__.create)
    return engine, IssueClaimStore(async_sessionmaker(engine, expire_on_commit=False))


# -- Announcement is short-lived -------------------------------------------


@pytest.mark.asyncio
async def test_announced_reservation_carries_the_short_preparing_deadline(journey):
    """Selection to dispatch is minutes, so a death in between costs minutes."""
    state, service, sessions = journey
    await _announce(service, "default/announcer")
    handoff = parse_attempt_comment(state["comments"][0]["body"]).handoff
    window = leases.parse_time(handoff.lease_expires_at) - leases.parse_time(
        handoff.lease_renewed_at
    )
    assert handoff.activity == "preparing"
    assert window == leases.lease_duration_for("preparing")
    assert window == timedelta(minutes=5) < leases.LEASE_DURATION


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "minutes,available", [(3, False), (6, True)], ids=["live", "lapsed"]
)
async def test_unstarted_reservation_frees_the_issue_after_its_deadline(
    journey, monkeypatch, tmp_path, minutes, available
):
    """A worker killed right after announcing must not hold the issue."""
    state, service, sessions = journey
    await _announce(service, "default/killed-after-announcement")
    base = leases.utc_now()
    monkeypatch.setattr(leases, "utc_now", lambda: base + timedelta(minutes=minutes))
    engine, successor = await _independent_store(tmp_path, "successor.db")
    monkeypatch.setattr(tools, "IssueClaimStore", lambda: successor)
    state["actor"] = {"id": 456, "login": "successor"}
    try:
        if not available:
            with pytest.raises(ActiveIssueClaimConflict):
                await tools._prepare_github_issue_claim(
                    inputs={"repository": REPOSITORY, "issueNumber": ISSUE},
                    context={"execution_owner": "other/successor"},
                    repository=REPOSITORY,
                    issue_number=ISSUE,
                    service=service,
                )
        else:
            receipt = await tools._prepare_github_issue_claim(
                inputs={"repository": REPOSITORY, "issueNumber": ISSUE},
                context={"execution_owner": "other/successor"},
                repository=REPOSITORY,
                issue_number=ISSUE,
                service=service,
            )
            assert receipt.issue_number == ISSUE
            # The predecessor's comment survives as history.
            assert len(state["comments"]) == 1
    finally:
        await engine.dispose()


# -- Retained histories replay their capacity backoff ----------------------


@pytest.mark.asyncio
async def test_retained_capacity_predicate_replays_its_reservation_backoff():
    """Historical callers retain their recorded pre-capacity exit."""
    from moonmind.workflows.temporal import github_issue_lease_workflow as lease_workflow

    clock = {"now": datetime(2026, 9, 14, tzinfo=UTC)}
    start = clock["now"]
    renewals = []
    slot_assigned = {"value": False}

    class _Clock:
        @staticmethod
        def now():
            return clock["now"]

        @staticmethod
        async def sleep(seconds):
            clock["now"] += timedelta(seconds=seconds)

        @staticmethod
        async def wait_condition(fn, timeout=None):
            while not fn():
                await asyncio.sleep(0)

    async def renew(payload):
        renewals.append(clock["now"])
        return {
            "status": "renewed",
            "owner": payload["owner"],
            "attemptId": payload["attemptId"],
            "leaseExpiresAt": (clock["now"] + timedelta(minutes=30)).isoformat(),
        }

    queued = asyncio.Event()

    async def execute():
        # The agent never acquires a slot: it waits for capacity forever.
        await queued.wait()

    import moonmind.workflows.temporal.github_issue_lease_workflow as module

    original = module.workflow
    module.workflow = _Clock
    try:
        with pytest.raises(Exception) as caught:
            await lease_workflow.execute_with_issue_lease(
                lease={"owner": "default/queued", "attemptId": "att-queued"},
                execute=execute,
                renew=renew,
                should_renew=lambda: slot_assigned["value"],
            )
    finally:
        module.workflow = original
    assert "ISSUE_CLAIM_CAPACITY_BLOCKED" in str(caught.value)
    # Exactly one renewal: the pre-launch confirmation. Queued time never
    # refreshes the reservation, and the lease is released promptly instead of
    # being held to expiry.
    assert len(renewals) == 1
    assert clock["now"] - start <= timedelta(seconds=300)


# -- One bounded renewal policy for every claimed caller ---------------------


class _LeaseClock:
    """Deterministic workflow time for the shared lease owner."""

    def __init__(self, *, patched=None):
        self.now_value = datetime(2026, 9, 14, tzinfo=UTC)
        if patched is not None:
            self.patched = patched

    def now(self):
        return self.now_value

    async def sleep(self, seconds):
        self.now_value += timedelta(seconds=seconds)
        await asyncio.sleep(0)

    async def wait_condition(self, fn, timeout=None):
        while not fn():
            await asyncio.sleep(0)


class _StallingClock(_LeaseClock):
    """Honors wait timeouts so a stalled observation spends workflow time."""

    async def wait_condition(self, fn, timeout=None):
        for _ in range(10):
            if fn():
                return
            await asyncio.sleep(0)
        if timeout is None:
            await super().wait_condition(fn)
            return
        self.now_value += timedelta(seconds=timeout)
        raise asyncio.TimeoutError


LEASE = {"owner": "default/claimed", "attemptId": "att-claimed"}


def _renewed(clock, **overrides):
    return {
        "status": "renewed",
        "owner": LEASE["owner"],
        "attemptId": LEASE["attemptId"],
        "leaseExpiresAt": (clock.now_value + timedelta(minutes=30)).isoformat(),
        **overrides,
    }


def _retry(_clock):
    return {"status": "retry", "reasonCode": "claim_read_failure"}


async def _run_owner(monkeypatch, clock, results, *, execute=None):
    """Drive the production owner; each call takes the next scripted outcome.

    The last outcome repeats, because the maintainer may observe once more
    before the owner cancels it after a fast execution.
    """
    monkeypatch.setattr(owner, "workflow", clock)
    calls = []

    async def renew(payload):
        assert payload is LEASE  # every observation keeps the same attempt
        calls.append(clock.now_value)
        outcome = results[min(len(calls), len(results)) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome(clock)

    async def run_once():
        return "accepted work"

    result = await owner.execute_with_issue_lease(
        lease=LEASE, execute=execute or run_once, renew=renew
    )
    return result, calls


@pytest.mark.asyncio
async def test_structured_retry_before_launch_is_retried_then_launches(monkeypatch):
    """A normally returned retry is not a lost lease: the owner retries it."""
    clock = _LeaseClock()
    start = clock.now_value
    launches = []

    async def execute():
        launches.append(clock.now_value)
        return "accepted work"

    results = [_retry, RuntimeError("activity timed out"), _renewed]
    result, calls = await _run_owner(monkeypatch, clock, results, execute=execute)

    assert result == "accepted work"
    assert len(launches) == 1
    # Launch waits for the confirmation; retries use the short cadence.
    assert launches[0] == calls[2]
    assert calls[1] - calls[0] == timedelta(seconds=owner.RETRY_SECONDS)
    assert launches[0] - start <= timedelta(seconds=owner.RENEW_SECONDS)


@pytest.mark.asyncio
async def test_structured_retry_during_execution_keeps_the_same_attempt(monkeypatch):
    """Retry then confirmation mid-run neither stops nor restarts accepted work."""
    clock = _LeaseClock()
    finished = asyncio.Event()
    started = []

    def confirm_and_finish(c):
        finished.set()
        return _renewed(c)

    async def execute():
        started.append(clock.now_value)
        await finished.wait()
        return "accepted work"

    results = [_renewed, _retry, _retry, confirm_and_finish]
    result, calls = await _run_owner(monkeypatch, clock, results, execute=execute)

    assert result == "accepted work" and len(started) == 1
    assert [b - a for a, b in zip(calls, calls[1:4])] == [
        timedelta(seconds=owner.RENEW_SECONDS),
        timedelta(seconds=owner.RETRY_SECONDS),
        timedelta(seconds=owner.RETRY_SECONDS),
    ]


@pytest.mark.asyncio
async def test_repeated_retry_before_launch_is_bounded_and_never_launches(
    monkeypatch,
):
    clock = _LeaseClock()
    start = clock.now_value
    launched = []

    async def execute():
        launched.append(True)

    with pytest.raises(ApplicationError, match="unavailable before launch") as caught:
        await _run_owner(monkeypatch, clock, [_retry], execute=execute)
    assert caught.value.non_retryable and not launched
    assert clock.now_value - start <= timedelta(seconds=owner.RENEW_SECONDS)


@pytest.mark.asyncio
async def test_pre_launch_observations_never_outlive_the_recovery_window(
    monkeypatch,
):
    """Slow transient observations cannot start or confirm after the window."""
    clock = _LeaseClock()
    window_ends = clock.now_value + timedelta(seconds=owner.RENEW_SECONDS)
    launched = []
    observed = []

    def slow_retry(c):
        observed.append(c.now_value)
        c.now_value += timedelta(seconds=10)  # Activity latency
        return _retry(c)

    async def execute():
        launched.append(True)

    with pytest.raises(ApplicationError, match="unavailable before launch"):
        await _run_owner(monkeypatch, clock, [slow_retry], execute=execute)
    assert not launched
    assert observed and all(start < window_ends for start in observed)
    assert clock.now_value <= window_ends


@pytest.mark.asyncio
async def test_stalled_pre_launch_observation_ends_with_the_window(monkeypatch):
    """A stalled observation is bounded by the window, never confirmation."""
    clock = _StallingClock()
    monkeypatch.setattr(owner, "workflow", clock)
    start = clock.now_value
    launched = []
    calls = []

    async def renew(_payload):
        calls.append(clock.now_value)
        if len(calls) > 1:
            await asyncio.Event().wait()  # never confirms
        return _retry(clock)

    async def execute():
        launched.append(True)

    with pytest.raises(ApplicationError, match="unavailable before launch"):
        await asyncio.wait_for(
            owner.execute_with_issue_lease(lease=LEASE, execute=execute, renew=renew),
            timeout=5,
        )
    assert not launched and len(calls) == 2
    assert clock.now_value == start + timedelta(seconds=owner.RENEW_SECONDS)


@pytest.mark.asyncio
async def test_repeated_retry_during_execution_stops_at_the_confirmed_deadline(
    monkeypatch,
):
    """Unknown ownership is never renewal: writers stop at the stop margin."""
    clock = _LeaseClock()
    deadline = {}
    preserved = []

    def first(c):
        result = _renewed(
            c, leaseExpiresAt=(c.now_value + timedelta(minutes=10)).isoformat()
        )
        deadline["value"] = c.now_value + timedelta(minutes=10)
        return result

    async def execute():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # The runtime's ordered stop keeps the attempt's bytes.
            preserved.append(clock.now_value)
            raise

    results = [first, _retry]
    with pytest.raises(ApplicationError, match="lease expired") as caught:
        await _run_owner(monkeypatch, clock, results, execute=execute)
    assert caught.value.non_retryable
    stop_at = deadline["value"] - timedelta(seconds=owner.STOP_MARGIN_SECONDS)
    assert preserved == [stop_at]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        (lambda c: {"status": "lost", "reasonCode": "claim_lease_lost"}, "lease lost"),
        (lambda c: _renewed(c, attemptId="att-successor"), "identity mismatch"),
        (
            RuntimeError("Activity task failed: claim_lease_owner_mismatch"),
            "identity mismatch",
        ),
        (lambda c: _renewed(c, leaseExpiresAt=None), "deadline invalid"),
        (lambda c: _renewed(c, leaseExpiresAt="soon"), "deadline invalid"),
        (
            lambda c: _renewed(c, leaseExpiresAt="2026-09-14T00:30:00"),
            "deadline invalid",
        ),
    ],
)
@pytest.mark.parametrize("phase", ["before_launch", "during_execution"])
async def test_confirmed_loss_mismatch_and_invalid_deadline_are_not_transient(
    monkeypatch, outcome, message, phase
):
    clock = _LeaseClock()
    launched = []
    preserved = []

    async def execute():
        launched.append(True)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            preserved.append(True)
            raise

    # A transient observation first: confirmed failure still stops at once.
    sequence = (
        [_retry, outcome] if phase == "before_launch" else [_renewed, _retry, outcome]
    )
    with pytest.raises(ApplicationError, match=message) as caught:
        await _run_owner(monkeypatch, clock, sequence, execute=execute)
    assert caught.value.non_retryable
    assert launched == preserved == ([] if phase == "before_launch" else [True])


@pytest.mark.asyncio
async def test_recorded_histories_keep_the_single_pre_launch_observation(monkeypatch):
    """Unpatched histories replay their recorded command sequence."""
    clock = _LeaseClock(patched=lambda _patch_id: False)
    with pytest.raises(ApplicationError, match="unavailable before launch") as caught:
        await _run_owner(monkeypatch, clock, [_retry, _renewed])
    assert not caught.value.non_retryable


# -- A GitHub rate limit is a wait, not lost authority (#5488) ---------------


def _rate_limited(seconds):
    def outcome(_clock):
        return {
            "status": "retry",
            "reasonCode": "rate_limited",
            "retryAfterSeconds": seconds,
        }

    return outcome


async def _hold_owner(monkeypatch, clock, results):
    """Run accepted work that finishes only on the scripted final confirmation.

    Records each observation's time and payload, and whether the work was
    ever cancelled. As in ``_run_owner``, the maintainer may observe once
    more after the final confirmation before the owner cancels it.
    """
    monkeypatch.setattr(owner, "workflow", clock)
    finished = asyncio.Event()
    calls, payloads, cancelled = [], [], []

    async def renew(payload):
        calls.append(clock.now_value)
        payloads.append(payload)
        outcome = results[min(len(calls), len(results)) - 1]
        result = outcome(clock)
        if len(calls) >= len(results) and result.get("status") == "renewed":
            finished.set()
        return result

    async def execute():
        try:
            await finished.wait()
        except asyncio.CancelledError:
            cancelled.append(clock.now_value)
            raise
        return "accepted work"

    try:
        result = await owner.execute_with_issue_lease(
            lease=LEASE, execute=execute, renew=renew
        )
    except ApplicationError as exc:
        result = exc
    return result, calls, payloads, cancelled


@pytest.mark.asyncio
async def test_rate_limit_longer_than_the_lease_neither_expires_nor_cancels(
    monkeypatch,
):
    """GitHub's hourly window outlasts the 30-minute lease; the run survives."""
    clock = _LeaseClock()
    start = clock.now_value
    reset = start + timedelta(minutes=65)

    def github(c):
        # Every observation before the reset is throttled, as on GitHub.
        if c.now_value < reset:
            return _rate_limited(int((reset - c.now_value).total_seconds()))(c)
        return _renewed(c)

    result, calls, payloads, cancelled = await _hold_owner(
        monkeypatch, clock, [_renewed, github]
    )

    assert result == "accepted work"
    assert cancelled == []
    confirmed_deadline = start + leases.LEASE_DURATION
    # One throttled observation, then the next one just after the reset: the
    # hold neither spins every 30 seconds nor expires at the old deadline.
    assert calls[1] < confirmed_deadline < reset < calls[2]
    assert calls[2] - calls[1] > leases.LEASE_DURATION
    assert calls[2] - reset == timedelta(seconds=1)
    # Renewal after the deadline asks the Activity to revive the lapsed
    # lease; it never asked before the deadline passed.
    assert payloads[:2] == [LEASE, LEASE]
    assert payloads[2] == {**LEASE, owner.REVIVE_AFTER_RATE_LIMIT: True}


@pytest.mark.asyncio
async def test_repeated_rate_limits_rearm_the_hold_without_spinning(monkeypatch):
    clock = _LeaseClock()
    hour = owner.RATE_LIMIT_MAX_WAIT_SECONDS

    result, calls, payloads, cancelled = await _hold_owner(
        monkeypatch,
        clock,
        [_renewed, _rate_limited(hour), _rate_limited(10 * hour), _renewed],
    )

    assert result == "accepted work" and cancelled == []
    assert [b - a for a, b in zip(calls[1:3], calls[2:4])] == [
        timedelta(seconds=hour + 1),
        timedelta(seconds=hour + 1),  # capped at GitHub's hourly window
    ]
    assert payloads[3] == {**LEASE, owner.REVIVE_AFTER_RATE_LIMIT: True}


@pytest.mark.asyncio
async def test_refused_revival_after_a_hold_stops_the_run(monkeypatch):
    """A successor or hold seen after the reset still ends this attempt."""
    clock = _LeaseClock()

    def lost(_clock):
        return {"status": "lost", "reasonCode": "claim_lease_lost"}

    result, calls, _payloads, cancelled = await _hold_owner(
        monkeypatch, clock, [_renewed, _rate_limited(3600), lost]
    )

    assert isinstance(result, ApplicationError)
    assert "lease lost" in str(result) and result.non_retryable
    assert cancelled == [calls[2]]


@pytest.mark.asyncio
async def test_unconfirmed_hold_expires_one_renew_interval_after_the_reset(
    monkeypatch,
):
    """Transient failures after the reset get one renew interval, no more."""
    clock = _LeaseClock()

    result, calls, _payloads, cancelled = await _hold_owner(
        monkeypatch, clock, [_renewed, _rate_limited(3600), _retry]
    )

    assert isinstance(result, ApplicationError)
    assert "lease expired" in str(result) and result.non_retryable
    held_until = calls[1] + timedelta(seconds=3601 + owner.RENEW_SECONDS)
    assert cancelled == [held_until]
    assert all(
        b - a == timedelta(seconds=owner.RETRY_SECONDS)
        for a, b in zip(calls[2:], calls[3:])
    )


@pytest.mark.asyncio
async def test_rate_limit_before_launch_waits_on_its_reset_within_the_window(
    monkeypatch,
):
    clock = _LeaseClock()
    launches = []

    async def execute():
        launches.append(clock.now_value)
        return "accepted work"

    result, calls = await _run_owner(
        monkeypatch, clock, [_rate_limited(90), _renewed], execute=execute
    )

    assert result == "accepted work"
    assert calls[1] - calls[0] == timedelta(seconds=91)
    assert launches == [calls[1]]


@pytest.mark.asyncio
async def test_recorded_histories_retry_a_rate_limit_like_any_transient(monkeypatch):
    """Without the hold patch, the recorded transient sequence is replayed."""
    clock = _LeaseClock(
        patched=lambda patch_id: patch_id != owner.RATE_LIMIT_HOLD_PATCH_ID
    )

    result, calls, payloads, cancelled = await _hold_owner(
        monkeypatch, clock, [_renewed, _rate_limited(3600)]
    )

    assert isinstance(result, ApplicationError) and "lease expired" in str(result)
    assert calls[2] - calls[1] == timedelta(seconds=owner.RETRY_SECONDS)
    assert all(payload is LEASE for payload in payloads)
    stop_at = (
        calls[0] + leases.LEASE_DURATION - timedelta(seconds=owner.STOP_MARGIN_SECONDS)
    )
    assert cancelled == [stop_at]


# -- Relinquishment is independent of contention ----------------------------


@pytest.mark.asyncio
async def test_withdrawal_succeeds_under_contention_but_other_updates_do_not(journey):
    """The operation that resolves contention cannot be blocked by contention."""
    state, service, sessions = journey
    store = IssueClaimStore(sessions)
    owner = "default/withdrawing"
    await _announce(service, owner, inputs={"repository": REPOSITORY, "issueNumber": ISSUE})
    receipt = await store.get(owner)
    contender = _legacy_comment(attemptId="att-successor", activity="active")
    contender["id"] = 99
    contender["body"] = render_attempt_comment(
        leases.with_lease(parse_attempt_comment(contender["body"]).handoff)
    )
    state["comments"].append(contender)
    own = parse_attempt_comment(receipt.comment_body).handoff

    # Continuing shared work still requires uncontested ownership.
    with pytest.raises(ActiveIssueClaimConflict):
        await publish_claim_comment(
            store,
            receipt,
            service,
            render_attempt_comment(replace(own, activity="awaiting-review")),
        )

    receipt = await store.get(owner)
    released = render_attempt_comment(replace(own, activity="released"))
    assert await publish_claim_comment(store, receipt, service, released)
    retired = await store.get(owner)
    assert retired.released and retired.ownership_ended
    # The successor's comment is never rewritten by the withdrawing attempt.
    assert state["comments"][1]["body"] == contender["body"]


# -- Ownership ends even when bookkeeping cannot ----------------------------


@pytest.mark.asyncio
async def test_failed_label_bookkeeping_still_ends_ownership(
    journey, monkeypatch, tmp_path
):
    """"Cleanup unfinished" and "still reserving this issue" are separate facts."""
    state, service, sessions = journey
    store = IssueClaimStore(sessions)
    owner = "default/finalizing"
    state["labels"] = ["status: in-progress"]
    await _announce(service, owner, inputs={"repository": REPOSITORY, "issueNumber": ISSUE})
    receipt = await store.get(owner)

    async def denied(**_kwargs):
        return {"ok": False, "reasonCode": "denied", "summary": "Label remove denied."}

    monkeypatch.setattr(service, "remove_issue_label", denied)
    result = await finalize_failed_attempt(
        repository=REPOSITORY,
        issue_number=ISSUE,
        execution_event="failed",
        from_settled="in_progress",
        writer_evidence={
            "writersStopped": True,
            "stopMethod": "runtime_quiescence",
            "stopEvidence": "controlling run closed",
        },
        mutation_evidence={
            "pushOutcome": "verified_absent",
            "prOutcome": "verified_absent",
            "mergeOutcome": "verified_absent",
        },
        preservation_evidence={
            "saveMethod": "explicit_no_work",
            "trustworthyNoWork": True,
        },
        disposition_evidence={
            "trustworthyNoWork": True,
            "freshRetryAllowed": True,
            "budgetExhausted": False,
            "retryRemaining": 2,
        },
        reason="Automatic recovery test",
        next_action="fresh_retry",
        service=service,
        claim_store=store,
        claim_receipt=receipt,
    )
    # Bookkeeping stayed unfinished and remains retryable...
    assert result["released"] is False
    assert result["pendingSync"] or result["reasonCode"]
    # ...but the reservation is gone, so the issue is not held hostage.
    assert result["ownershipEnded"] is True
    assert (await store.get(owner)).ownership_ended is True
    successor = await store.prepare(
        owner="other/successor",
        repository=REPOSITORY,
        issue_number=ISSUE,
        attempt_id="att-successor-local",
        actor_id="456",
        comment_body="successor",
    )
    assert successor.owner == "other/successor"


# -- Version-1 reservations without a lease --------------------------------


def test_unleased_reservation_blocks_only_within_its_announcement_grace():
    comment = _legacy_comment()
    parsed = parse_attempt_comment(comment["body"])
    announced = leases.parse_time(comment["created_at"])
    recent = leases.reservation_status(
        parsed, comment, now=announced + timedelta(minutes=10)
    )
    assert recent == leases.RESERVATION_UNLEASED
    assert leases.blocks_new_work(recent)
    stale = leases.reservation_status(
        parsed, comment, now=announced + leases.LEASE_DURATION + timedelta(seconds=1)
    )
    assert stale == leases.RESERVATION_UNLEASED_STALE
    assert not leases.blocks_new_work(stale)
    # Without GitHub's own timestamp nothing bounds the claim, so it blocks.
    undated = {key: value for key, value in comment.items() if key != "created_at"}
    assert leases.blocks_new_work(
        leases.reservation_status(parsed, undated, now=announced + timedelta(days=60))
    )


def test_unleased_holds_and_releases_keep_their_meaning():
    held = _legacy_comment(operatorHold=True)
    released = _legacy_comment(activity="released", writersStopped=True)
    now = leases.parse_time(held["created_at"]) + timedelta(days=60)
    assert (
        leases.reservation_status(parse_attempt_comment(held["body"]), held, now=now)
        == leases.RESERVATION_OPERATOR_HOLD
    )
    assert (
        leases.reservation_status(
            parse_attempt_comment(released["body"]), released, now=now
        )
        == leases.RESERVATION_RELEASED
    )


@pytest.mark.asyncio
async def test_unleased_owner_loses_shared_writes_once_admission_reclaims_it():
    """The owner and a contender read the same comment the same way."""
    comment = _legacy_comment()

    class Comments:
        async def list_issue_comments(self, *, repo, issue_number):
            return {"ok": True, "comments": [comment]}

    receipt = ClaimReceipt(
        owner="default/legacy-owner",
        repository=REPOSITORY,
        issue_number=ISSUE,
        attempt_id="att-stranded-legacy",
        actor_id="123",
        comment_body=comment["body"],
        comment_id="91",
        confirmed=True,
        pending_comment_body=None,
        released=False,
    )
    assert not leases.blocks_new_work(
        leases.reservation_status(parse_attempt_comment(comment["body"]), comment)
    )
    with pytest.raises(ValueError, match="claim_lease_expired"):
        await verify_claim(receipt, Comments())

    comment["created_at"] = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    assert await verify_claim(receipt, Comments())


@pytest.mark.asyncio
async def test_stale_unleased_comment_stops_reserving_but_stays_history(journey):
    """A deployment that never migrated its version-1 claims recovers on its own."""
    state, service, sessions = journey
    comment = _legacy_comment(prUrl="https://github.com/example/repo/pull/7")
    state["comments"] = [comment]
    state["labels"] = ["status: in-progress"]
    original_body = comment["body"]

    result = await leases.reconcile_expired_issue(
        service=service, repository=REPOSITORY, issue_number=ISSUE
    )

    assert result["reclaimed"] is True
    assert result["expiredAttempts"] == ["att-stranded-legacy"]
    assert state["labels"] == []
    # The comment, its saved work, and its lineage stay as written.
    assert state["comments"][0]["body"] == original_body
    assert parse_attempt_comment(original_body).handoff.pr_url.endswith("/pull/7")
