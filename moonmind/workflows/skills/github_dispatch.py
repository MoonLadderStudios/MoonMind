"""Native GitHub Actions dispatch through the recurring occurrence owner.

Only a static Tool-only schedule admitted by the operator can invoke this
handler. Runtime inputs must match its retained original Temporal start and
explicit repository connection. No provider profile, agent, or shell is used.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Annotated, Any, Mapping
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictFloat, StrictStr, StringConstraints, field_validator, model_validator

from moonmind.integrations.github_dispatch_intent import DispatchIntent, dispatch_once
from moonmind.integrations.github_dispatch_http import GitHubDispatchHTTP
from moonmind.workflows.skills.tool_plan_contracts import ToolFailure, ToolResult

TOOL_NAME = 'github.dispatch_workflow'
ADMISSIONS_PARAMETER = 'repositoryToolAdmissions'
OPERATION = 'actions_dispatch'


class GitHubDispatchInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra='forbid', frozen=True)
    connection_ref: str = Field(alias='connectionRef', min_length=1, max_length=256)
    repository: str = Field(min_length=3, max_length=200)
    repository_id: StrictInt = Field(alias='repositoryId', gt=0)
    workflow_id: StrictInt = Field(alias='workflowId', gt=0)
    workflow_path: str = Field(alias='workflowPath', pattern=r'^\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml$')
    ref: str = Field(min_length=1, max_length=255)
    slot_timezone: str = Field(alias='slotTimezone', min_length=1, max_length=128)
    plan_only: StrictBool = Field(alias='planOnly')
    inputs: dict[str, StrictStr | StrictBool | StrictInt | StrictFloat] = Field(default_factory=dict)

    @field_validator('repository_id', 'workflow_id', mode='before',
        json_schema_input_type=StrictInt | Annotated[str, StringConstraints(pattern=r'^[1-9][0-9]{0,18}$')])
    @classmethod
    def _numeric_provider_id(cls, value):
        # Preset inputs use string form for scalar text controls. Accept only
        # the exact positive decimal spelling and freeze its integer identity.
        if isinstance(value, str) and value.isascii() and value.isdecimal() and 1 <= len(value) <= 19 and not value.startswith('0'):
            return int(value)
        return value

    @model_validator(mode='after')
    def _validate_intent(self):
        try:
            self.intent(datetime(2000, 1, 1, tzinfo=timezone.utc))
        except (ValueError, KeyError) as exc:
            raise ValueError('Invalid dispatch target, timezone, or inputs') from exc
        return self

    def intent(self, expected: datetime) -> DispatchIntent:
        slot = expected.astimezone(ZoneInfo(self.slot_timezone)).date().isoformat()
        return DispatchIntent(self.repository, self.repository_id, self.workflow_id,
                              self.ref, slot, expected, self.plan_only, self.inputs)

    def admitted_value(self) -> dict[str, Any]:
        return self.model_dump(mode='json', by_alias=True)


def scheduled_dispatch_input(parameters: Mapping[str, Any]) -> GitHubDispatchInput | None:
    """Only the declared static, single-tool shape is supported initially."""
    workflow = parameters.get('workflow') or parameters.get('task') or {}
    steps = workflow.get('steps') if isinstance(workflow, Mapping) else None
    if not isinstance(steps, list):
        return None
    selected = []
    for step in steps:
        tool = (step.get('tool') or step.get('skill')) if isinstance(step, Mapping) else None
        if isinstance(tool, Mapping) and (tool.get('id') or tool.get('name')) == TOOL_NAME:
            selected.append(tool)
    if not selected:
        return None
    if len(steps) != 1 or len(selected) != 1 or steps[0].get('type') != 'tool':
        raise ValueError('GitHub dispatch requires a standalone native Tool-only schedule')
    from moonmind.workflows.executions.execution_contract import workflow_requires_agent
    if workflow_requires_agent(workflow, parameters) or any(
        source.get(key) for source in (parameters, workflow) for key in (
            'plan', 'includes', 'agentProfile', 'agentProfileSnapshot',
            'omnigentExecutionPlan', 'omnigentStepExecutionPlans', 'mergeAutomation',
            'merge_automation', 'profileId', 'providerProfileRef', 'profileSelector',
        )
    ):
        raise ValueError('GitHub dispatch cannot require an agent or finishing workflow')
    for source in (parameters, workflow):
        publish = source.get('publish') or {}
        runtime = source.get('runtime') or {}
        if (isinstance(publish, Mapping) and publish.get('mode') not in (None, '', 'none')) or (
            isinstance(runtime, Mapping) and any(runtime.get(k) for k in ('profileId','providerProfileRef','profileSelector','model','requestedModel'))
        ):
            raise ValueError('GitHub dispatch uses no provider profile or publication agent')
    tool = selected[0]
    return GitHubDispatchInput.model_validate(tool.get('inputs') or tool.get('args'))


async def admit_schedule_dispatch(session, *, actor, parameters: dict[str, Any]) -> None:
    """Freeze exactly the human-submitted repository, workflow, ref and inputs."""
    from api_service.services.repository_connections import RepositoryConnectionService
    from moonmind.security.acting_owner import connection_principal
    from moonmind.security.operator_admission import OperatorAdmission

    request = scheduled_dispatch_input(parameters)
    if request is None:
        return
    if not isinstance(actor, OperatorAdmission):
        raise ValueError('GitHub dispatch requires an explicit operator schedule admission')
    principal, scope = await connection_principal(actor.owner_id)
    service = RepositoryConnectionService(session)
    grant = await service.admit_selected_use(request.connection_ref, request.repository,
        principal_ref=principal, principal_scope=scope)
    connection = await service.admitted_selected_connection(grant)
    _check_connection(connection, grant, request)
    parameters[ADMISSIONS_PARAMETER] = [{'tool': TOOL_NAME, **grant,
        'dispatch': request.admitted_value(),
        'connectionPolicyRevision': connection.policy_revision,
        'credentialRevision': connection.credential_revision}]
    # The product planner still requires a root objective even with one native
    # Tool. Synthesize the deterministic one before the immutable schedule
    # action is saved; no model or user prompt is necessary.
    workflow = parameters.get('workflow') or parameters.get('task')
    if not str(workflow.get('instructions') or workflow.get('instruction') or '').strip():
        workflow['instructions'] = 'Dispatch the admitted GitHub Actions occurrence and reconcile its exact run.'


def _check_connection(connection, admission, request: GitHubDispatchInput) -> None:
    from moonmind.auth.github_app_wiring import github_api_base_for

    if (connection.provider != 'git'
        or connection.hosting_service != 'github'
        or admission.get('connectionRef') != request.connection_ref
        or str(admission.get('repository', '')).casefold() != request.repository.casefold()
        or github_api_base_for(connection.endpoint_ref) != 'https://api.github.com'
        or connection.credential.source not in {'github_app', 'secret_ref'}
        or OPERATION not in connection.allowed_operations):
        raise ValueError('Selected GitHub connection requires explicit Actions dispatch/write authority; no ambient credential fallback')
    bound_id = admission.get('providerRepoId')
    if bound_id is not None and str(bound_id) != str(request.repository_id):
        raise ValueError('Selected repository provider ID does not match the admitted assignment')
    if admission.get('connectionPolicyRevision', connection.policy_revision) != connection.policy_revision or admission.get('credentialRevision', connection.credential_revision) != connection.credential_revision:
        raise ValueError('Selected connection changed since dispatch admission; re-admit the schedule')


def build_tool_definition() -> dict[str, Any]:
    return {
        'name': TOOL_NAME,
        'description': 'Dispatch one operator-admitted GitHub Actions occurrence without an agent; reconcile an uncertain delivery without reposting.',
        'inputs': {'schema': GitHubDispatchInput.model_json_schema(by_alias=True)},
        'outputs': {'schema': {'type': 'object', 'additionalProperties': True}},
        'executor': {'activity_type': 'mm.tool.execute', 'selector': {'mode': 'by_capability'}},
        'requirements': {'capabilities': ['integration:github']},
        'policies': {'timeouts': {'start_to_close_seconds': 90, 'schedule_to_close_seconds': 300},
                     'retries': {'max_attempts': 3}},
    }


async def _runtime_admission(request: GitHubDispatchInput, workflow_id: str, run_id: str):
    """Use original server-owned scheduled start, not runtime/planner data."""
    from temporalio import activity
    from moonmind.workflows.temporal.client import TemporalClientAdapter
    from moonmind.workflows.temporal.schedule_mapping import scheduled_definition_id
    from api_service.db.base import async_session_maker
    from api_service.services.repository_connections import RepositoryConnectionService
    from api_service.services.github_dispatch_occurrence import resolve_dispatch_occurrence

    definition_id = scheduled_definition_id(workflow_id)
    if definition_id is None:
        raise ValueError('GitHub dispatch must run from an admitted recurring occurrence (Run now supports plan-only testing)')
    # Use the repository's existing original-start trust boundary, including
    # Continue-As-New or activity retry lineage.
    temporal = TemporalClientAdapter(activity.client())
    admitted = await temporal.read_scheduled_workflow_start_input(workflow_id, run_id=run_id)
    parameters = admitted['initial_parameters']
    matches = [entry for entry in parameters.get(ADMISSIONS_PARAMETER, [])
               if isinstance(entry, Mapping) and entry.get('tool') == TOOL_NAME]
    if len(matches) != 1 or matches[0].get('dispatch') != request.admitted_value():
        raise ValueError('No matching original GitHub dispatch admission')
    grant = matches[0]
    if scheduled_dispatch_input(parameters) != request:
        raise ValueError('Scheduled dispatch differs from its original declared target')
    expected = datetime.fromisoformat(workflow_id[len(f'mm:{definition_id}-'):].replace('Z', '+00:00'))
    description = await activity.client().get_workflow_handle(workflow_id, run_id=run_id).describe()
    actual = description.start_time
    occurrence = await resolve_dispatch_occurrence(async_session_maker,
        definition_id=definition_id, workflow_id=workflow_id, run_id=run_id,
        expected_at=expected, plan_only=request.plan_only,
        original_owner=admitted.get('owner_user_id'))
    async with async_session_maker() as session:
        service = RepositoryConnectionService(session)
        connection = await service.admitted_selected_connection(grant)
        if not {'connectionPolicyRevision','credentialRevision'}.issubset(grant):
            raise ValueError('Dispatch authority lacks frozen connection revisions')
        _check_connection(connection, grant, request)
        assignment = await service._recorded_launch_assignment(connection, request.repository)
    return connection, grant, assignment, occurrence, expected, actual


async def _bound_headers(connection, grant, assignment, request, workflow_id, effect_key):
    """Exact selection snapshot and bound issuer, never the default resolver."""
    from api_service.db.base import async_session_maker
    from api_service.services.repository_connections import RepositoryConnectionService
    from moonmind.auth.github_app_wiring import acquire_bound_credential_for_connection, revision_reader_for
    from moonmind.workflows.adapters.github_service import GitHubService

    async def revision_reader(connection_id):
        async with async_session_maker() as session:
            service = RepositoryConnectionService(session)
            current = await service.admitted_selected_connection(grant)
            _check_connection(current, grant, request)
            return await revision_reader_for({connection_id: current})(connection_id)

    # The verified assignment plus current connection policy authorizes one
    # repository. The App issuer independently validates the installation's
    # retained permission and repo restrictions; secret-backed PATs use only
    # this recorded SecretRef.
    acquired = await acquire_bound_credential_for_connection(connection,
        operations=(OPERATION,), principal_ref=grant['principalRef'],
        principal_scope=(grant['scopeType'], grant.get('scopeRef')),
        execution_owner=workflow_id, operation_id=f'{TOOL_NAME}:{effect_key}',
        repository_display=request.repository, repository=request.repository,
        role='collaboration', identity=assignment.identity, assignment=assignment,
        revision_reader=revision_reader, permitted_repositories=(request.repository,))
    try:
        return GitHubService.headers_from_bound_credential(acquired)
    finally:
        acquired.credential.clear()


class GitHubDispatchTool:
    def __init__(self, *, load_admission=None, acquire_headers=None, http_transport=None, delays=(1, 2)):
        self._load = load_admission or _runtime_admission
        self._headers = acquire_headers or _bound_headers
        self._transport = http_transport
        self._delays = delays

    async def __call__(self, inputs: Mapping[str, Any], context: Mapping[str, Any] | None = None) -> ToolResult:
        try:
            request = GitHubDispatchInput.model_validate(inputs)
            # Production context comes from the real Activity; fixture context
            # substitutes only when the caller injected its admission loader.
            if self._load is _runtime_admission:
                from temporalio import activity
                info = activity.info()
                workflow_id, run_id = info.workflow_id, info.workflow_run_id
            else:
                workflow_id, run_id = (context or {})['workflow_id'], (context or {})['run_id']
            connection, grant, assignment, occurrence, expected, actual = await self._load(request, workflow_id, run_id)
            intent = request.intent(expected)
            headers = await self._headers(connection, grant, assignment, request, workflow_id, intent.effect_key)
        except Exception as exc:
            raise ToolFailure('GITHUB_DISPATCH_PREREQUISITE',
                'An admitted occurrence and current repository-bound Actions write credential are required.', False,
                details={'category': type(exc).__name__}) from None
        async with httpx.AsyncClient(transport=self._transport, timeout=10, follow_redirects=False) as client:
            provider = GitHubDispatchHTTP(client, headers, intent)
            try:
                await provider.preflight(request.workflow_path)
            except Exception as exc:
                raise ToolFailure('GITHUB_DISPATCH_PREREQUISITE',
                    'GitHub Actions read/identity preflight failed; no dispatch was posted.', False,
                    details={'category': type(exc).__name__}) from None
            receipt = await dispatch_once(intent, occurrence, provider)
            for delay in self._delays:
                if receipt.state == 'accepted':
                    break
                await asyncio.sleep(delay)
                receipt = await dispatch_once(intent, occurrence, provider)
        outputs = {'deliveryState': receipt.state, 'repository': intent.repository,
            'workflowId': intent.workflow_id, 'workflowPath': request.workflow_path,
            'ref': intent.ref, 'planOnly': intent.plan_only, 'logicalSlot': intent.logical_slot,
            'expectedAt': intent.expected_at.isoformat(), 'temporalStartedAt': actual.isoformat(),
            'githubCreatedAt': receipt.created_at, 'githubRunId': receipt.run_id,
            'githubRunUrl': f'https://github.com/{intent.repository}/actions/runs/{receipt.run_id}' if receipt.run_id else None,
            'actor': receipt.actor, 'githubRunStatus': receipt.status, 'reason': receipt.reason}
        if receipt.state != 'accepted':
            # A failed pre-claim read can retry safely. After a committed
            # claim every retry is reconciliation-only, never another POST.
            raise ToolFailure('GITHUB_DISPATCH_UNCERTAIN',
                'Could not prove one correlated GitHub dispatch; retries may dispatch only if no claim was committed.', True, details=outputs)
        return ToolResult(status='COMPLETED', outputs=outputs)


def register_github_dispatch_tool_handler(dispatcher, *, tool=None):
    dispatcher.register_skill(skill_name=TOOL_NAME, handler=tool or GitHubDispatchTool())
