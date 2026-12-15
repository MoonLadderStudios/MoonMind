"""A run's owner outlives every process and attempt that works for it.

Temporal, the worker replacement, the owner lookup and the secret store are
real. The workflows only stand in for a run and its agent step: what is tested
is whose credentials an activity reaches, wherever in a run's life it runs.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import AsyncExitStack
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ChildWorkflowError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from api_service.db import base as db_base
from api_service.db.models import (
    Base,
    MoonMindWorkflowState,
    TemporalExecutionCanonicalRecord,
    TemporalExecutionOwnerType,
    TemporalWorkflowType,
)
from api_service.services.secrets import SecretsService
from moonmind.security import run_access
from moonmind.security.acting_owner import acting_owner
from moonmind.security.resource_owner import OPERATOR_OWNER_ID
from moonmind.security.run_access import owner_search_attributes, run_owner_id
from moonmind.workflows.temporal.client import TemporalClientAdapter
from moonmind.workflows.temporal.data_converter import MOONMIND_TEMPORAL_DATA_CONVERTER
from tests.helpers.temporal_visibility import register_deployment_search_attributes

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.integration,
    pytest.mark.integration_ci,
    pytest.mark.temporal_boundary,
]

SECRET = "shared-name"
QUEUE = "run-owner-durability"
#: What each activity attempt of a run was given, keyed by its workflow id.
GIVEN: dict[str, list[tuple[str, int, str]]] = defaultdict(list)


@activity.defn
async def use_credential(moment: str) -> None:
    info = activity.info()
    async with db_base.async_session_maker() as session:
        value = await SecretsService.get_secret(session, SECRET)
    GIVEN[info.workflow_id].append((moment, info.attempt, value))
    if info.attempt == 1:
        raise RuntimeError("first attempt lost")


async def _use_credential(moment: str) -> None:
    await workflow.execute_activity(
        use_credential,
        moment,
        start_to_close_timeout=timedelta(seconds=30),
        retry_policy=RetryPolicy(
            initial_interval=timedelta(milliseconds=10), maximum_attempts=2
        ),
    )


@workflow.defn(name="OwnerDurabilityStep")
class Step:
    """An agent step: a child that no API call recorded."""

    @workflow.run
    async def run(self, interrupted: bool) -> None:
        await _use_credential("step")
        if interrupted:
            await workflow.wait_condition(lambda: False)


@workflow.defn(name="OwnerDurabilityRun")
class Run:
    def __init__(self) -> None:
        self._worker_replaced = False

    @workflow.signal
    def worker_replaced(self) -> None:
        self._worker_replaced = True

    @workflow.run
    async def run(self, continued: bool) -> None:
        if continued:
            await _use_credential("continued as new")
            return
        await _use_credential("launched")
        await workflow.wait_condition(lambda: self._worker_replaced)
        await _use_credential("worker replaced")
        run_id = workflow.info().workflow_id
        try:
            await workflow.execute_child_workflow(
                Step.run, True, id=f"{run_id}:agent:1"
            )
        except ChildWorkflowError:
            # An interrupted step restarts as a new attempt of the same run.
            await workflow.execute_child_workflow(
                Step.run, False, id=f"{run_id}:agent:2"
            )
        workflow.continue_as_new(True)


@workflow.defn(name="OwnerDurabilityRecovery")
class Recovery:
    """Work the API starts later to finish a run, which nothing records."""

    @workflow.run
    async def run(self) -> None:
        await _use_credential("recovery")


async def _until(condition) -> None:
    async with asyncio.timeout(60):
        while not condition():
            await asyncio.sleep(0.05)


async def test_every_attempt_of_a_run_gets_its_owners_credentials_only(
    tmp_path, monkeypatch
):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/owners.db")
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(db_base, "async_session_maker", maker)
    GIVEN.clear()

    owners = {f"mm:{uuid4()}": str(uuid4()) for _ in range(2)}
    records = {}
    async with maker() as session:
        for run, owner in owners.items():
            records[run] = TemporalExecutionCanonicalRecord(
                workflow_id=run,
                run_id="recorded-at-launch",
                namespace="default",
                workflow_type=TemporalWorkflowType.USER_WORKFLOW,
                owner_type=TemporalExecutionOwnerType.USER,
                owner_id=owner,
                state=MoonMindWorkflowState.EXECUTING,
                entry="user_workflow",
            )
            session.add(records[run])
        for owner in (*owners.values(), OPERATOR_OWNER_ID):
            with acting_owner(owner):
                await SecretsService.create_secret(
                    session, SECRET, f"value-of-{owner}", owner_id=owner
                )
        await session.commit()

    async with (
        await WorkflowEnvironment.start_local(
            data_converter=MOONMIND_TEMPORAL_DATA_CONVERTER
        ) as env,
        AsyncExitStack() as stack,
    ):
        await register_deployment_search_attributes(env)
        client = env.client
        adapter = TemporalClientAdapter(client)
        monkeypatch.setattr(run_access, "_temporal", lambda: adapter)

        def worker() -> Worker:
            return Worker(
                client,
                task_queue=QUEUE,
                workflows=[Run, Step, Recovery],
                activities=[use_credential],
                workflow_runner=UnsandboxedWorkflowRunner(),
                max_cached_workflows=0,
            )

        async with worker():
            handles = {
                run: await client.start_workflow(
                    Run.run, False, id=run, task_queue=QUEUE
                )
                for run in owners
            }
            await _until(lambda: all(len(GIVEN[run]) == 2 for run in owners))
        # Nothing of the first worker is left when the second takes over.
        await stack.enter_async_context(worker())
        for run, handle in handles.items():
            await handle.signal(Run.worker_replaced)
            step = f"{run}:agent:1"
            await _until(lambda: len(GIVEN[step]) == 2)  # noqa: B023
            assert await run_owner_id(step) == owners[run]
            await client.get_workflow_handle(step).terminate(reason="host lost")
            await handle.result()

            recovery = f"recovery-of-{run}"
            await adapter.start_workflow(
                workflow_type="OwnerDurabilityRecovery",
                workflow_id=recovery,
                task_queue=QUEUE,
                search_attributes=owner_search_attributes(records[run]),
            )
            await client.get_workflow_handle(recovery).result()
            assert await run_owner_id(recovery) == owners[run]

    for run, owner in owners.items():
        own = f"value-of-{owner}"
        assert GIVEN[run] == [
            (moment, attempt, own)
            for moment in ("launched", "worker replaced", "continued as new")
            for attempt in (1, 2)
        ]
        for step in (f"{run}:agent:1", f"{run}:agent:2"):
            assert GIVEN[step] == [("step", 1, own), ("step", 2, own)]
        assert GIVEN[f"recovery-of-{run}"] == [
            ("recovery", 1, own),
            ("recovery", 2, own),
        ]
    await engine.dispose()
