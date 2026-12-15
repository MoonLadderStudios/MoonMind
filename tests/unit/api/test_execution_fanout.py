from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from api_service.api.execution_fanout import (
    enforce_fanout_child_visibility,
    resolve_execution_fanout_capability,
    resolve_execution_request_authority,
)
from moonmind.config.settings import settings
from moonmind.security.acting_owner import current_owner_id
from moonmind.security.execution_fanout_capabilities import (
    mint_execution_fanout_capability,
)
from moonmind.security.resource_owner import OPERATOR_OWNER_ID
from moonmind.workflows.executions.runtime_inheritance import (
    SCOPE_CREATE_CHILD,
    SCOPE_INHERIT_RUNTIME,
)

PERSON = "a11ce000-0000-4000-8000-000000000001"


class _Service:
    def __init__(self, records: dict[str, Any]) -> None:
        self.records = records

    async def describe_execution(self, workflow_id: str, **_kwargs: Any) -> Any:
        if workflow_id not in self.records:
            raise LookupError(workflow_id)
        return self.records[workflow_id]


def _token() -> str:
    return mint_execution_fanout_capability(
        secret=str(settings.security.JWT_SECRET_KEY),
        parent_workflow_id="mm:parent",
        agent_run_id="agent-run-1",
        step_id="step-1",
        session_id="session-1",
        runtime_id="codex_cli",
        source_kind="omnigent",
        lifetime_seconds=60,
    )


@pytest.mark.asyncio
async def test_fanout_authority_uses_parent_owner_and_scoped_principal() -> None:
    parent = SimpleNamespace(owner_id="user-1", owner_type="user")
    capability = resolve_execution_fanout_capability(
        marker="v1", authorization=f"Bearer {_token()}"
    )

    authority = await resolve_execution_request_authority(
        user=None,
        service=_Service({"mm:parent": parent}),
        capability=capability,
    )

    assert authority.user.id == "user-1"
    assert authority.user.is_superuser is False
    assert authority.principal is not None
    assert authority.principal.workflow_id == "mm:parent"
    assert authority.principal.agent_run_id == "agent-run-1"
    assert authority.principal.scopes == frozenset(
        {SCOPE_CREATE_CHILD, SCOPE_INHERIT_RUNTIME}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner_type", "expected"),
    [("system", OPERATOR_OWNER_ID), ("user", PERSON)],
)
async def test_fanout_resolves_credentials_as_the_parents_owner(
    monkeypatch, owner_type, expected
) -> None:
    lookup = AsyncMock(return_value=PERSON)
    monkeypatch.setattr("moonmind.security.acting_owner.workflow_owner_id", lookup)
    capability = resolve_execution_fanout_capability(
        marker="v1", authorization=f"Bearer {_token()}"
    )

    await resolve_execution_request_authority(
        user=None,
        service=_Service(
            {"mm:parent": SimpleNamespace(owner_id=PERSON, owner_type=owner_type)}
        ),
        capability=capability,
    )

    assert await current_owner_id() == expected


@pytest.mark.asyncio
async def test_fanout_describe_hides_non_child_execution() -> None:
    parent = SimpleNamespace(owner_id="user-1", owner_type="user")
    unrelated = SimpleNamespace(
        owner_id="user-1",
        owner_type="user",
        parameters={"parentWorkflowId": "mm:someone-else"},
    )
    capability = resolve_execution_fanout_capability(
        marker="v1", authorization=f"Bearer {_token()}"
    )
    service = _Service({"mm:parent": parent, "mm:unrelated": unrelated})
    authority = await resolve_execution_request_authority(
        user=None,
        service=service,
        capability=capability,
    )

    with pytest.raises(HTTPException) as exc:
        await enforce_fanout_child_visibility(
            service=service,
            workflow_id="mm:unrelated",
            authority=authority,
        )

    assert exc.value.status_code == 404


def test_fanout_marker_requires_execution_scoped_bearer() -> None:
    with pytest.raises(HTTPException) as exc:
        resolve_execution_fanout_capability(
            marker="v1", authorization="Bearer not-a-capability"
        )

    assert exc.value.status_code == 401
    assert exc.value.detail["code"] == "invalid_execution_fanout_capability"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [None, "connection", "repository", "template", "steps"])
async def test_instance_batch_resolver_child_uses_only_the_frozen_repository(change):
    from api_service.api.routers.executions import _execution_principal
    from api_service.auth_providers import instance_operator_principal

    target = {
        "provider": "git",
        "connectionRef": "moonmind",
        "repository": {"name": "MoonLadderStudios/MoonMind"},
        "branch": {"name": "main"},
    }
    parent = SimpleNamespace(
        owner_id="system",
        owner_type="system",
        parameters={
            "repository": target,
            "workflow": {"steps": [{"id": "step-1", "skill": {"name": "batch-pr-resolver"}}]},
        },
    )
    request = {
        "type": "task",
        "payload": {
            "repository": {**target, "branch": {"name": "fix/pr"}},
            "runtimeInheritance": "caller",
            "idempotencyKey": "batch/pr1",
            "requiredCapabilities": ["gh"],
            "task": {
                "title": "fix/pr",
                "taskTemplate": {"slug": "pr-review-resolve"},
                "inputs": {"repository": "MoonLadderStudios/MoonMind", "pull_request": "1"},
            },
        },
    }
    if change == "connection":
        request["payload"]["repository"]["connectionRef"] = "different"
    elif change == "repository":
        request["payload"]["repository"]["repository"] = {"name": "other/repo"}
    elif change == "template":
        request["payload"]["task"]["taskTemplate"]["slug"] = "arbitrary"
    elif change == "steps":
        request["payload"]["task"]["steps"] = [{"instructions": "arbitrary"}]
    kwargs = dict(
        user=None,
        service=_Service({"mm:parent": parent}),
        capability=resolve_execution_fanout_capability(
            marker="v1", authorization=f"Bearer {_token()}"
        ),
        create_request=request,
    )
    if change is not None:
        with pytest.raises(HTTPException) as denied:
            await resolve_execution_request_authority(**kwargs)
        assert denied.value.status_code == 403
        return
    authority = await resolve_execution_request_authority(**kwargs)
    assert authority.user.id == "system"
    assert not authority.user.is_superuser
    assert _execution_principal(authority.user) == instance_operator_principal()
    assert authority.principal.workflow_id == "mm:parent"
