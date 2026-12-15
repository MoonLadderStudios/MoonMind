"""One decision says who may read, stop or drive a run."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.db import base as db_base
from api_service.db.models import (
    Base,
    MoonMindWorkflowState,
    SettingsAuditEvent,
    TemporalExecutionCanonicalRecord,
    TemporalExecutionOwnerType,
    TemporalExecutionRecord,
    TemporalWorkflowType,
    WorkflowCheckpointBranch,
    WorkflowCheckpointBranchTurn,
)
from moonmind.security import operator_admission, run_access
from moonmind.security.operator_admission import OperatorAdmission, login_mode_enabled
from moonmind.security.resource_owner import OPERATOR_OWNER_ID
from moonmind.security.run_access import RunAccess, may_access_run

pytestmark = pytest.mark.asyncio

ALICE = str(uuid4())
BOB = str(uuid4())
ADMIN = str(uuid4())
RETIRED = uuid4()
ALICE_RUN = "mm:11111111-1111-1111-1111-111111111111"


def person(owner_id: str, *, is_admin: bool = False) -> OperatorAdmission:
    return OperatorAdmission(via="loopback", owner_id=owner_id, is_admin=is_admin)


@pytest_asyncio.fixture
async def runs(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/runs.db")
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.execute(sa.text("CREATE TABLE retired_user (id CHAR(32))"))
        await connection.execute(
            sa.text("INSERT INTO retired_user VALUES (:id)"), {"id": RETIRED.hex}
        )
    monkeypatch.setattr(db_base, "async_session_maker", maker)
    described: dict[str, tuple[str | None, dict]] = {}

    async def describe(workflow_id):
        parent_id, attributes = described[workflow_id]
        return SimpleNamespace(parent_id=parent_id, search_attributes=attributes)

    monkeypatch.setattr(
        run_access, "_temporal", lambda: SimpleNamespace(describe_workflow=describe)
    )

    async with maker() as session:
        for workflow_id, owner_type, owner_id in (
            (ALICE_RUN, TemporalExecutionOwnerType.USER, ALICE),
            ("system-run", TemporalExecutionOwnerType.SYSTEM, "system"),
            ("service-run", TemporalExecutionOwnerType.SERVICE, "service:loop"),
            ("retired-run", TemporalExecutionOwnerType.USER, str(RETIRED)),
        ):
            session.add(
                TemporalExecutionCanonicalRecord(
                    workflow_id=workflow_id,
                    run_id=f"run-{workflow_id}",
                    namespace="default",
                    workflow_type=TemporalWorkflowType.USER_WORKFLOW,
                    owner_type=owner_type,
                    owner_id=owner_id,
                    state=MoonMindWorkflowState.EXECUTING,
                    entry="user_workflow",
                )
            )
        # Temporal's own start of a merge gate is projected without an owner.
        session.add(
            TemporalExecutionRecord(
                workflow_id=f"merge-automation:{ALICE_RUN}:example/project:7:head",
                run_id="run-merge",
                namespace="default",
                workflow_type=TemporalWorkflowType.USER_WORKFLOW,
                owner_type=TemporalExecutionOwnerType.USER,
                owner_id=None,
                state=MoonMindWorkflowState.EXECUTING,
                entry="user_workflow",
            )
        )
        session.add(
            WorkflowCheckpointBranch(
                branch_id="branch-1",
                workflow_id=ALICE_RUN,
                source_checkpoint_boundary="after_step",
                source_checkpoint_ref="art_checkpoint",
                workspace_policy="fresh",
            )
        )
        session.add(
            WorkflowCheckpointBranchTurn(
                branch_turn_id="turn-1",
                branch_id="branch-1",
                source_checkpoint_ref="art_checkpoint",
                instruction_ref="art_instruction",
                instruction_digest="sha256:0",
                workspace_policy="fresh",
                idempotency_key="turn-1",
            )
        )
        await session.commit()
    yield SimpleNamespace(maker=maker, described=described)
    await engine.dispose()


async def _answers(admission: OperatorAdmission, workflow_id: str) -> list[RunAccess]:
    return [
        access
        for access in RunAccess
        if await may_access_run(admission, workflow_id, access, what="test")
    ]


async def test_owner_drives_administrator_reads_and_stops_others_get_nothing(runs):
    assert await _answers(person(ALICE), ALICE_RUN) == list(RunAccess)
    assert await _answers(person(BOB), ALICE_RUN) == []
    assert await _answers(person(ADMIN, is_admin=True), ALICE_RUN) == [
        RunAccess.READ,
        RunAccess.CANCEL,
    ]
    # An identifier alias names the same run.
    assert await _answers(person(BOB), f"workflow:{ALICE_RUN}") == []
    assert await _answers(person(ALICE), f"workflow:{ALICE_RUN}") == list(RunAccess)


@pytest.mark.parametrize(
    "workflow_id",
    ["system-run", "service-run", "retired-run", "never-recorded", ""],
)
async def test_the_single_operator_drives_every_run_without_reading_an_owner(
    workflow_id, monkeypatch
):
    async def unreadable(*_args, **_kwargs):
        raise AssertionError("the operator's access must not depend on an owner")

    monkeypatch.setattr(run_access, "run_owner_id", unreadable)
    assert await _answers(person(OPERATOR_OWNER_ID), workflow_id) == list(RunAccess)


@pytest.mark.parametrize("workflow_id", ["system-run", "retired-run", "unknown"])
async def test_work_that_names_no_person_belongs_to_no_person(runs, workflow_id):
    assert await _answers(person(ALICE), workflow_id) == []
    assert RunAccess.READ in await _answers(person(ADMIN, is_admin=True), workflow_id)


@pytest.mark.parametrize(
    "workflow_id",
    [
        f"{ALICE_RUN}:agent:build:execution2",
        f"{ALICE_RUN}:publication-recovery:abc",
        f"merge-automation:{ALICE_RUN}:example/project:7:head",
        "checkpoint-branch-turn:turn-1",
        "checkpoint-branch-agent:branch-1:turn-1",
    ],
)
async def test_a_child_belongs_to_the_owner_of_its_run_after_temporal_forgot_it(
    runs, workflow_id
):
    assert await _answers(person(ALICE), workflow_id) == list(RunAccess)
    assert await _answers(person(BOB), workflow_id) == []


async def test_a_run_only_temporal_knows_is_found_there(runs):
    runs.described.update(
        {
            "resolver:pr:7:step": ("resolver:pr:7", {}),
            "resolver:pr:7": (f"merge:{ALICE_RUN}", {}),
            f"merge:{ALICE_RUN}": (ALICE_RUN, {}),
            "nightly-2026-12-15T17:30:00Z": (
                None,
                {"mm_owner_type": ["user"], "mm_owner_id": [BOB]},
            ),
        }
    )
    assert await _answers(person(ALICE), "resolver:pr:7:step") == list(RunAccess)
    assert await _answers(person(BOB), "resolver:pr:7:step") == []
    scheduled = "nightly-2026-12-15T17:30:00Z"
    assert await _answers(person(BOB), scheduled) == list(RunAccess)
    assert await _answers(person(ALICE), scheduled) == []


async def test_an_administrators_read_is_recorded_for_the_owner(runs):
    admin = person(ADMIN, is_admin=True)
    for _ in range(3):  # A page that polls leaves one event, not one per poll.
        assert await may_access_run(admin, ALICE_RUN, RunAccess.READ, what="logs")
    assert await may_access_run(admin, ALICE_RUN, RunAccess.READ, what="chat")
    assert await may_access_run(admin, ALICE_RUN, RunAccess.CANCEL)
    await may_access_run(person(ALICE), ALICE_RUN, RunAccess.READ, what="logs")

    async with runs.maker() as session:
        events = (
            await session.scalars(
                sa.select(SettingsAuditEvent).order_by(SettingsAuditEvent.reason)
            )
        ).all()
    assert [event.reason for event in events] == ["chat", "logs"]
    for event in events:
        assert event.event_type == "workflow.administrator_read"
        assert event.key == ALICE_RUN
        assert event.actor_user_id == UUID(ADMIN)
        assert (event.scope, event.user_id) == ("owner", UUID(ALICE))


async def test_an_administrator_reads_nothing_that_cannot_be_recorded(
    runs, monkeypatch
):
    async def unavailable(*_args, **_kwargs):
        raise RuntimeError("audit store unavailable")

    monkeypatch.setattr(run_access, "record_administrator_read", unavailable)
    with pytest.raises(RuntimeError):
        await may_access_run(
            person(ADMIN, is_admin=True), ALICE_RUN, RunAccess.READ, what="logs"
        )


async def test_login_mode_needs_sign_in_and_the_login_setting(monkeypatch):
    # Omnigent's accounts can be on today without MoonMind having sign-in.
    assert login_mode_enabled({"OMNIGENT_AUTH_ENABLED": "1"}) is False
    monkeypatch.setattr(operator_admission, "SIGN_IN_AVAILABLE", True)
    assert login_mode_enabled({"OMNIGENT_AUTH_ENABLED": "1"}) is True
    assert login_mode_enabled({"OMNIGENT_AUTH_ENABLED": "0"}) is False
    assert login_mode_enabled({}) is False

    # With login on nobody is the single operator, so no owner means no access.
    monkeypatch.setenv("OMNIGENT_AUTH_ENABLED", "1")
    assert not run_access.reaches_every_run(person(OPERATOR_OWNER_ID))
