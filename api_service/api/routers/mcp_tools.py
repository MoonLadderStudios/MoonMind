"""MCP Streamable HTTP and helper tool endpoints."""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from api_service.api.routers.container_jobs import (
    container_job_owner,
    container_jobs_ready,
)
from api_service.auth_providers import get_instance_access
from api_service.db.base import async_session_maker, get_async_session
from api_service.db.models import TemporalExecutionCanonicalRecord
from api_service.services.container_jobs import ContainerJobService
from api_service.services.remediation_actions import build_remediation_action_executor
from api_service.services.remediation_evidence import ManagedRunRemediationLogAdapter
from api_service.temporal_client import get_temporal_client_adapter
from moonmind.workflows.temporal.artifacts import ArtifactTransactionOwnership
from moonmind.config.settings import settings
from moonmind.integrations.jira.errors import JiraToolError
from moonmind.integrations.jira.tool import JiraToolService
from moonmind.mcp.container_job_tool_registry import (
    ContainerJobToolContext,
    ContainerJobToolRegistry,
    classify_container_job_error,
)
from moonmind.mcp.executable_tool_registry import ExecutableToolDiscoveryRegistry
from moonmind.mcp.jira_tool_registry import JiraToolExecutionContext, JiraToolRegistry
from moonmind.mcp.remediation_tool_registry import (
    RemediationToolExecutionContext,
    RemediationToolRegistry,
)
from moonmind.mcp.skills_on_demand_registry import (
    SkillsOnDemandToolExecutionContext,
    SkillsOnDemandToolRegistry,
)
from api_service.services.review_sets import ReviewSubmissionDenied, submit_review_set
from moonmind.workflows.review_sets import ReviewSetInput, ReviewSubmissionError
from pydantic import ValidationError
from moonmind.mcp.tool_registry import (
    ToolMetadata,
    ToolArgumentsValidationError,
    ToolCallRequest,
    ToolCallResponse,
    ToolListResponse,
    ToolNotFoundError,
)
from moonmind.schemas.container_job_models import (
    ContainerJobSubmitRequest,
    OwnerIdentity,
)
from moonmind.security.container_job_capabilities import (
    ContainerJobCapabilityError,
    ContainerJobSessionCapability,
    container_job_matches_capability,
    verify_container_job_session_capability,
)
from moonmind.security.deployment_auth import public_base_url_is_loopback
from moonmind.security.mcp_tool_capabilities import (
    McpToolCapability,
    McpToolCapabilityError,
    verify_mcp_tool_capability,
)
from moonmind.security.operator_admission import (
    OperatorAdmission,
    OperatorAdmissionError,
    validate_browser_host_and_origin,
)
from moonmind.statuses.workflow import TERMINAL_WORKFLOW_STATES
from moonmind.workflows import get_temporal_artifact_service
from moonmind.workflows.temporal.artifacts import ArtifactAccessContext
from moonmind.workflows.temporal.client import TemporalClientAdapter
from moonmind.workflows.temporal.remediation_tools import RemediationEvidenceToolService

logger = logging.getLogger(__name__)

MCP_TOOLS_HEADER = "X-MoonMind-Mcp-Tools"
MCP_TOOLS_VERSION = "v1"
McpCaller = OperatorAdmission | McpToolCapability


def _validate_mcp_post_request(request: Request) -> None:
    """Keep all MCP invocation transports behind one browser boundary."""
    if request.method != "POST":
        return
    base_url = os.environ.get("MOONMIND_PUBLIC_BASE_URL", "").strip()
    request_base_url = str(request.base_url)
    browser_origin = request.headers.get("origin") or request.headers.get("referer")
    trusted_ingress = os.environ.get("MOONMIND_TRUSTED_INGRESS", "").lower() in (
        "1",
        "true",
        "yes",
    )
    if browser_origin:
        try:
            validate_browser_host_and_origin(
                method=request.method,
                host_header=request.headers.get("host"),
                origin=request.headers.get("origin"),
                referer=request.headers.get("referer"),
                base_url=base_url or request_base_url,
            )
            # A same-origin request is not proof of a trusted browser host: DNS
            # rebinding preserves the attacker's matching Host and Origin. The
            # default disabled deployment is loopback-only; its browser authority
            # must be loopback too. Approved ingress retains its existing contract,
            # and origin-less machine clients can still address Compose's API DNS.
            if (
                not base_url
                and not trusted_ingress
                and not public_base_url_is_loopback(request_base_url)
            ):
                raise OperatorAdmissionError(
                    "host_forbidden", "Local browser requests require a loopback Host."
                )
        except OperatorAdmissionError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code}
            ) from exc
    # request.json() does not enforce a media type. Reject browser-simple
    # bodies before parsing so CORS cannot be bypassed to invoke local tools.
    content_type = request.headers.get("content-type", "").split(";", 1)[0]
    if content_type.strip().lower() != "application/json":
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail={"code": "mcp_json_content_type_required"},
        )


router = APIRouter(
    prefix="/mcp",
    tags=["mcp-tools"],
    dependencies=[Depends(_validate_mcp_post_request)],
)
MCP_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_MCP_PROTOCOL_VERSIONS = {MCP_PROTOCOL_VERSION, "2025-06-18"}
MCP_SERVER_INFO = {"name": "moonmind", "version": "0.1.0"}

_execution_tool_registry = ExecutableToolDiscoveryRegistry()
_container_job_registry = ContainerJobToolRegistry()
_skills_on_demand_registry = SkillsOnDemandToolRegistry(
    expose_commands=settings.workflow.skills_on_demand_enabled
)
_remediation_registry = RemediationToolRegistry()
_jira_registry: JiraToolRegistry | None = None
_jira_service: JiraToolService | None = None

if settings.atlassian.jira.jira_tool_enabled:
    _jira_service = JiraToolService(atlassian_settings=settings.atlassian)
    _jira_registry = JiraToolRegistry(
        enabled_actions=_jira_service.discoverable_actions()
    )

def _to_http_exception(exc: Exception) -> HTTPException:
    if isinstance(exc, ToolNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "tool_not_found", "message": str(exc)},
        )
    if isinstance(exc, ToolArgumentsValidationError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "invalid_tool_arguments", "message": str(exc)},
        )
    if isinstance(exc, JiraToolError):
        return HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail={
            "code": "mcp_tool_internal_error",
            "message": "An unexpected MCP tool error occurred.",
        },
    )


def _machine_denied(code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"code": code, "message": message},
    )


async def _verify_mcp_tool_capability(
    request: Request, session: AsyncSession
) -> McpToolCapability:
    if request.headers.get(MCP_TOOLS_HEADER, "").strip() != MCP_TOOLS_VERSION:
        raise _machine_denied(
            "unsupported_mcp_tool_capability",
            "The requested MCP tool capability format is not recognized.",
        )
    scheme, _, token = request.headers.get("authorization", "").strip().partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise _machine_denied(
            "mcp_tool_capability_required", "A scoped MCP tool bearer is required."
        )
    try:
        capability = verify_mcp_tool_capability(
            token.strip(), secret=str(settings.security.JWT_SECRET_KEY or "")
        )
    except McpToolCapabilityError as exc:
        raise _machine_denied("invalid_mcp_tool_capability", str(exc)) from exc
    # Revocation follows the bound workflow: a finished or unknown execution
    # cannot keep using its runtime's tool authority until expiry.
    try:
        record = await session.get(
            TemporalExecutionCanonicalRecord, capability.workflow_id
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="unavailable"
        ) from exc
    if record is None or record.state in TERMINAL_WORKFLOW_STATES:
        raise _machine_denied(
            "stale_mcp_tool_capability",
            "The capability's workflow is no longer active.",
        )
    return capability


async def get_mcp_caller(
    request: Request,
    session: AsyncSession = Depends(get_async_session),
) -> McpCaller:
    """Admit the operator, or a managed runtime by its scoped capability.

    A presented machine marker is verified on its own and never falls back to
    operator admission; the operator path rejects presented machine
    credentials. Neither path resolves or synthesizes a person.
    """
    if MCP_TOOLS_HEADER.lower() in request.headers:
        return await _verify_mcp_tool_capability(request, session)
    return await get_instance_access(request, session)


def _caller_principal(caller: OperatorAdmission) -> str:
    return container_job_owner(caller).principal_id


def _visible_tools(tools: list[Any], caller: McpCaller) -> list[Any]:
    if isinstance(caller, McpToolCapability):
        return [tool for tool in tools if caller.allows_tool(tool.name)]
    return [tool for tool in tools if tool.name != "review.submit"]


def _list_container_job_tools() -> list[Any]:
    if not container_jobs_ready():
        return []
    return _container_job_registry.list_tools()


def _list_registered_tools() -> list[Any]:
    tools = (
        _execution_tool_registry.list_tools()
        + _skills_on_demand_registry.list_tools()
        + _remediation_registry.list_tools()
        + _list_container_job_tools()
    )
    if _jira_registry is not None:
        tools = tools + _jira_registry.list_tools()
    return tools + [ToolMetadata(
        name="review.submit", description="Submit one ordered requested review set from your workspace.",
        input_schema=ReviewSetInput.model_json_schema(by_alias=True),
    )]


def _list_streamable_callable_tools() -> list[Any]:
    tools = (
        _skills_on_demand_registry.list_tools()
        + _remediation_registry.list_tools()
        + _list_container_job_tools()
    )
    if _jira_registry is not None:
        tools = tools + _jira_registry.list_tools()
    return tools + [ToolMetadata(
        name="review.submit", description="Submit one ordered requested review set from your workspace.",
        input_schema=ReviewSetInput.model_json_schema(by_alias=True),
    )]


async def _dispatch_container_job_tool(
    payload: ToolCallRequest,
    owner: OwnerIdentity,
    session: AsyncSession,
    *,
    temporal: TemporalClientAdapter,
    capability: ContainerJobSessionCapability | None = None,
    operator: OperatorAdmission | None = None,
) -> Any:
    if not container_jobs_ready():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "backend_unavailable",
                "message": "The container-job service is not enabled on this deployment.",
            },
        )
    context = ContainerJobToolContext(
        service=ContainerJobService(
            session,
            artifacts=get_temporal_artifact_service(
                session, transaction_ownership=ArtifactTransactionOwnership.CALLER
            ),
            capability=capability,
            operator=operator,
            temporal=temporal,
        ),
        owner=owner,
        transport="mcp",
    )
    try:
        return await _container_job_registry.call_tool(
            tool=payload.tool, arguments=payload.arguments, context=context
        )
    except ToolNotFoundError:
        raise
    except Exception as exc:  # noqa: BLE001 - normalized to a stable MCP error
        normalized = classify_container_job_error(exc)
        raise HTTPException(
            status_code=normalized.http_status,
            detail={"code": normalized.code, "message": normalized.message},
        ) from exc


async def _dispatch_tool_call(
    payload: ToolCallRequest,
    caller: McpCaller,
    session: AsyncSession | None = None,
    *,
    temporal: TemporalClientAdapter,
) -> Any:
    if isinstance(caller, McpToolCapability):
        if not caller.allows_tool(payload.tool):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "mcp_tool_capability_scope_mismatch",
                    "message": "The tool is outside the capability's purpose.",
                },
            )
    elif _container_job_registry.has_tool(payload.tool):
        if session is None:  # pragma: no cover - transport always provides a session
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "backend_unavailable",
                    "message": "The container-job service requires a database session.",
                },
            )
        return await _dispatch_container_job_tool(
            payload,
            container_job_owner(caller),
            session,
            temporal=temporal,
            operator=caller,
        )
    if payload.tool == "review.submit":
        if not isinstance(caller, McpToolCapability):
            raise HTTPException(status_code=403, detail="scoped review capability required")
        if session is None:
            raise HTTPException(status_code=503, detail="review submission unavailable")
        try:
            return await submit_review_set(session, caller, ReviewSetInput.model_validate(payload.arguments))
        except ReviewSubmissionDenied as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValidationError as exc:
            raise ToolArgumentsValidationError(payload.tool, "invalid review set arguments") from exc
        except ReviewSubmissionError as exc:
            raise ToolArgumentsValidationError(payload.tool, str(exc)) from exc
    if _execution_tool_registry.has_tool(payload.tool):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "execution_tool_requires_task_submission",
                "message": (
                    f"Tool '{payload.tool}' is a Temporal executable tool. "
                    "Submit it as a task or plan step instead of calling "
                    "/mcp/tools/call directly."
                ),
            },
        )
    if payload.tool.startswith("jira.") and _jira_registry is not None:
        if _jira_service is None:  # pragma: no cover
            raise ToolNotFoundError(payload.tool)
        jira_context = JiraToolExecutionContext(service=_jira_service)
        return await _jira_registry.call_tool(
            tool=payload.tool,
            arguments=payload.arguments,
            context=jira_context,
        )
    if payload.tool.startswith("moonmind.skills."):
        artifact_service = (
            get_temporal_artifact_service(session)
            if session is not None and settings.workflow.skills_on_demand_enabled
            else None
        )
        skills_context = SkillsOnDemandToolExecutionContext(
            enabled=settings.workflow.skills_on_demand_enabled,
            workspace_root=settings.workflow.repo_root,
            artifact_access=(
                ArtifactAccessContext.for_execution(
                    caller.workflow_id, principal="system"
                )
                if isinstance(caller, McpToolCapability)
                else ArtifactAccessContext.for_operator(caller)
            ),
            artifact_service=artifact_service,
            async_session_maker=async_session_maker,
            skills_cache_root=settings.workflow.skills_cache_root,
            skills_workspace_root=settings.workflow.skills_workspace_root,
            allow_repo_skills=bool(
                getattr(settings.workflow, "allow_repo_skills", False)
            ),
            allow_local_skills=bool(
                getattr(settings.workflow, "allow_local_skills", False)
            ),
        )
        return await _skills_on_demand_registry.call_tool(
            tool=payload.tool,
            arguments=payload.arguments,
            context=skills_context,
        )
    if payload.tool.startswith("remediation."):
        if session is None:  # pragma: no cover - HTTP transport always supplies it
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": "backend_unavailable"},
            )
        log_adapter = ManagedRunRemediationLogAdapter()
        context = RemediationToolExecutionContext(
            service=RemediationEvidenceToolService(
                session=session,
                artifact_service=get_temporal_artifact_service(
                    session, transaction_ownership=ArtifactTransactionOwnership.CALLER
                ),
                log_reader=log_adapter,
                live_follower=log_adapter,
                action_executor=build_remediation_action_executor(
                    client=temporal, session=session
                ),
            ),
            principal=_caller_principal(caller),
            access=(
                ArtifactAccessContext.for_execution(
                    caller.workflow_id, principal="service:remediation-tools"
                )
                if isinstance(caller, McpToolCapability)
                else ArtifactAccessContext.for_operator(caller)
            ),
        )
        return await _remediation_registry.call_tool(
            tool=payload.tool,
            arguments=payload.arguments,
            context=context,
        )

    raise ToolNotFoundError(payload.tool)


def _json_rpc_result(request_id: str | int, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _json_rpc_error(
    request_id: str | int | None,
    *,
    code: int,
    message: str,
    data: Any | None = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def _validate_streamable_accept_header(request: Request) -> None:
    accept = request.headers.get("accept", "")
    accepted_types = [
        value.split(";", maxsplit=1)[0].strip()
        for value in accept.split(",")
        if value.strip()
    ]
    if accepted_types and not any(
        value in {"application/json", "*/*"} or value.endswith("/*")
        for value in accepted_types
    ):
        raise HTTPException(
            status_code=status.HTTP_406_NOT_ACCEPTABLE,
            detail={
                "code": "mcp_accept_header_required",
                "message": (
                    "MCP Streamable HTTP clients must send an Accept header "
                    "that allows application/json."
                ),
            },
        )


def _validate_protocol_version_header(request: Request) -> None:
    version = request.headers.get("MCP-Protocol-Version")
    if version and version not in SUPPORTED_MCP_PROTOCOL_VERSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "unsupported_mcp_protocol_version",
                "message": f"Unsupported MCP protocol version: {version}",
            },
        )


def _is_json_rpc_notification(message: Any) -> bool:
    return (
        isinstance(message, dict)
        and message.get("jsonrpc") == "2.0"
        and ("id" not in message or message.get("id") is None)
        and isinstance(message.get("method"), str)
    )


def _is_json_rpc_response(message: Any) -> bool:
    return (
        isinstance(message, dict)
        and message.get("jsonrpc") == "2.0"
        and "method" not in message
        and "id" in message
        and ("result" in message or "error" in message)
    )


def _tool_result_payload(result: Any) -> dict[str, Any]:
    if isinstance(result, str):
        text = result
        structured_content: Any = result
    else:
        text = json.dumps(result, sort_keys=True, default=str)
        structured_content = result if isinstance(result, dict) else {"result": result}
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": structured_content,
        "isError": False,
    }


def _tool_error_payload(detail: Any) -> dict[str, Any]:
    if isinstance(detail, dict):
        text = str(detail.get("message") or detail.get("code") or detail)
        structured_content = detail
    else:
        text = str(detail)
        structured_content = {"message": text}
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": structured_content,
        "isError": True,
    }


async def _handle_json_rpc_request(
    message: Any,
    caller: McpCaller,
    session: AsyncSession | None = None,
    *,
    temporal: TemporalClientAdapter,
) -> dict[str, Any] | None:
    if _is_json_rpc_notification(message) or _is_json_rpc_response(message):
        return None
    if not isinstance(message, dict):
        return _json_rpc_error(
            None, code=-32600, message="Invalid JSON-RPC request payload."
        )
    request_id = message.get("id")
    method = message.get("method")
    if message.get("jsonrpc") != "2.0" or request_id is None or not isinstance(
        method, str
    ):
        return _json_rpc_error(
            request_id if isinstance(request_id, (str, int)) else None,
            code=-32600,
            message="Invalid JSON-RPC request.",
        )
    if not isinstance(request_id, (str, int)):
        return _json_rpc_error(
            None,
            code=-32600,
            message="JSON-RPC request id must be a string or integer.",
        )
    params = message.get("params") or {}
    if params is not None and not isinstance(params, dict):
        return _json_rpc_error(
            request_id, code=-32602, message="JSON-RPC params must be an object."
        )

    try:
        if method == "initialize":
            requested_version = str(params.get("protocolVersion") or "")
            protocol_version = (
                requested_version
                if requested_version in SUPPORTED_MCP_PROTOCOL_VERSIONS
                else MCP_PROTOCOL_VERSION
            )
            return _json_rpc_result(
                request_id,
                {
                    "protocolVersion": protocol_version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": MCP_SERVER_INFO,
                    "instructions": (
                        "MoonMind MCP exposes trusted tools through the "
                        "Streamable HTTP transport. Use tools/list and tools/call."
                    ),
                },
            )
        if method == "ping":
            return _json_rpc_result(request_id, {})
        if method == "tools/list":
            tools = [
                tool.model_dump(by_alias=True)
                for tool in _visible_tools(_list_streamable_callable_tools(), caller)
            ]
            return _json_rpc_result(request_id, {"tools": tools})
        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return _json_rpc_error(
                    request_id,
                    code=-32602,
                    message="tools/call requires params.name.",
                )
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                return _json_rpc_error(
                    request_id,
                    code=-32602,
                    message="tools/call params.arguments must be an object.",
                )
            result = await _dispatch_tool_call(
                ToolCallRequest(tool=tool_name, arguments=arguments),
                caller,
                session,
                temporal=temporal,
            )
            return _json_rpc_result(request_id, _tool_result_payload(result))
    except HTTPException as exc:
        if method == "tools/call":
            return _json_rpc_result(request_id, _tool_error_payload(exc.detail))
        return _json_rpc_error(
            request_id,
            code=-32000,
            message="MCP tool request failed.",
            data=exc.detail,
        )
    except (ToolNotFoundError, ToolArgumentsValidationError) as exc:
        if method == "tools/call":
            return _json_rpc_result(request_id, _tool_error_payload(str(exc)))
        return _json_rpc_error(request_id, code=-32602, message=str(exc))
    except JiraToolError as exc:
        mapped = _to_http_exception(exc)
        if method == "tools/call":
            return _json_rpc_result(request_id, _tool_error_payload(mapped.detail))
        return _json_rpc_error(
            request_id,
            code=-32000,
            message="MCP tool request failed.",
            data=mapped.detail,
        )
    except Exception:
        logger.exception("mcp_streamable_http_request_failed method=%s", method)
        return _json_rpc_error(
            request_id,
            code=-32603,
            message="An unexpected MCP request error occurred.",
        )

    return _json_rpc_error(
        request_id, code=-32601, message=f"Unsupported MCP method: {method}"
    )


@router.post("")
async def handle_streamable_http_post(
    request: Request,
    caller: McpCaller = Depends(get_mcp_caller),
    session: AsyncSession = Depends(get_async_session),
    temporal: TemporalClientAdapter = Depends(get_temporal_client_adapter),
) -> Response:
    """Handle MCP Streamable HTTP JSON-RPC messages at the single MCP endpoint."""

    _validate_streamable_accept_header(request)
    _validate_protocol_version_header(request)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(
            _json_rpc_error(None, code=-32700, message="Parse error."),
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if isinstance(payload, list):
        if not payload:
            return JSONResponse(
                _json_rpc_error(None, code=-32600, message="Empty JSON-RPC batch."),
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        has_batched_initialize = any(
            isinstance(message, dict) and message.get("method") == "initialize"
            for message in payload
        )
        if has_batched_initialize:
            return JSONResponse(
                _json_rpc_error(
                    None,
                    code=-32600,
                    message="MCP initialize requests must not be batched.",
                ),
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        responses = [
            response
            for response in [
                await _handle_json_rpc_request(
                    message, caller, session, temporal=temporal
                )
                for message in payload
            ]
            if response is not None
        ]
        if not responses:
            return Response(status_code=status.HTTP_202_ACCEPTED)
        return JSONResponse(responses)

    response = await _handle_json_rpc_request(
        payload, caller, session, temporal=temporal
    )
    if response is None:
        return Response(status_code=status.HTTP_202_ACCEPTED)
    return JSONResponse(response)


@router.get("")
async def handle_streamable_http_get(request: Request) -> Response:
    """Return 405 because MoonMind does not emit server-initiated SSE messages."""

    accept = request.headers.get("accept", "")
    if "text/event-stream" not in accept:
        raise HTTPException(
            status_code=status.HTTP_406_NOT_ACCEPTABLE,
            detail={
                "code": "mcp_sse_accept_header_required",
                "message": "MCP Streamable HTTP GET requires text/event-stream.",
            },
        )
    return Response(status_code=status.HTTP_405_METHOD_NOT_ALLOWED)


@router.get("/tools", response_model=ToolListResponse)
async def list_tools(
    caller: McpCaller = Depends(get_mcp_caller),
) -> ToolListResponse:
    """Return the registered MCP tool definitions visible to the caller."""
    return ToolListResponse(tools=_visible_tools(_list_registered_tools(), caller))

@router.post("/tools/call", response_model=ToolCallResponse)
async def call_tool(
    payload: ToolCallRequest,
    caller: McpCaller = Depends(get_mcp_caller),
    session: AsyncSession = Depends(get_async_session),
    temporal: TemporalClientAdapter = Depends(get_temporal_client_adapter),
) -> ToolCallResponse:
    """Dispatch one MCP tool invocation."""

    try:
        result = await _dispatch_tool_call(
            payload,
            caller,
            session,
            temporal=temporal,
        )
    except HTTPException:
        raise
    except JiraToolError as exc:
        raise _to_http_exception(exc) from None
    except Exception as exc:  # pragma: no cover - mapping layer
        raise _to_http_exception(exc) from exc
    return ToolCallResponse(result=result)


def _container_capability_token(authorization: str | None) -> str:
    scheme, separator, token = str(authorization or "").strip().partition(" ")
    if not separator or scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "container_capability_required",
                "message": "A managed-session container capability is required.",
            },
        )
    return token.strip()


def _enforce_container_capability_scope(
    payload: ToolCallRequest,
    capability: ContainerJobSessionCapability,
) -> None:
    if payload.tool != "container.submit":
        return
    try:
        submission = ContainerJobSubmitRequest.model_validate(payload.arguments)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "invalid_tool_arguments",
                "message": "Container-job request validation failed.",
            },
        ) from exc
    # Apply the signed read-only restriction and assessment identity before
    # checking the same scope predicate used for persisted job lookups.
    if capability.workspace_read_only:
        submission.spec.workspace_read_only = True
    profile = submission.spec.workload_profile
    scope = capability.assessment_scope
    if scope is not None and profile is not None and profile.assessment_ref is None:
        profile.assessment_ref = scope.assessment_ref
    if not container_job_matches_capability(submission, capability):
        message = "Container request exceeds the session capability."
        if (
            scope is not None
            and profile is not None
            and profile.endpoint_assessment is not None
        ):
            from moonmind.security.workload_profiles import endpoint_host_within_scope

            # Name what the authorization does not admit: host, port,
            # identity, profile, exclusions or elevation.
            try:
                endpoint_host_within_scope(submission.spec, scope)
            except PermissionError as reason:
                message = f"{message[:-1]}: {reason}."
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "container_capability_scope_mismatch",
                "message": message,
            },
        )
    if capability.workspace_read_only or scope is not None:
        # The caller can request stricter access, but only the signed session
        # authority can restrict its omitted or false workspace flag or stamp
        # its assessment. Persist these decisions before handing the job to
        # Temporal or the Docker worker.
        payload.arguments = submission.model_dump(
            mode="json", by_alias=True, exclude_none=True
        )


@router.post("/container/tools/call", response_model=ToolCallResponse)
async def call_managed_session_container_tool(
    payload: ToolCallRequest,
    authorization: str | None = Header(None, alias="Authorization"),
    session: AsyncSession = Depends(get_async_session),
    temporal: TemporalClientAdapter = Depends(get_temporal_client_adapter),
) -> ToolCallResponse:
    """Dispatch only container tools under a scoped managed-session capability."""

    if not _container_job_registry.has_tool(payload.tool):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "tool_not_found",
                "message": "The scoped endpoint exposes container tools only.",
            },
        )
    try:
        capability = verify_container_job_session_capability(
            _container_capability_token(authorization),
            secret=str(settings.security.JWT_SECRET_KEY or ""),
        )
    except ContainerJobCapabilityError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "invalid_container_capability",
                "message": str(exc),
            },
        ) from exc
    _enforce_container_capability_scope(payload, capability)
    result = await _dispatch_container_job_tool(
        payload, capability.owner, session, temporal=temporal, capability=capability
    )
    return ToolCallResponse(result=result)
