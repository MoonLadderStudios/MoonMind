from __future__ import annotations

from dataclasses import dataclass
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from moonmind.mcp.remediation_tool_registry import (
    RemediationToolExecutionContext,
    RemediationToolRegistry,
)
from moonmind.security import run_access
from moonmind.security.operator_admission import OperatorAdmission
from moonmind.workflows.temporal.artifacts import ArtifactAccessContext
from moonmind.workflows.temporal.remediation_tools import RemediationEvidenceToolError

pytestmark = pytest.mark.asyncio


@dataclass
class _Page:
    evidence_class: str
    status: str = "available"
    items: tuple[dict, ...] = ()
    next_cursor: int | None = None
    degraded_reason: str | None = None


class _Service:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def read_execution_and_step_details(self, **kwargs):
        self.calls.append(kwargs)
        return _Page("execution_and_steps")


async def test_registry_exposes_and_dispatches_authenticated_bounded_read() -> None:
    registry = RemediationToolRegistry()
    names = {tool.name for tool in registry.list_tools()}
    assert {
        "remediation.read_execution_steps",
        "remediation.read_checkpoint_recovery",
        "remediation.read_bridge_events",
        "remediation.read_capture_resources",
        "remediation.read_target_logs",
        "remediation.follow_target_logs",
        "remediation.read_cleanup_janitor",
        "remediation.read_branch_publication",
        "remediation.read_policy_approvals",
        "remediation.read_target_artifact",
        "remediation.execute_action",
    } <= names

    service = _Service()
    result = await registry.call_tool(
        tool="remediation.read_execution_steps",
        arguments={
            "remediationWorkflowId": "remediation-1",
            "limit": 7,
            "includeContent": True,
            "maxContentBytes": 1024,
        },
        context=RemediationToolExecutionContext(
            service=service,  # type: ignore[arg-type]
            principal="user:owner",
            access=ArtifactAccessContext.for_execution(
                "remediation-1", principal="user:owner"
            ),
        ),
    )

    assert result["evidence_class"] == "execution_and_steps"
    assert service.calls == [
        {
            "remediation_workflow_id": "remediation-1",
            "cursor": 0,
            "limit": 7,
            "include_content": True,
            "max_content_bytes": 1024,
            "principal": "user:owner",
            "access": ArtifactAccessContext.for_execution(
                "remediation-1", principal="user:owner"
            ),
        }
    ]


async def test_remediation_tools_reach_only_the_callers_own_remediation(monkeypatch):
    alice, bob, administrator = (str(uuid4()) for _ in range(3))
    recorded = AsyncMock()
    monkeypatch.setattr(run_access, "run_owner_id", AsyncMock(return_value=alice))
    monkeypatch.setattr(run_access, "record_administrator_read", recorded)
    registry = RemediationToolRegistry()

    async def call(owner_id, tool, **arguments):
        service = _Service()
        admission = OperatorAdmission(
            via="loopback", owner_id=owner_id, is_admin=owner_id == administrator
        )
        await registry.call_tool(
            tool=tool,
            arguments={"remediationWorkflowId": "remediation-1", **arguments},
            context=RemediationToolExecutionContext(
                service=service,  # type: ignore[arg-type]
                principal=owner_id,
                access=ArtifactAccessContext.for_operator(admission),
            ),
        )
        return service.calls

    read = "remediation.read_execution_steps"
    assert await call(alice, read)
    recorded.assert_not_awaited()
    assert await call(administrator, read)
    recorded.assert_awaited_once()

    act = {"actionKind": "workflow.force_terminate", "idempotencyKey": "act-1"}
    for owner_id, tool, arguments in (
        (bob, read, {}),
        (bob, "remediation.execute_action", act),
        (administrator, "remediation.execute_action", act),
    ):
        with pytest.raises(
            RemediationEvidenceToolError, match="No remediation link found"
        ):
            await call(owner_id, tool, **arguments)
