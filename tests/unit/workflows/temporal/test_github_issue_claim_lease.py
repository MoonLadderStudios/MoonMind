"""Independent consumers communicate through the real GitHub HTTP boundary only."""

# ruff: noqa: F811 -- imported pytest fixture

import time
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api_service.db.models import GitHubIssueClaim
from moonmind.workflows.temporal import github_issue_claim_lease as leases
from moonmind.workflows.temporal import story_output_tools as tools
from moonmind.workflows.temporal.github_issue_attempts import (
    parse_attempt_comment,
    render_attempt_comment,
)
from moonmind.workflows.temporal.issue_claim_store import IssueClaimStore, verify_claim
from tests.unit.workflows.temporal.test_issue_claim_journey import journey  # noqa: F401

# The import registers the shared fixture; the alias keeps import linters that
# do not model pytest fixture injection from flagging the registration.
_JOURNEY_FIXTURE = (
    journey  # noqa: F841 -- referenced below to keep fixture registration explicit
)
assert _JOURNEY_FIXTURE is journey


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["outcome_unknown", "list_failed", "rate_limited", "denied", "incomplete_evidence"]
)
async def test_claim_verification_retries_only_transient_reads(journey, monkeypatch, reason):
    state, service, sessions = journey
    owner = "default/verify-read"
    await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueSearch": ""},
        {"execution_owner": owner},
        github_service_factory=lambda: service,
    )
    receipt = await IssueClaimStore(sessions).get(owner)
    failure = {"ok": False, "reasonCode": reason, "summary": "untrusted provider text"}
    if reason == "rate_limited":
        failure["retryAfterSeconds"] = 90
    if reason == "list_failed":
        failure["httpStatus"] = 503
    read = AsyncMock(
        side_effect=[failure] * 3 if reason == "list_failed"
        else [failure, {"ok": True, "comments": state["comments"]}]
    )
    monkeypatch.setattr(service, "list_issue_comments", read)
    if reason == "outcome_unknown":
        assert await verify_claim(receipt, service)
        assert read.await_count == 2
    else:
        with pytest.raises(ValueError, match=reason) as error:
            await verify_claim(receipt, service)
        assert "untrusted provider text" not in str(error.value)
        if reason == "rate_limited":
            assert "90" in str(error.value)
        if reason == "list_failed":
            assert "HTTP 503" in str(error.value)
            assert read.await_count == 3
        else:
            assert read.await_count == 1
    assert state["posts"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["expired", "live", "unleased", "hold", "read_failure"]
)
async def test_foreign_claim_requires_only_github_and_expired_owner_cannot_resume(
    journey, monkeypatch, tmp_path, fault
):
    state, service, sessions_a = journey
    store_a = IssueClaimStore(sessions_a)
    await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueSearch": ""},
        {"execution_owner": "default/deployment-a"},
        github_service_factory=lambda: service,
    )
    original = await store_a.get("default/deployment-a")
    handoff = parse_attempt_comment(original.comment_body).handoff
    assert handoff.lease_expires_at
    if fault in {"unleased", "hold"}:
        handoff = (
            replace(handoff, lease_renewed_at="", lease_expires_at="")
            if fault == "unleased"
            else replace(handoff, operator_hold=True)
        )
        body = render_attempt_comment(handoff)
        async with store_a.locked(original.owner) as row:
            row.comment_body = body
        state["comments"][0]["body"] = body
    original_body = state["comments"][0]["body"]
    base = leases.utc_now()
    if fault == "unleased":
        # A version-1 claim without a lease holds while GitHub's own
        # timestamp for it is recent.
        state["comments"][0]["created_at"] = base.isoformat()
    # An announced-but-not-started reservation carries the five-minute
    # preparing deadline, so "live" is minutes old and "expired" is past it.
    monkeypatch.setattr(
        leases,
        "utc_now",
        lambda: base + timedelta(minutes=2 if fault in {"live", "unleased"} else 31),
    )
    if fault == "read_failure":
        state["failed_read_path"] = "/repos/example/repo/issues/3970/comments"
    engine_b = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'independent-b.db'}"
    )
    async with engine_b.begin() as conn:
        await conn.run_sync(GitHubIssueClaim.__table__.create)
    sessions_b = async_sessionmaker(engine_b, expire_on_commit=False)
    store_b = IssueClaimStore(sessions_b)
    monkeypatch.setattr(tools, "IssueClaimStore", lambda: store_b)
    state["actor"] = {"id": 456, "login": "independent-consumer"}

    async def inaccessible(*args, **kwargs):
        raise AssertionError("Deployment B must not query A's Temporal or runtime")

    monkeypatch.setattr(
        "moonmind.workflows.temporal.client.get_temporal_client", inaccessible
    )
    try:
        result = await tools.load_github_issue_preset_brief(
            {"repository": "example/repo", "issueSearch": ""},
            {"execution_owner": "other-namespace/deployment-b"},
            github_service_factory=lambda: service,
        )
        assert state["comments"][0]["body"] == original_body
        if fault != "expired":
            assert (
                result.completion_disposition == "idle" or result.status == "FAILED"
            ), result.outputs
            assert await store_b.get("other-namespace/deployment-b") is None
            return
        assert (
            result.status == "COMPLETED" and result.completion_disposition != "idle"
        ), result.outputs
        successor = parse_attempt_comment(
            (await store_b.get("other-namespace/deployment-b")).comment_body
        ).handoff
        assert successor.predecessor_attempt_id == original.attempt_id
        assert successor.retry_remaining == 2
        assert "Read the retained attempt history" in result.outputs["presetBrief"]
        assert state["labels"] == ["status: in-progress"]
        with pytest.raises(ValueError, match="claim_lease_expired"):
            await verify_claim(await store_a.get(original.owner), service)
        with pytest.raises(
            ValueError, match="claim_lease_lost|active_attempt_conflict"
        ):
            await leases.renew_owned_claim(
                store=store_a, service=service, owner=original.owner
            )
        assert len(state["comments"]) == 2
        engine_c = create_async_engine(
            f"sqlite+aiosqlite:///{tmp_path / 'independent-c.db'}"
        )
        try:
            async with engine_c.begin() as conn:
                await conn.run_sync(GitHubIssueClaim.__table__.create)
            store_c = IssueClaimStore(
                async_sessionmaker(engine_c, expire_on_commit=False)
            )
            monkeypatch.setattr(tools, "IssueClaimStore", lambda: store_c)
            monkeypatch.setattr(leases, "utc_now", lambda: base + timedelta(minutes=62))
            # The successor announced at +31 and never renewed; its own
            # preparing deadline has passed by now.
            state["actor"] = {"id": 789, "login": "third-consumer"}
            third = await tools.load_github_issue_preset_brief(
                {"repository": "example/repo", "issueSearch": ""},
                {"execution_owner": "third/consumer-c"},
                github_service_factory=lambda: service,
            )
            assert (
                third.status == "COMPLETED" and third.completion_disposition != "idle"
            ), third.outputs
            final = parse_attempt_comment(
                (await store_c.get("third/consumer-c")).comment_body
            ).handoff
            assert final.retry_remaining == 1
            assert final.predecessor_attempt_id == successor.attempt_id
            assert (
                len(state["comments"]) == 3
                and state["comments"][0]["body"] == original_body
            )
        finally:
            await engine_c.dispose()
    finally:
        await engine_b.dispose()


@pytest.mark.asyncio
async def test_agent_child_promotes_claim_with_the_claimants_connection(
    journey, monkeypatch
):
    from types import SimpleNamespace

    from temporalio import activity

    from moonmind.auth.bound_acquisition import EphemeralCredential
    from moonmind.auth.github_credentials import ResolvedGitHubCredential
    from moonmind.workflows.temporal.runtime import managed_api_key_resolve as credentials

    state, issuer, sessions = journey
    store = IssueClaimStore(sessions)
    owner = "default/recurring-run"
    brief = await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueNumber": 3970},
        {"execution_owner": owner},
        github_service_factory=lambda: issuer,
    )
    lease = brief.outputs["issueClaimLease"]
    receipt = await store.get(owner)
    ancestry = AsyncMock(return_value=receipt)
    monkeypatch.setattr(store, "for_execution", ancestry)
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    info = SimpleNamespace(
        namespace="default", workflow_type="MoonMind.AgentRun",
        workflow_id="implementation-child", activity_type="github_issue.renew_claim",
    )
    monkeypatch.setattr(activity, "info", lambda: info)

    async def acquire(workflow_id, *, repository, operation, **kwargs):
        assert workflow_id == "recurring-run"
        assert (repository, operation) == ("example/repo", "issues")
        return "https://api.github.com", SimpleNamespace(
            credential=EphemeralCredential(b"fixture-claimant")
        )

    monkeypatch.setattr(credentials, "acquire_admitted_repository_use", acquire)
    default = AsyncMock(return_value=ResolvedGitHubCredential())
    monkeypatch.setattr(credentials, "resolve_default_github_connection_credential", default)

    result = await leases.renew_execution_claim(lease, store=store)

    assert result["status"] == "renewed", result
    ancestry.assert_awaited_once_with("default/implementation-child")
    assert parse_attempt_comment(state["comments"][0]["body"]).handoff.activity == "active"
    default.assert_not_awaited()


@pytest.mark.asyncio
async def test_renewal_is_coalesced_and_lost_ack_is_confirmed(journey, monkeypatch):
    state, service, sessions = journey
    store = IssueClaimStore(sessions)
    owner = "default/renewing"
    await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueSearch": ""},
        {"execution_owner": owner},
        github_service_factory=lambda: service,
    )
    before = await store.get(owner)
    before_handoff = parse_attempt_comment(before.comment_body).handoff
    assert before_handoff.activity == "preparing"
    # Execution renewal promotes the announcement to the running lease so a
    # multi-minute run is not canceled before its first renewal.
    promoted = await leases.renew_owned_claim(store=store, service=service, owner=owner)
    promoted_handoff = parse_attempt_comment(promoted.comment_body).handoff
    assert promoted_handoff.activity == "active"
    assert leases.parse_time(promoted_handoff.lease_expires_at) - leases.parse_time(
        promoted_handoff.lease_renewed_at
    ) == timedelta(minutes=30)
    base = leases.utc_now()
    # Past the running renew interval but inside its thirty-minute deadline.
    monkeypatch.setattr(leases, "utc_now", lambda: base + timedelta(minutes=6))
    state["lose_update_ack"] = True
    renewed = await leases.renew_owned_claim(store=store, service=service, owner=owner)
    assert not state["lose_update_ack"]
    assert leases.parse_time(
        parse_attempt_comment(renewed.comment_body).handoff.lease_expires_at
    ) > leases.parse_time(promoted_handoff.lease_expires_at)
    assert len(state["comments"]) == 1 and renewed.pending_comment_body is None


@pytest.mark.asyncio
async def test_expired_claim_requires_explicit_step_retry_to_reacquire(
    journey, monkeypatch
):
    state, service, sessions = journey
    store = IssueClaimStore(sessions)
    owner = "default/failed-step"
    await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueNumber": 3970},
        {"execution_owner": owner},
        github_service_factory=lambda: service,
    )
    original = await store.get(owner)
    handoff = parse_attempt_comment(original.comment_body).handoff
    now = leases.utc_now() + timedelta(minutes=31)
    monkeypatch.setattr(leases, "utc_now", lambda: now)
    with pytest.raises(ValueError, match="claim_lease_lost"):
        await leases.renew_owned_claim(store=store, service=service, owner=owner)

    await leases.reconcile_expired_issue(
        service=service, repository="example/repo", issue_number=3970
    )
    assert state["labels"] == []
    state["lose_update_ack"] = True
    renewed = await leases.renew_owned_claim(
        store=store,
        service=service,
        owner=owner,
        reacquire_expired=True,
    )

    current = parse_attempt_comment(renewed.comment_body).handoff
    assert renewed.attempt_id == original.attempt_id
    assert current.retry_remaining == handoff.retry_remaining
    assert current.retry_history == handoff.retry_history
    assert not leases.expired(current)
    assert len(state["comments"]) == 1
    assert renewed.pending_comment_body is None
    assert state["labels"] == ["status: in-progress"]
    # A repeated request uses the confirmed reservation without another effect.
    assert (
        await leases.renew_owned_claim(
            store=store,
            service=service,
            owner=owner,
            reacquire_expired=True,
        )
    ).comment_body == renewed.comment_body


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["rejected", "readback", "lost_ack"])
async def test_step_retry_confirms_status_after_uncertain_restoration(
    journey, monkeypatch, fault
):
    state, service, sessions = journey
    store = IssueClaimStore(sessions)
    owner = "default/failed-step"
    await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueNumber": 3970},
        {"execution_owner": owner},
        github_service_factory=lambda: service,
    )
    now = leases.utc_now() + timedelta(minutes=31)
    monkeypatch.setattr(leases, "utc_now", lambda: now)
    await leases.reconcile_expired_issue(
        service=service, repository="example/repo", issue_number=3970
    )
    original = await store.get(owner)
    add_labels = service.add_issue_labels
    patch_comment = AsyncMock(wraps=service.update_issue_comment)
    monkeypatch.setattr(service, "update_issue_comment", patch_comment)

    async def uncertain_labels(**kwargs):
        if fault == "rejected":
            return {"ok": False, "reasonCode": "fixture_rejected"}
        result = await add_labels(**kwargs)
        if fault == "readback":
            state["failed_read_path"] = "/repos/example/repo/issues/3970"
            return result
        return {"ok": False, "reasonCode": "outcome_unknown"}

    monkeypatch.setattr(service, "add_issue_labels", uncertain_labels)
    kwargs = dict(store=store, service=service, owner=owner, reacquire_expired=True)
    if fault == "lost_ack":
        await leases.renew_owned_claim(**kwargs)
    else:
        with pytest.raises(ValueError, match="claim_update_pending|claim_read_failure"):
            await leases.renew_owned_claim(**kwargs)
        # GitHub confirmed the renewed comment before label confirmation failed.
        assert not leases.expired(
            parse_attempt_comment(state["comments"][0]["body"]).handoff
        )
        state.pop("failed_read_path", None)
        monkeypatch.setattr(service, "add_issue_labels", add_labels)
        await leases.renew_owned_claim(**kwargs)
    # Repeating the explicit request must reconcile even its coalesced renewal.
    state["labels"] = []
    monkeypatch.setattr(service, "add_issue_labels", add_labels)
    current = await leases.renew_owned_claim(**kwargs)
    assert state["labels"] == ["status: in-progress"]
    assert current.attempt_id == original.attempt_id
    assert current.pending_comment_body is None
    patch_comment.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("contender", ["preparing", "active", "expired"])
async def test_step_retry_live_claim_preserves_contender_ordering(
    journey, monkeypatch, contender
):
    state, service, sessions = journey
    store = IssueClaimStore(sessions)
    owner = "default/live-failed-step"
    await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueNumber": 3970},
        {"execution_owner": owner},
        github_service_factory=lambda: service,
    )
    original = await leases.renew_owned_claim(store=store, service=service, owner=owner)
    handoff = parse_attempt_comment(original.comment_body).handoff
    now = leases.utc_now()
    monkeypatch.setattr(leases, "utc_now", lambda: now)
    later = leases.with_lease(
        replace(
            handoff,
            attempt_id="att-losing-contender",
            activity="active" if contender == "active" else "preparing",
        ),
        now=now - timedelta(minutes=31) if contender == "expired" else now,
    )
    state["comments"].append(
        {
            "id": int(original.comment_id) + 1,
            "user": {"id": 456},
            "body": render_attempt_comment(later),
        }
    )
    kwargs = dict(store=store, service=service, owner=owner, reacquire_expired=True)
    if contender == "active":
        with pytest.raises(ValueError, match="active_attempt_conflict"):
            await leases.renew_owned_claim(**kwargs)
    else:
        assert (
            await leases.renew_owned_claim(**kwargs)
        ).comment_body == original.comment_body


@pytest.mark.asyncio
@pytest.mark.parametrize("successor", [True, False])
async def test_step_retry_rechecks_expiry_after_status_read(
    journey, monkeypatch, successor
):
    state, service, sessions = journey
    store = IssueClaimStore(sessions)
    owner = "default/expiring-during-retry"
    await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueNumber": 3970},
        {"execution_owner": owner},
        github_service_factory=lambda: service,
    )
    original = await leases.renew_owned_claim(store=store, service=service, owner=owner)
    handoff = parse_attempt_comment(original.comment_body).handoff
    clock = leases.parse_time(handoff.lease_expires_at) - timedelta(seconds=1)
    monkeypatch.setattr(leases, "utc_now", lambda: clock)
    fetch = service.get_issue
    advanced = False

    async def lease_expires_during_read(**kwargs):
        nonlocal clock, advanced
        result = await fetch(**kwargs)
        if not advanced:
            advanced = True
            clock += timedelta(seconds=2)
            if successor:
                state["comments"].append(
                    {
                        "id": int(original.comment_id) + 1,
                        "user": {"id": 456},
                        "body": render_attempt_comment(
                            leases.with_lease(
                                replace(
                                    handoff,
                                    attempt_id="att-new-after-expiry",
                                    activity="preparing",
                                ),
                                now=clock,
                            )
                        ),
                    }
                )
        return result

    monkeypatch.setattr(service, "get_issue", lease_expires_during_read)
    kwargs = dict(store=store, service=service, owner=owner, reacquire_expired=True)
    if successor:
        with pytest.raises(ValueError, match="claim_successor_exists"):
            await leases.renew_owned_claim(**kwargs)
        assert state["comments"][0]["body"] == original.comment_body
    else:
        renewed = await leases.renew_owned_claim(**kwargs)
        assert (
            leases.parse_time(
                parse_attempt_comment(renewed.comment_body).handoff.lease_renewed_at
            )
            == clock
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "lease_age"),
    [
        (fault, lease_age)
        for fault in (
            "successor",
            "expired_successor",
            "released",
            "ownership_ended",
            "hold",
            "read_failure",
            "closed",
            "attention",
        )
        for lease_age in (2, 31)
        if fault != "expired_successor" or lease_age == 31
    ],
)
async def test_explicit_step_retry_cannot_reacquire_changed_issue(
    journey, monkeypatch, fault, lease_age
):
    state, service, sessions = journey
    store = IssueClaimStore(sessions)
    owner = "default/failed-step"
    await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueNumber": 3970},
        {"execution_owner": owner},
        github_service_factory=lambda: service,
    )
    original = await store.get(owner)
    handoff = parse_attempt_comment(original.comment_body).handoff
    now = leases.utc_now() + timedelta(minutes=lease_age)
    monkeypatch.setattr(leases, "utc_now", lambda: now)
    if fault in {"successor", "expired_successor"}:
        successor = replace(
            handoff,
            attempt_id="att-successor",
            predecessor_attempt_id=original.attempt_id,
            activity="active" if fault == "successor" else handoff.activity,
        )
        if fault == "successor":
            successor = leases.with_lease(successor, now=now)
        state["comments"].append(
            {
                "id": int(original.comment_id) + 1,
                "user": {"id": 456},
                "body": render_attempt_comment(successor),
            }
        )
    elif fault in {"released", "ownership_ended"}:
        async with store.locked(owner) as row:
            setattr(row, fault, True)
    elif fault == "hold":
        body = render_attempt_comment(replace(handoff, operator_hold=True))
        async with store.locked(owner) as row:
            row.comment_body = body
        state["comments"][0]["body"] = body
    elif fault == "read_failure":
        state["failed_read_path"] = "/repos/example/repo/issues/3970/comments"
    elif fault == "closed":
        state["state"] = "closed"
    elif fault == "attention":
        state["labels"] = ["status: needs-attention"]
    before = [comment["body"] for comment in state["comments"]]

    with pytest.raises(ValueError):
        await leases.renew_owned_claim(
            store=store,
            service=service,
            owner=owner,
            reacquire_expired=True,
        )

    assert [comment["body"] for comment in state["comments"]] == before


@pytest.mark.asyncio
async def test_resume_confirms_durable_pending_renewal_after_old_deadline(
    journey, monkeypatch
):
    state, service, sessions = journey
    owner = "default/interrupted-renewal"
    store = IssueClaimStore(sessions)
    inputs = {"repository": "example/repo", "issueNumber": 3970}
    await tools.load_github_issue_preset_brief(
        inputs, {"execution_owner": owner}, github_service_factory=lambda: service
    )
    original = await store.get(owner)
    base = leases.utc_now()
    monkeypatch.setattr(leases, "utc_now", lambda: base + timedelta(minutes=2))
    update = service.update_issue_comment

    async def lose_readback(**kwargs):
        result = await update(**kwargs)
        state["failed_read_path"] = "/repos/example/repo/issues/3970/comments"
        return result

    monkeypatch.setattr(service, "update_issue_comment", lose_readback)
    with pytest.raises(ValueError, match="claim_read_failure"):
        await leases.renew_owned_claim(store=store, service=service, owner=owner)
    assert (await store.get(owner)).pending_comment_body
    state.pop("failed_read_path")
    monkeypatch.setattr(leases, "utc_now", lambda: base + timedelta(minutes=6))
    assert leases.expired(parse_attempt_comment(original.comment_body).handoff)
    result = await tools.load_github_issue_preset_brief(
        inputs, {"execution_owner": owner}, github_service_factory=lambda: service
    )
    assert result.status == "COMPLETED", result.outputs
    current = await store.get(owner)
    assert current.attempt_id == original.attempt_id
    assert not current.pending_comment_body and not leases.expired(
        parse_attempt_comment(current.comment_body).handoff
    )
    assert state["posts"] == 1


@pytest.mark.asyncio
async def test_bounded_scan_reaches_expired_claim_beyond_first_page(
    journey, monkeypatch, tmp_path
):
    from unittest.mock import AsyncMock

    from moonmind.workflows.temporal import github_issue_reconciliation as policy
    from moonmind.workflows.temporal.activities.github_issue_reconciliation_activities import (
        reconcile_github_issue_handoffs,
    )

    state, service, _ = journey
    await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueNumber": 3970},
        {"execution_owner": "default/tail-claim"},
        github_service_factory=lambda: service,
    )
    original_body = state["comments"][0]["body"]
    now = leases.utc_now()
    monkeypatch.setattr(leases, "utc_now", lambda: now + timedelta(minutes=31))
    monkeypatch.setattr(policy, "MAX_SCAN_PER_PAGE", 2)
    monkeypatch.setattr(
        service, "probe_token", AsyncMock(return_value={"repositoryAccessible": True})
    )
    state["scan_entries"] = [
        {"number": number, "state": "open", "labels": []}
        for number in range(3966, 3971)
    ]
    examined = []
    for _ in range(8):
        result = await reconcile_github_issue_handoffs(
            repository="example/repo",
            max_pages=1,
            max_issues=1,
            service=service,
            state_dir=tmp_path,
        )
        assert len(result["results"]) <= 1
        examined.extend(item["issueNumber"] for item in result["results"])
        if not state["labels"]:
            break
    assert examined == list(range(3966, 3971))
    assert state["labels"] == [] and state["comments"][0]["body"] == original_body


# -- A GitHub rate limit is a wait, never lost ownership (#5488) -------------

_SECONDARY_LIMIT = {"retry-after": "120"}


def _primary_limit() -> dict[str, str]:
    """Primary-limit headers whose reset is 30 minutes from now.

    The service measures the wait against the real clock, so the reset epoch
    is taken when the test runs: one fixed at import shrinks by however long
    the suite ran before this test.
    """

    return {
        "x-ratelimit-remaining": "0",
        "x-ratelimit-reset": str(int(time.time()) + 1800),
    }


async def _claimed(state, service, sessions, owner):
    """Announce and confirm one running lease; return its store and lease."""
    await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueNumber": 3970},
        {"execution_owner": owner},
        github_service_factory=lambda: service,
    )
    store = IssueClaimStore(sessions)
    lease = (await store.get(owner)).handoff()["issueClaimLease"]
    renewed = await leases.renew_execution_claim(
        lease, store=store, service=service, owner=owner
    )
    assert renewed["status"] == "renewed"
    return store, lease


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("primary", "method", "wait"),
    [
        (True, "GET", (1700, 1800)),
        (False, "GET", (120, 120)),
        (False, "PATCH", (120, 120)),
    ],
    ids=["primary_comment_read", "secondary_comment_read", "secondary_comment_write"],
)
async def test_rate_limited_renewal_reports_its_wait_and_keeps_its_intent(
    journey, monkeypatch, primary, method, wait
):
    state, service, sessions = journey
    owner = "default/rate-limited-renewal"
    store, lease = await _claimed(state, service, sessions, owner)
    confirmed = state["comments"][0]["body"]
    # Past the renew interval, so this observation must write a new lease.
    later = leases.utc_now() + timedelta(minutes=6)
    monkeypatch.setattr(leases, "utc_now", lambda: later)
    headers = _primary_limit() if primary else _SECONDARY_LIMIT
    state["rate_limit"] = {"methods": {method}, "remaining": 1, "headers": headers}

    result = await leases.renew_execution_claim(
        lease, store=store, service=service, owner=owner
    )

    assert result["status"] == "retry"
    assert result["reasonCode"] == "rate_limited"
    assert wait[0] <= result["retryAfterSeconds"] <= wait[1]
    assert ("resetAt" in result) is primary
    # GitHub never accepted a throttled write: the confirmed lease stands and
    # a PATCH intent stays pending for the renewal after the reset.
    assert state["comments"][0]["body"] == confirmed
    pending = (await store.get(owner)).pending_comment_body
    assert (pending is not None) is (method == "PATCH")

    resumed = await leases.renew_execution_claim(
        lease, store=store, service=service, owner=owner
    )
    assert resumed["status"] == "renewed"
    assert leases.parse_time(resumed["leaseExpiresAt"]) == later + leases.LEASE_DURATION


@pytest.mark.asyncio
async def test_throttled_renewal_that_outlasts_its_lease_revives_with_a_fresh_deadline(
    journey, monkeypatch
):
    from moonmind.workflows.temporal.github_issue_lease_workflow import (
        REVIVE_AFTER_RATE_LIMIT,
    )

    state, service, sessions = journey
    owner = "default/throttled-write-hold"
    store, lease = await _claimed(state, service, sessions, owner)
    later = leases.utc_now() + timedelta(minutes=6)
    monkeypatch.setattr(leases, "utc_now", lambda: later)
    state["rate_limit"] = {
        "methods": {"PATCH"},
        "remaining": 1,
        "headers": _primary_limit(),
    }
    throttled = await leases.renew_execution_claim(
        lease, store=store, service=service, owner=owner
    )
    assert throttled["reasonCode"] == "rate_limited"
    assert (await store.get(owner)).pending_comment_body
    # The hold outlasts the deadline that the throttled write carried.
    after_reset = later + timedelta(minutes=65)
    monkeypatch.setattr(leases, "utc_now", lambda: after_reset)

    result = await leases.renew_execution_claim(
        {**lease, REVIVE_AFTER_RATE_LIMIT: True},
        store=store,
        service=service,
        owner=owner,
    )

    assert result["status"] == "renewed"
    assert (
        leases.parse_time(result["leaseExpiresAt"])
        == after_reset + leases.LEASE_DURATION
    )
    published = parse_attempt_comment(state["comments"][0]["body"]).handoff
    assert not leases.expired(published, now=after_reset)
    assert (await store.get(owner)).pending_comment_body is None


@pytest.mark.asyncio
@pytest.mark.parametrize("revive", [True, False], ids=["after_hold", "without_hold"])
async def test_lease_that_lapsed_during_a_rate_limit_hold_revives_only_on_request(
    journey, monkeypatch, revive
):
    from moonmind.workflows.temporal.github_issue_lease_workflow import (
        REVIVE_AFTER_RATE_LIMIT,
    )

    state, service, sessions = journey
    owner = "default/rate-limit-hold"
    store, lease = await _claimed(state, service, sessions, owner)
    # The window outlasted the lease and the reconciler then retired the
    # advisory status of what looked like an abandoned claim.
    after_reset = leases.utc_now() + timedelta(minutes=65)
    monkeypatch.setattr(leases, "utc_now", lambda: after_reset)
    state["labels"].remove("status: in-progress")

    result = await leases.renew_execution_claim(
        {**lease, REVIVE_AFTER_RATE_LIMIT: True} if revive else lease,
        store=store,
        service=service,
        owner=owner,
    )

    if not revive:
        # Anything else that lapsed still needs fresh admission.
        assert result == {"status": "lost", "reasonCode": "claim_lease_lost"}
        assert state["labels"] == []
        return
    assert result["status"] == "renewed"
    assert result["attemptId"] == lease["attemptId"]
    assert (
        leases.parse_time(result["leaseExpiresAt"])
        == after_reset + leases.LEASE_DURATION
    )
    assert "status: in-progress" in state["labels"]
    assert len(state["comments"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("contender", ["successor", "operator_hold", "live_claim"])
async def test_lapsed_lease_is_not_revived_over_another_claim_or_hold(
    journey, monkeypatch, contender
):
    from moonmind.workflows.temporal.github_issue_lease_workflow import (
        REVIVE_AFTER_RATE_LIMIT,
    )

    state, service, sessions = journey
    owner = "default/rate-limit-contended"
    store, lease = await _claimed(state, service, sessions, owner)
    own = parse_attempt_comment(state["comments"][0]["body"]).handoff
    after_reset = leases.utc_now() + timedelta(minutes=65)
    monkeypatch.setattr(leases, "utc_now", lambda: after_reset)
    other = replace(own, attempt_id="att-other", activity="active")
    if contender == "operator_hold":
        other = replace(other, operator_hold=True)
    state["comments"].insert(
        0 if contender == "live_claim" else 1,
        {
            # An earlier live claim keeps its order; a successor follows ours.
            "id": 0 if contender == "live_claim" else int(lease["commentId"]) + 1,
            "user": {"id": 456, "login": "other-deployment"},
            "author_association": "COLLABORATOR",
            "created_at": "2026-09-01T00:00:00Z",
            "body": render_attempt_comment(leases.with_lease(other, now=after_reset)),
        },
    )
    before = [dict(comment) for comment in state["comments"]]

    result = await leases.renew_execution_claim(
        {**lease, REVIVE_AFTER_RATE_LIMIT: True},
        store=store,
        service=service,
        owner=owner,
    )

    assert result == {"status": "lost", "reasonCode": "claim_lease_lost"}
    assert state["comments"] == before
