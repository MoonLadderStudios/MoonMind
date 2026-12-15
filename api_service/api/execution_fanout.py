"""Authenticate workflow-scoped execution fan-out requests."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException, status

from api_service.auth_providers import instance_operator_principal
from moonmind.config.settings import settings
from moonmind.security.acting_owner import act_for, act_for_run
from moonmind.security.execution_fanout_capabilities import (
    ExecutionFanoutCapability,
    ExecutionFanoutCapabilityError,
    verify_execution_fanout_capability,
)
from moonmind.security.resource_owner import OPERATOR_OWNER_ID
from moonmind.workflows.executions.runtime_inheritance import (
    SCOPE_CREATE_CHILD,
    SCOPE_INHERIT_RUNTIME,
    ExecutionPrincipal,
)

EXECUTION_FANOUT_HEADER = "X-MoonMind-Execution-Fanout"
EXECUTION_FANOUT_VERSION = "v1"


@dataclass(frozen=True, slots=True)
class ExecutionRequestAuthority:
    """Resolved user and optional workflow-scoped fan-out authority."""

    user: Any
    principal: ExecutionPrincipal | None = None
    capability: ExecutionFanoutCapability | None = None


def _bearer_token(authorization: str | None) -> str:
    scheme, separator, token = str(authorization or "").strip().partition(" ")
    if not separator or scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "execution_fanout_capability_required",
                "message": "A workflow-scoped execution fan-out bearer is required.",
            },
        )
    return token.strip()


def resolve_execution_fanout_capability(
    *,
    marker: str | None,
    authorization: str | None,
) -> ExecutionFanoutCapability | None:
    """Verify fan-out headers, or return ``None`` for an ordinary user call."""

    normalized_marker = str(marker or "").strip()
    if not normalized_marker:
        return None
    if normalized_marker != EXECUTION_FANOUT_VERSION:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "unsupported_execution_fanout_capability",
                "message": "The requested execution fan-out format is not recognized.",
            },
        )
    try:
        return verify_execution_fanout_capability(
            _bearer_token(authorization),
            secret=str(settings.security.JWT_SECRET_KEY or ""),
        )
    except ExecutionFanoutCapabilityError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "invalid_execution_fanout_capability",
                "message": str(exc),
            },
        ) from exc


def _owner_type(record: Any) -> str:
    raw = getattr(record, "owner_type", None)
    value = getattr(raw, "value", raw)
    return str(value or "").strip().lower()


class BatchResolverAdmission(SimpleNamespace):
    """Machine owner for a verified, repository-pinned resolver submission."""


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _admit_batch_resolver_child(
    parent: Any, request: Mapping[str, Any], capability: ExecutionFanoutCapability
) -> bool:
    parameters = _as_mapping(getattr(parent, "parameters", None))
    if parameters.get("executionPrincipal") or parameters.get("parentWorkflowId"):
        return False
    workflow = _as_mapping(parameters.get("workflow"))
    steps = workflow.get("steps")
    if not isinstance(steps, list) or len(steps) != 1:
        return False
    step = _as_mapping(steps[0])
    if _as_mapping(step.get("skill")).get("name") != "batch-pr-resolver":
        return False
    # Hosted agents can carry a physical step execution ID instead of the logical
    # ID. The signed capability already binds to the parent and its sole step.
    if not capability.step_id:
        return False

    payload = _as_mapping(request.get("payload"))
    task = _as_mapping(payload.get("task"))
    inputs = _as_mapping(task.get("inputs"))
    parent_target = _as_mapping(parameters.get("repository"))
    child_target = _as_mapping(payload.get("repository"))
    parent_repo = _as_mapping(parent_target.get("repository")).get("name")
    child_repo = _as_mapping(child_target.get("repository")).get("name")
    parent_connection = parent_target.get("connectionRef")
    input_repo = inputs.get("repository")
    capabilities = payload.get("requiredCapabilities", [])
    if (
        request.get("type") != "task"
        or set(payload) - {
            "repository", "runtimeInheritance", "parentWorkflowId", "idempotencyKey",
            "requiredCapabilities", "task", "targetRuntime",
        }
        or set(task) - {"title", "instructions", "taskTemplate", "inputs", "runtime"}
        or _as_mapping(task.get("taskTemplate")) != {"slug": "pr-review-resolve"}
        or not isinstance(capabilities, list)
        or any(cap not in ("git", "gh") for cap in capabilities)
        or parent_target.get("provider") != "git"
        or child_target.get("provider") != "git"
        or not isinstance(parent_connection, str)
        or not parent_connection.strip()
        or parent_connection != child_target.get("connectionRef")
        or not isinstance(parent_repo, str)
        or not parent_repo.strip()
        or not isinstance(child_repo, str)
        or not isinstance(input_repo, str)
        or child_repo.casefold() != parent_repo.casefold()
        or input_repo.casefold() != parent_repo.casefold()
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "execution_fanout_repository_scope_denied",
                "message": (
                    "The batch resolver child must use the existing-PR preset, "
                    "repository and connection selected by its parent."
                ),
            },
        )
    return True


def scoped_batch_repository_principal(user: Any) -> str | None:
    # This is an internal, checked submission identity, not an operator login.
    return instance_operator_principal() if isinstance(user, BatchResolverAdmission) else None


async def resolve_execution_request_authority(
    *,
    user: Any | None,
    service: Any,
    capability: ExecutionFanoutCapability | None,
    create_request: Mapping[str, Any] | None = None,
) -> ExecutionRequestAuthority:
    """Bind a verified capability to its authoritative parent owner."""

    if capability is None:
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "code": "authentication_required",
                    "message": "Authentication is required.",
                },
            )
        return ExecutionRequestAuthority(user=user)

    try:
        parent = await service.describe_execution(capability.parent_workflow_id)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "execution_fanout_parent_unavailable",
                "message": "The capability parent execution is unavailable.",
            },
        ) from exc
    owner_id = getattr(parent, "owner_id", None)
    parent_owner_type = _owner_type(parent)
    # Single-user (#4351): fan-out children inherit the parent's
    # authoritative owner, whether a retained human (user) owner or the
    # instance (system) default for new executions. Other owner types stay
    # unsupported so a capability can never mint an unrelated owner.
    if parent_owner_type == "system":
        owner_id = str(owner_id or "").strip() or "system"
        act_for(OPERATOR_OWNER_ID)
    elif parent_owner_type != "user" or not str(owner_id or "").strip():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "execution_fanout_parent_unsupported",
                "message": "The capability parent has no supported execution owner.",
            },
        )
    else:
        # The child's credentials are the parent owner's, never the operator's.
        act_for_run(capability.parent_workflow_id)
    admission_type = (
        BatchResolverAdmission
        if parent_owner_type == "system"
        and owner_id == "system"
        and create_request is not None
        and _admit_batch_resolver_child(parent, create_request, capability)
        else SimpleNamespace
    )
    scoped_user = admission_type(
        id=owner_id,
        email=None,
        is_active=True,
        is_superuser=False,
        roles=[],
        owner_type=parent_owner_type,
    )
    principal = ExecutionPrincipal(
        workflow_id=capability.parent_workflow_id,
        agent_run_id=capability.agent_run_id,
        scopes=frozenset({SCOPE_CREATE_CHILD, SCOPE_INHERIT_RUNTIME}),
    )
    return ExecutionRequestAuthority(
        user=scoped_user,
        principal=principal,
        capability=capability,
    )


async def enforce_fanout_child_visibility(
    *,
    service: Any,
    workflow_id: str,
    authority: ExecutionRequestAuthority,
) -> None:
    """Hide executions that are not children created by this capability parent."""

    capability = authority.capability
    if capability is None:
        return
    try:
        record = await service.describe_execution(workflow_id)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "execution_not_found",
                "message": f"Workflow execution {workflow_id} was not found",
            },
        ) from exc
    parameters = dict(getattr(record, "parameters", None) or {})
    parent_workflow_id = str(parameters.get("parentWorkflowId") or "").strip()
    record_owner_id = str(getattr(record, "owner_id", None) or "").strip()
    if parent_workflow_id != capability.parent_workflow_id or record_owner_id != str(
        authority.user.id
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "execution_not_found",
                "message": f"Workflow execution {workflow_id} was not found",
            },
        )


__all__ = [
    "EXECUTION_FANOUT_HEADER",
    "EXECUTION_FANOUT_VERSION",
    "ExecutionRequestAuthority",
    "enforce_fanout_child_visibility",
    "resolve_execution_fanout_capability",
    "resolve_execution_request_authority",
]
