"""Unit tests for Temporal Schedule CRUD on TemporalClientAdapter.

Covers T010 (create_schedule), T016 (describe/update/pause/unpause/trigger/delete),
and T017 (SDK error wrapping).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from temporalio.client import ScheduleOverlapPolicy, ScheduleUpdate
from temporalio.common import SearchAttributeKey
from temporalio.service import RPCError, RPCStatusCode

from moonmind.workflows.temporal.client import (
    MANAGED_RUNTIME_WORKSPACE_CLEANUP_SCHEDULE_ID,
    MANAGED_RUNTIME_WORKSPACE_CLEANUP_WORKFLOW_ID_BASE,
    MANAGED_SESSION_RECONCILE_SCHEDULE_ID,
    MANAGED_SESSION_RECONCILE_WORKFLOW_ID_BASE,
    ScheduleTriggerResult,
    TemporalClientAdapter,
    _build_typed_search_attributes,
)
from moonmind.workflows.temporal.schedule_errors import (
    ScheduleAlreadyExistsError,
    ScheduleNotFoundError,
    ScheduleOperationError,
)

_TEST_UUID = UUID("a1b2c3d4-e5f6-7890-abcd-ef1234567890")
_SCHEDULE_ID = f"mm-schedule:{_TEST_UUID}"

def _make_adapter(client: Any) -> TemporalClientAdapter:
    """Create an adapter with a pre-injected mock client and worker topology."""
    adapter = TemporalClientAdapter(client=client)
    # Pre-set task queue so _get_task_queue() doesn't require settings
    adapter._workflow_topology = SimpleNamespace(task_queues=["mm.workflow"])
    return adapter

def _mock_schedule_handle(*, describe_side_effect: Exception | None = None) -> MagicMock:
    """Build a mock ScheduleHandle with async methods."""
    handle = MagicMock()
    if describe_side_effect:
        handle.describe = AsyncMock(side_effect=describe_side_effect)
    else:
        handle.describe = AsyncMock(return_value=MagicMock())
    handle.pause = AsyncMock()
    handle.unpause = AsyncMock()
    handle.trigger = AsyncMock()
    handle.delete = AsyncMock()
    handle.update = AsyncMock()
    return handle

async def _run_schedule_update_callback(handle: MagicMock, update_input: Any) -> Any:
    update_callback = handle.update.call_args[0][0]
    update = await update_callback(update_input)
    assert isinstance(update, ScheduleUpdate)
    return update.schedule


def test_build_typed_search_attributes_encodes_target_facets_as_keyword_lists() -> None:
    typed_search_attributes = _build_typed_search_attributes(
        {
            "mm_target_runtime": ["codex_cli"],
            "mm_target_skill": ["pr-resolver"],
        }
    )

    assert typed_search_attributes is not None
    assert typed_search_attributes.get(
        SearchAttributeKey.for_keyword_list("mm_target_runtime")
    ) == ["codex_cli"]
    assert typed_search_attributes.get(
        SearchAttributeKey.for_keyword_list("mm_target_skill")
    ) == ["pr-resolver"]


def test_build_typed_search_attributes_encodes_single_title_token_as_keyword_list() -> None:
    typed_search_attributes = _build_typed_search_attributes({"mm_title": ["run"]})

    assert typed_search_attributes is not None
    assert typed_search_attributes.get(
        SearchAttributeKey.for_keyword_list("mm_title")
    ) == ["run"]
    assert typed_search_attributes.get(SearchAttributeKey.for_keyword("mm_title")) is None


def test_build_typed_search_attributes_encodes_provider_profile_as_text() -> None:
    typed_search_attributes = _build_typed_search_attributes(
        {"mm_provider_profile": ["ppstrecorded ppidabc"]}
    )

    assert typed_search_attributes is not None
    assert typed_search_attributes.get(
        SearchAttributeKey.for_text("mm_provider_profile")
    ) == "ppstrecorded ppidabc"
    assert (
        typed_search_attributes.get(SearchAttributeKey.for_keyword("mm_provider_profile"))
        is None
    )


# ---------------------------------------------------------------------------
# T010: create_schedule
# ---------------------------------------------------------------------------

class TestCreateSchedule:
    """DOC-REQ-001: create Temporal Schedule via SDK."""

    @pytest.mark.asyncio
    async def test_creates_schedule_with_correct_id(self) -> None:
        mock_handle = MagicMock()
        mock_handle.id = _SCHEDULE_ID
        mock_client = MagicMock()
        mock_client.create_schedule = AsyncMock(return_value=mock_handle)

        adapter = _make_adapter(mock_client)
        result = await adapter.create_schedule(
            definition_id=_TEST_UUID,
            cron_expression="0 0 * * *",
            workflow_type="MoonMind.UserWorkflow",
        )

        assert result == _SCHEDULE_ID
        mock_client.create_schedule.assert_awaited_once()
        call_args = mock_client.create_schedule.call_args
        assert call_args[0][0] == _SCHEDULE_ID  # first positional arg
        
        schedule_arg = call_args[0][1]
        assert schedule_arg.action.id == f"mm:{_TEST_UUID}"
        assert schedule_arg.action.task_queue == "mm.workflow.user.v2"

    @pytest.mark.asyncio
    async def test_does_not_template_scheduled_for_search_attribute(self) -> None:
        mock_handle = MagicMock()
        mock_handle.id = _SCHEDULE_ID
        mock_client = MagicMock()
        mock_client.create_schedule = AsyncMock(return_value=mock_handle)

        adapter = _make_adapter(mock_client)
        await adapter.create_schedule(
            definition_id=_TEST_UUID,
            cron_expression="0 0 * * *",
            workflow_type="MoonMind.UserWorkflow",
            search_attributes={
                "mm_owner_type": "user",
                "mm_owner_id": "owner-123",
            },
        )

        schedule_arg = mock_client.create_schedule.call_args[0][1]
        typed_search_attributes = schedule_arg.action.typed_search_attributes
        assert typed_search_attributes is not None
        assert (
            typed_search_attributes.get(SearchAttributeKey.for_keyword("mm_owner_id"))
            == "owner-123"
        )
        assert (
            typed_search_attributes.get(SearchAttributeKey.for_keyword("mm_owner_type"))
            == "user"
        )
        assert (
            typed_search_attributes.get(
                SearchAttributeKey.for_datetime("mm_scheduled_for")
            )
            is None
        )

    @pytest.mark.asyncio
    async def test_overlap_policy_passed_through(self) -> None:

        mock_handle = MagicMock()
        mock_handle.id = _SCHEDULE_ID
        mock_client = MagicMock()
        mock_client.create_schedule = AsyncMock(return_value=mock_handle)

        adapter = _make_adapter(mock_client)
        await adapter.create_schedule(
            definition_id=_TEST_UUID,
            cron_expression="0 0 * * *",
            overlap_mode="allow",
            workflow_type="MoonMind.UserWorkflow",
        )

        schedule_arg = mock_client.create_schedule.call_args[0][1]
        assert schedule_arg.policy.overlap == ScheduleOverlapPolicy.ALLOW_ALL

    @pytest.mark.asyncio
    async def test_catchup_policy_passed_through(self) -> None:

        mock_handle = MagicMock()
        mock_handle.id = _SCHEDULE_ID
        mock_client = MagicMock()
        mock_client.create_schedule = AsyncMock(return_value=mock_handle)

        adapter = _make_adapter(mock_client)
        await adapter.create_schedule(
            definition_id=_TEST_UUID,
            cron_expression="0 0 * * *",
            catchup_mode="all",
            workflow_type="MoonMind.UserWorkflow",
        )

        schedule_arg = mock_client.create_schedule.call_args[0][1]
        assert schedule_arg.policy.catchup_window == timedelta(days=365)

class TestManagedSessionReconcileSchedule:
    @pytest.mark.asyncio
    async def test_creates_managed_session_reconcile_schedule_when_missing(self) -> None:
        mock_created_handle = MagicMock()
        mock_created_handle.id = MANAGED_SESSION_RECONCILE_SCHEDULE_ID
        mock_existing_handle = _mock_schedule_handle(
            describe_side_effect=Exception("not found")
        )
        mock_existing_handle.update = AsyncMock(side_effect=Exception("not found"))
        mock_client = MagicMock()
        mock_client.get_schedule_handle.return_value = mock_existing_handle
        mock_client.create_schedule = AsyncMock(return_value=mock_created_handle)

        adapter = _make_adapter(mock_client)
        result = await adapter.ensure_managed_session_reconcile_schedule(
            cron_expression="*/5 * * * *"
        )

        assert result == MANAGED_SESSION_RECONCILE_SCHEDULE_ID
        mock_client.create_schedule.assert_awaited_once()
        schedule_id, schedule = mock_client.create_schedule.call_args[0]
        assert schedule_id == MANAGED_SESSION_RECONCILE_SCHEDULE_ID
        assert schedule.action.workflow == "MoonMind.ManagedSessionReconcile"
        assert schedule.action.id == MANAGED_SESSION_RECONCILE_WORKFLOW_ID_BASE
        assert schedule.action.task_queue == "mm.workflow"
        assert schedule.action.static_summary == "Managed session reconcile"
        assert schedule.spec.cron_expressions == ["*/5 * * * *"]
        assert schedule.policy.overlap == ScheduleOverlapPolicy.SKIP

    @pytest.mark.asyncio
    async def test_managed_session_reconcile_schedule_defaults_and_disabled_state(
        self,
    ) -> None:
        mock_created_handle = MagicMock()
        mock_created_handle.id = MANAGED_SESSION_RECONCILE_SCHEDULE_ID
        mock_existing_handle = _mock_schedule_handle(
            describe_side_effect=Exception("not found")
        )
        mock_existing_handle.update = AsyncMock(side_effect=Exception("not found"))
        mock_client = MagicMock()
        mock_client.get_schedule_handle.return_value = mock_existing_handle
        mock_client.create_schedule = AsyncMock(return_value=mock_created_handle)

        adapter = _make_adapter(mock_client)
        result = await adapter.ensure_managed_session_reconcile_schedule(
            enabled=False
        )

        assert result == MANAGED_SESSION_RECONCILE_SCHEDULE_ID
        schedule_id, schedule = mock_client.create_schedule.call_args[0]
        assert schedule_id == MANAGED_SESSION_RECONCILE_SCHEDULE_ID
        assert schedule.action.id == MANAGED_SESSION_RECONCILE_WORKFLOW_ID_BASE
        assert schedule.spec.cron_expressions == ["*/10 * * * *"]
        assert schedule.spec.time_zone_name == "UTC"
        assert schedule.state.paused is True
        assert schedule.state.note == "Managed Codex session reconcile and orphan sweep"

    @pytest.mark.asyncio
    async def test_updates_existing_managed_session_reconcile_schedule(self) -> None:
        mock_existing_handle = _mock_schedule_handle()
        mock_client = MagicMock()
        mock_client.get_schedule_handle.return_value = mock_existing_handle
        mock_client.create_schedule = AsyncMock()

        adapter = _make_adapter(mock_client)
        result = await adapter.ensure_managed_session_reconcile_schedule()

        assert result == MANAGED_SESSION_RECONCILE_SCHEDULE_ID
        mock_existing_handle.update.assert_awaited_once()
        mock_client.create_schedule.assert_not_awaited()
        updater = mock_existing_handle.update.call_args[0][0]
        update = await updater(MagicMock())
        assert isinstance(update, ScheduleUpdate)
        assert update.schedule.action.workflow == "MoonMind.ManagedSessionReconcile"


class TestManagedRuntimeWorkspaceCleanupSchedule:
    @pytest.mark.asyncio
    async def test_creates_enabled_cleanup_schedule_by_default(self) -> None:
        mock_created_handle = MagicMock()
        mock_created_handle.id = MANAGED_RUNTIME_WORKSPACE_CLEANUP_SCHEDULE_ID
        mock_existing_handle = _mock_schedule_handle(
            describe_side_effect=Exception("not found")
        )
        mock_existing_handle.update = AsyncMock(side_effect=Exception("not found"))
        mock_client = MagicMock()
        mock_client.get_schedule_handle.return_value = mock_existing_handle
        mock_client.create_schedule = AsyncMock(return_value=mock_created_handle)

        adapter = _make_adapter(mock_client)
        result = await adapter.ensure_managed_runtime_workspace_cleanup_schedule()

        assert result == MANAGED_RUNTIME_WORKSPACE_CLEANUP_SCHEDULE_ID
        schedule_id, schedule = mock_client.create_schedule.call_args[0]
        assert schedule_id == MANAGED_RUNTIME_WORKSPACE_CLEANUP_SCHEDULE_ID
        assert schedule.action.workflow == "MoonMind.ManagedRuntimeWorkspaceCleanup"
        assert schedule.action.id == (
            MANAGED_RUNTIME_WORKSPACE_CLEANUP_WORKFLOW_ID_BASE
        )
        assert schedule.action.task_queue == "mm.workflow"
        assert schedule.action.static_summary == "Deployment storage maintenance"
        assert schedule.spec.cron_expressions == ["0 * * * *"]
        assert schedule.policy.overlap == ScheduleOverlapPolicy.SKIP
        assert schedule.policy.catchup_window == timedelta(minutes=15)
        assert schedule.state.paused is False
        assert "dry-run" not in schedule.action.static_details

    @pytest.mark.asyncio
    async def test_explicit_disable_creates_paused_cleanup_schedule(self) -> None:
        mock_created_handle = MagicMock()
        mock_created_handle.id = MANAGED_RUNTIME_WORKSPACE_CLEANUP_SCHEDULE_ID
        mock_existing_handle = _mock_schedule_handle()
        mock_existing_handle.update = AsyncMock(side_effect=Exception("not found"))
        mock_client = MagicMock()
        mock_client.get_schedule_handle.return_value = mock_existing_handle
        mock_client.create_schedule = AsyncMock(return_value=mock_created_handle)

        adapter = _make_adapter(mock_client)
        await adapter.ensure_managed_runtime_workspace_cleanup_schedule(enabled=False)

        schedule = mock_client.create_schedule.call_args[0][1]
        assert schedule.state.paused is True

    @pytest.mark.asyncio
    async def test_mm948_updates_existing_cleanup_schedule(self) -> None:
        mock_existing_handle = _mock_schedule_handle()
        mock_client = MagicMock()
        mock_client.get_schedule_handle.return_value = mock_existing_handle
        mock_client.create_schedule = AsyncMock()

        adapter = _make_adapter(mock_client)
        result = await adapter.ensure_managed_runtime_workspace_cleanup_schedule(
            enabled=True
        )

        assert result == MANAGED_RUNTIME_WORKSPACE_CLEANUP_SCHEDULE_ID
        mock_existing_handle.update.assert_awaited_once()
        mock_client.create_schedule.assert_not_awaited()
        updater = mock_existing_handle.update.call_args[0][0]
        update = await updater(MagicMock())
        assert isinstance(update, ScheduleUpdate)
        assert update.schedule.action.workflow == "MoonMind.ManagedRuntimeWorkspaceCleanup"
        assert update.schedule.state.paused is False

    @pytest.mark.asyncio
    async def test_restart_reconciles_previously_paused_schedule_to_enabled(
        self,
    ) -> None:
        mock_existing_handle = _mock_schedule_handle()
        mock_client = MagicMock()
        mock_client.get_schedule_handle.return_value = mock_existing_handle
        mock_client.create_schedule = AsyncMock()
        adapter = _make_adapter(mock_client)
        result = await adapter.ensure_managed_runtime_workspace_cleanup_schedule()

        assert result == MANAGED_RUNTIME_WORKSPACE_CLEANUP_SCHEDULE_ID
        mock_existing_handle.update.assert_awaited_once()
        mock_client.create_schedule.assert_not_awaited()
        updater = mock_existing_handle.update.call_args[0][0]
        existing_schedule = MagicMock()
        existing_schedule.state.paused = True
        update = await updater(
            SimpleNamespace(description=SimpleNamespace(schedule=existing_schedule))
        )
        assert isinstance(update, ScheduleUpdate)
        assert update.schedule.action.workflow == "MoonMind.ManagedRuntimeWorkspaceCleanup"
        assert update.schedule.state.paused is False

    @pytest.mark.asyncio
    async def test_explicit_disable_reconciles_existing_schedule_to_paused(self) -> None:
        mock_existing_handle = _mock_schedule_handle()
        mock_client = MagicMock()
        mock_client.get_schedule_handle.return_value = mock_existing_handle
        mock_client.create_schedule = AsyncMock()

        adapter = _make_adapter(mock_client)
        await adapter.ensure_managed_runtime_workspace_cleanup_schedule(enabled=False)

        updater = mock_existing_handle.update.call_args[0][0]
        update = await updater(MagicMock())
        assert update.schedule.state.paused is True

    @pytest.mark.asyncio
    async def test_jitter_passed_through(self) -> None:
        mock_handle = MagicMock()
        mock_handle.id = _SCHEDULE_ID
        mock_client = MagicMock()
        mock_client.create_schedule = AsyncMock(return_value=mock_handle)

        adapter = _make_adapter(mock_client)
        await adapter.create_schedule(
            definition_id=_TEST_UUID,
            cron_expression="0 0 * * *",
            jitter_seconds=30,
            workflow_type="MoonMind.UserWorkflow",
        )

        schedule_arg = mock_client.create_schedule.call_args[0][1]
        assert schedule_arg.spec.jitter == timedelta(seconds=30)

    @pytest.mark.asyncio
    async def test_disabled_creates_paused_schedule(self) -> None:
        mock_handle = MagicMock()
        mock_handle.id = _SCHEDULE_ID
        mock_client = MagicMock()
        mock_client.create_schedule = AsyncMock(return_value=mock_handle)

        adapter = _make_adapter(mock_client)
        await adapter.create_schedule(
            definition_id=_TEST_UUID,
            cron_expression="0 0 * * *",
            enabled=False,
            workflow_type="MoonMind.UserWorkflow",
        )

        schedule_arg = mock_client.create_schedule.call_args[0][1]
        assert schedule_arg.state.paused is True

    @pytest.mark.asyncio
    async def test_already_exists_raises(self) -> None:
        mock_client = MagicMock()
        mock_client.create_schedule = AsyncMock(
            side_effect=Exception("Schedule already exists")
        )

        adapter = _make_adapter(mock_client)
        with pytest.raises(ScheduleAlreadyExistsError):
            await adapter.create_schedule(
                definition_id=_TEST_UUID,
                cron_expression="0 0 * * *",
                workflow_type="MoonMind.UserWorkflow",
            )

    @pytest.mark.asyncio
    async def test_unknown_error_raises_operation_error(self) -> None:
        mock_client = MagicMock()
        mock_client.create_schedule = AsyncMock(
            side_effect=RuntimeError("connection lost")
        )

        adapter = _make_adapter(mock_client)
        with pytest.raises(ScheduleOperationError, match="connection lost"):
            await adapter.create_schedule(
                definition_id=_TEST_UUID,
                cron_expression="0 0 * * *",
                workflow_type="MoonMind.UserWorkflow",
            )

# ---------------------------------------------------------------------------
# T016: describe, update, pause, unpause, trigger, delete
# ---------------------------------------------------------------------------

class TestUpdateSchedule:
    """DOC-REQ-002: update schedule."""

    @pytest.mark.asyncio
    async def test_calls_handle_update_with_all_params(self) -> None:
        handle = _mock_schedule_handle()
        mock_client = MagicMock()
        mock_client.get_schedule_handle = MagicMock(return_value=handle)

        # Mock the input to the update callback
        mock_schedule = MagicMock()
        mock_schedule.spec.cron_expressions = ["0 0 * * *"]
        mock_schedule.spec.time_zone_name = "UTC"
        mock_schedule.spec.jitter = timedelta(seconds=0)

        mock_schedule.policy.overlap.name = "SKIP"
        mock_schedule.policy.catchup_window = timedelta(minutes=15)

        mock_schedule.state.paused = False
        mock_schedule.state.note = ""
        mock_update_input = SimpleNamespace(
            description=SimpleNamespace(schedule=mock_schedule)
        )

        adapter = _make_adapter(mock_client)
        await adapter.update_schedule(
            definition_id=_TEST_UUID,
            cron_expression="0 12 * * *",
            timezone="America/New_York",
            overlap_mode="allow",
            catchup_mode="none",
            jitter_seconds=60,
            enabled=False,
            note="Updated note",
        )
        handle.update.assert_awaited_once()

        updated_schedule = await _run_schedule_update_callback(
            handle,
            mock_update_input,
        )

        assert updated_schedule.spec.cron_expressions == ["0 12 * * *"]
        assert updated_schedule.spec.time_zone_name == "America/New_York"
        assert updated_schedule.spec.jitter == timedelta(seconds=60)
        assert updated_schedule.policy.overlap == ScheduleOverlapPolicy.ALLOW_ALL
        assert updated_schedule.policy.catchup_window == timedelta(seconds=0)
        assert updated_schedule.state.paused is True
        assert updated_schedule.state.note == "Updated note"

    @pytest.mark.asyncio
    async def test_update_preserves_unprovided_fields(self) -> None:
        handle = _mock_schedule_handle()
        mock_client = MagicMock()
        mock_client.get_schedule_handle = MagicMock(return_value=handle)

        mock_schedule = MagicMock()
        mock_schedule.spec.cron_expressions = ["0 0 * * *"]
        mock_schedule.spec.time_zone_name = "UTC"
        mock_schedule.spec.jitter = timedelta(seconds=30)

        mock_schedule.policy.overlap.name = "SKIP"
        mock_schedule.policy.catchup_window = timedelta(days=365) # catchup_mode = "all"

        mock_schedule.state.paused = True # enabled = False
        mock_schedule.state.note = "Original note"
        mock_update_input = SimpleNamespace(
            description=SimpleNamespace(schedule=mock_schedule)
        )

        adapter = _make_adapter(mock_client)
        await adapter.update_schedule(definition_id=_TEST_UUID)

        handle.update.assert_awaited_once()
        updated_schedule = await _run_schedule_update_callback(
            handle,
            mock_update_input,
        )

        # Verify fields are preserved
        assert updated_schedule.spec.cron_expressions == ["0 0 * * *"]
        assert updated_schedule.spec.time_zone_name == "UTC"
        assert updated_schedule.spec.jitter == timedelta(seconds=30)
        assert updated_schedule.policy.overlap.name == "SKIP"
        assert updated_schedule.policy.catchup_window == timedelta(days=365)
        assert updated_schedule.state.paused is True
        assert updated_schedule.state.note == "Original note"

    @pytest.mark.asyncio
    async def test_update_rewrites_schedule_action_when_workflow_input_provided(
        self,
    ) -> None:
        handle = _mock_schedule_handle()
        mock_client = MagicMock()
        mock_client.get_schedule_handle = MagicMock(return_value=handle)

        mock_schedule = MagicMock()
        mock_schedule.spec.cron_expressions = ["0 0 * * *"]
        mock_schedule.spec.time_zone_name = "UTC"
        mock_schedule.spec.jitter = timedelta(seconds=0)
        mock_schedule.policy.overlap.name = "SKIP"
        mock_schedule.policy.catchup_window = timedelta(minutes=15)
        mock_schedule.state.paused = False
        mock_schedule.state.note = "Original note"
        mock_update_input = SimpleNamespace(
            description=SimpleNamespace(schedule=mock_schedule)
        )

        adapter = _make_adapter(mock_client)
        workflow_input = {
            "workflow_type": "MoonMind.UserWorkflow",
            "initial_parameters": {"task": {"instructions": "Queue job"}},
        }
        await adapter.update_schedule(
            definition_id=_TEST_UUID,
            workflow_type="MoonMind.UserWorkflow",
            workflow_input=workflow_input,
            memo={"definitionId": str(_TEST_UUID)},
            search_attributes={
                "mm_owner_type": "user",
                "mm_owner_id": "owner-123",
            },
        )

        updated_schedule = await _run_schedule_update_callback(
            handle,
            mock_update_input,
        )

        assert updated_schedule.action.workflow == "MoonMind.UserWorkflow"
        assert updated_schedule.action.args == [
            {**workflow_input, "linked_recovery_retired": True}
        ]
        assert "linked_recovery_retired" not in workflow_input
        assert updated_schedule.action.id == f"mm:{_TEST_UUID}"
        assert updated_schedule.action.task_queue == "mm.workflow.user.v2"
        assert updated_schedule.action.memo == {"definitionId": str(_TEST_UUID)}
        typed_search_attributes = updated_schedule.action.typed_search_attributes
        assert typed_search_attributes.get(SearchAttributeKey.for_keyword("mm_owner_id")) == (
            "owner-123"
        )

    @pytest.mark.asyncio
    async def test_update_resolves_task_queue_for_workflow_type(self) -> None:
        handle = _mock_schedule_handle()
        mock_client = MagicMock()
        mock_client.get_schedule_handle = MagicMock(return_value=handle)

        adapter = _make_adapter(mock_client)
        adapter._get_task_queue = MagicMock(return_value="mm.workflow.user.v2")

        await adapter.update_schedule(
            definition_id=_TEST_UUID,
            workflow_type="MoonMind.UserWorkflow.v2",
            workflow_input={"workflow_type": "MoonMind.UserWorkflow.v2"},
        )

        adapter._get_task_queue.assert_called_once_with("MoonMind.UserWorkflow.v2", memo=None)

class TestDescribeSchedule:
    """DOC-REQ-002: describe schedule."""

    @pytest.mark.asyncio
    async def test_returns_description(self) -> None:
        expected = MagicMock(name="ScheduleDescription")
        handle = _mock_schedule_handle()
        handle.describe.return_value = expected

        mock_client = MagicMock()
        mock_client.get_schedule_handle = MagicMock(return_value=handle)

        adapter = _make_adapter(mock_client)
        result = await adapter.describe_schedule(definition_id=_TEST_UUID)
        assert result is expected

    @pytest.mark.asyncio
    async def test_not_found_raises(self) -> None:
        handle = _mock_schedule_handle(
            describe_side_effect=RPCError(
                "workflow not found for ID: temporal-sys-scheduler:" + _SCHEDULE_ID,
                RPCStatusCode.NOT_FOUND,
                b"",
            )
        )
        mock_client = MagicMock()
        mock_client.get_schedule_handle = MagicMock(return_value=handle)

        adapter = _make_adapter(mock_client)
        with pytest.raises(ScheduleNotFoundError):
            await adapter.describe_schedule(definition_id=_TEST_UUID)

    @pytest.mark.asyncio
    async def test_unavailable_is_not_mistaken_for_an_absent_schedule(self) -> None:
        handle = _mock_schedule_handle(
            describe_side_effect=RPCError(
                "schedule not found in unavailable service",
                RPCStatusCode.UNAVAILABLE,
                b"",
            )
        )
        mock_client = MagicMock()
        mock_client.get_schedule_handle = MagicMock(return_value=handle)

        with pytest.raises(ScheduleOperationError):
            await _make_adapter(mock_client).describe_schedule(definition_id=_TEST_UUID)

class TestListSchedulesById:
    @staticmethod
    def _client_listing(
        entries: list[Any] | None = None, error: Exception | None = None
    ):
        async def iterate():
            for entry in entries or []:
                yield entry
            if error is not None:
                raise error

        client = MagicMock()
        client.list_schedules = AsyncMock(side_effect=lambda: iterate())
        return client

    @pytest.mark.asyncio
    async def test_keys_every_listed_schedule_by_id(self) -> None:
        first = SimpleNamespace(id=_SCHEDULE_ID)
        second = SimpleNamespace(id="mm-schedule:other")

        listing = await _make_adapter(
            self._client_listing([first, second])
        ).list_schedules_by_id()

        assert listing == {_SCHEDULE_ID: first, "mm-schedule:other": second}

    @pytest.mark.asyncio
    async def test_listing_failure_wraps(self) -> None:
        client = self._client_listing(
            [SimpleNamespace(id=_SCHEDULE_ID)],
            RPCError("visibility unavailable", RPCStatusCode.UNAVAILABLE, b""),
        )

        with pytest.raises(ScheduleOperationError, match="Failed to list schedules"):
            await _make_adapter(client).list_schedules_by_id()


class TestPauseSchedule:
    """DOC-REQ-002: pause schedule."""

    @pytest.mark.asyncio
    async def test_calls_handle_pause(self) -> None:
        handle = _mock_schedule_handle()
        mock_client = MagicMock()
        mock_client.get_schedule_handle = MagicMock(return_value=handle)

        adapter = _make_adapter(mock_client)
        await adapter.pause_schedule(definition_id=_TEST_UUID)
        handle.pause.assert_awaited_once()

class TestUnpauseSchedule:
    """DOC-REQ-002: unpause schedule."""

    @pytest.mark.asyncio
    async def test_calls_handle_unpause(self) -> None:
        handle = _mock_schedule_handle()
        mock_client = MagicMock()
        mock_client.get_schedule_handle = MagicMock(return_value=handle)

        adapter = _make_adapter(mock_client)
        await adapter.unpause_schedule(definition_id=_TEST_UUID)
        handle.unpause.assert_awaited_once()

class TestTriggerSchedule:
    """DOC-REQ-002: trigger schedule."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "fault",
        [
            None,
            "second_owner",
            "not_ready",
            "wrong_parent",
            "wrong_run",
            "child_finished",
            "paused",
        ],
    )
    async def test_review_ready_overlap_is_bounded_and_requires_live_merge_owner(
        self, fault
    ):
        from temporalio.client import WorkflowExecutionStatus

        parent_id = f"mm:{_TEST_UUID}-2026-10-29T00:00:00Z"
        handle = _mock_schedule_handle()
        handle.id = _SCHEDULE_ID
        description = SimpleNamespace(
            schedule=SimpleNamespace(
                policy=SimpleNamespace(overlap=ScheduleOverlapPolicy.SKIP),
                state=SimpleNamespace(paused=fault == "paused"),
            ),
            info=SimpleNamespace(
                running_actions=[
                    SimpleNamespace(workflow_id=parent_id, first_execution_run_id="run")
                ]
            ),
        )
        if fault == "second_owner":
            description.info.running_actions.append(
                SimpleNamespace(workflow_id="other", first_execution_run_id="other-run")
            )
        handle.describe.return_value = description
        marker = {
            "definitionId": str(_TEST_UUID),
            "mergeWorkflowId": "merge-owner",
            "state": "review_ready",
        }
        if fault == "not_ready":
            marker["state"] = "implementing"
        parent = SimpleNamespace(
            status=WorkflowExecutionStatus.RUNNING,
            memo=AsyncMock(return_value={"implementationAvailability": marker}),
        )
        child = SimpleNamespace(
            status=(
                WorkflowExecutionStatus.COMPLETED
                if fault == "child_finished"
                else WorkflowExecutionStatus.RUNNING
            ),
            workflow_type="MoonMind.MergeAutomation",
            parent_id="other" if fault == "wrong_parent" else parent_id,
            parent_run_id="other-run" if fault == "wrong_run" else "run",
        )
        client = MagicMock(namespace="default", identity="test")
        client.get_schedule_handle.return_value = handle
        client.get_workflow_handle.side_effect = lambda wid, **kw: SimpleNamespace(
            describe=AsyncMock(return_value=child if wid == "merge-owner" else parent)
        )
        client.workflow_service.patch_schedule = AsyncMock()
        adapter = _make_adapter(client)
        adapter.observe_schedule_trigger = AsyncMock(
            return_value=ScheduleTriggerResult(disposition="started")
        )
        result = await adapter.trigger_schedule(
            definition_id=_TEST_UUID,
            request_id="stable-handoff",
            review_ready_owner=(parent_id, "run"),
        )
        if fault is None:
            request = client.workflow_service.patch_schedule.await_args.args[0]
            assert request.request_id == "stable-handoff"
            assert (
                request.patch.trigger_immediately.overlap_policy
                == ScheduleOverlapPolicy.ALLOW_ALL.value
            )
            assert description.schedule.policy.overlap == ScheduleOverlapPolicy.SKIP
            assert result.disposition == "started"
        else:
            client.workflow_service.patch_schedule.assert_not_awaited()
            assert result.disposition == "skipped"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "scheduled_at",
        [
            datetime(2026, 10, 25, 1, 2, 3, 123456, tzinfo=timezone.utc),
            datetime(1969, 12, 31, 23, 59, 59, 654321, tzinfo=timezone.utc),
        ],
    )
    async def test_calls_handle_trigger(self, scheduled_at: datetime) -> None:
        from temporalio.api.workflowservice.v1 import PatchScheduleRequest

        handle = _mock_schedule_handle()
        mock_client = MagicMock()
        mock_client.get_schedule_handle = MagicMock(return_value=handle)
        mock_client.namespace = "default"
        mock_client.identity = "test-client"
        handle.id = _SCHEDULE_ID
        mock_client.workflow_service.patch_schedule = AsyncMock()

        adapter = _make_adapter(mock_client)
        await adapter.trigger_schedule(
            definition_id=_TEST_UUID, scheduled_at=scheduled_at
        )
        mock_client.workflow_service.patch_schedule.assert_awaited_once()
        patch = mock_client.workflow_service.patch_schedule.call_args.args[0]
        assert patch.schedule_id == _SCHEDULE_ID
        assert patch.request_id
        assert patch.patch.trigger_immediately.HasField("scheduled_time")
        decoded = PatchScheduleRequest.FromString(patch.SerializeToString())
        assert decoded.patch.trigger_immediately.scheduled_time.ToDatetime(
            tzinfo=timezone.utc
        ) == scheduled_at
        handle.trigger.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_triggered_workflow_metadata_from_recent_action(self) -> None:
        handle = _mock_schedule_handle()
        scheduled_at = datetime.now(timezone.utc) + timedelta(seconds=1)
        handle.describe.side_effect = [
            MagicMock(),
            SimpleNamespace(
                info=SimpleNamespace(
                    recent_actions=[
                        SimpleNamespace(
                            schedule_time=scheduled_at,
                            actual_time=scheduled_at,
                            start_workflow_result=SimpleNamespace(
                                workflow_id="workflow-from-trigger",
                                run_id="run-from-trigger",
                                disposition="started",
                            ),
                        )
                    ]
                )
            ),
        ]
        mock_client = MagicMock()
        mock_client.get_schedule_handle = MagicMock(return_value=handle)
        mock_client.namespace = "default"
        mock_client.identity = "test-client"
        handle.id = _SCHEDULE_ID
        mock_client.workflow_service.patch_schedule = AsyncMock()

        adapter = _make_adapter(mock_client)
        result = await adapter.trigger_schedule(
            definition_id=_TEST_UUID, scheduled_at=scheduled_at
        )

        assert result == ScheduleTriggerResult(
            scheduled_at=scheduled_at,
            started_at=scheduled_at,
            workflow_id="workflow-from-trigger",
            run_id="run-from-trigger",
            disposition="started",
        )

    @pytest.mark.asyncio
    async def test_ignores_recent_action_before_manual_trigger(self) -> None:
        handle = _mock_schedule_handle()
        stale_action_time = datetime.now(timezone.utc) - timedelta(minutes=1)
        handle.describe.side_effect = [
            MagicMock(),
            SimpleNamespace(
                info=SimpleNamespace(
                    recent_actions=[
                        SimpleNamespace(
                            schedule_time=stale_action_time,
                            actual_time=stale_action_time,
                            start_workflow_result=SimpleNamespace(
                                workflow_id="previous-workflow",
                                run_id="previous-run",
                            ),
                        )
                    ]
                )
            ),
        ]
        mock_client = MagicMock()
        mock_client.get_schedule_handle = MagicMock(return_value=handle)
        mock_client.namespace = "default"
        mock_client.identity = "test-client"
        handle.id = _SCHEDULE_ID
        mock_client.workflow_service.patch_schedule = AsyncMock()

        adapter = _make_adapter(mock_client)
        result = await adapter.trigger_schedule(definition_id=_TEST_UUID)

        assert result == ScheduleTriggerResult()

class TestDeleteSchedule:
    """DOC-REQ-002: delete schedule."""

    @pytest.mark.asyncio
    async def test_calls_handle_delete(self) -> None:
        handle = _mock_schedule_handle()
        mock_client = MagicMock()
        mock_client.get_schedule_handle = MagicMock(return_value=handle)

        adapter = _make_adapter(mock_client)
        await adapter.delete_schedule(definition_id=_TEST_UUID)
        handle.delete.assert_awaited_once()

# ---------------------------------------------------------------------------
# T017: SDK error wrapping
# ---------------------------------------------------------------------------

class TestErrorWrapping:
    """DOC-REQ-007: adapter wraps SDK exceptions."""

    @pytest.mark.asyncio
    async def test_pause_not_found_wraps(self) -> None:
        handle = _mock_schedule_handle(
            describe_side_effect=Exception("Schedule not found")
        )
        mock_client = MagicMock()
        mock_client.get_schedule_handle = MagicMock(return_value=handle)

        adapter = _make_adapter(mock_client)
        with pytest.raises(ScheduleNotFoundError):
            await adapter.pause_schedule(definition_id=_TEST_UUID)

    @pytest.mark.asyncio
    async def test_trigger_operation_error_wraps(self) -> None:
        handle = _mock_schedule_handle()
        handle.id = _SCHEDULE_ID

        mock_client = MagicMock()
        mock_client.get_schedule_handle = MagicMock(return_value=handle)
        mock_client.namespace = "default"
        mock_client.identity = "test-client"
        mock_client.workflow_service.patch_schedule = AsyncMock(
            side_effect=RuntimeError("server unavailable")
        )

        adapter = _make_adapter(mock_client)
        with pytest.raises(ScheduleOperationError, match="server unavailable"):
            await adapter.trigger_schedule(definition_id=_TEST_UUID)

    @pytest.mark.asyncio
    async def test_delete_not_found_wraps(self) -> None:
        handle = _mock_schedule_handle(
            describe_side_effect=Exception("not found in namespace")
        )
        mock_client = MagicMock()
        mock_client.get_schedule_handle = MagicMock(return_value=handle)

        adapter = _make_adapter(mock_client)
        with pytest.raises(ScheduleNotFoundError):
            await adapter.delete_schedule(definition_id=_TEST_UUID)
