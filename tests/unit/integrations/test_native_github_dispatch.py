"""Exercise the native entry point, with no agents or provider credentials."""
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from moonmind.workflows.skills.github_dispatch import (
    TOOL_NAME, ADMISSIONS_PARAMETER, GitHubDispatchInput, GitHubDispatchTool,
    admit_schedule_dispatch, scheduled_dispatch_input, build_tool_definition,
    register_github_dispatch_tool_handler,
)
from moonmind.workflows.skills.tool_plan_contracts import ToolFailure
from tests.unit.integrations.test_github_dispatch_intent import MemoryOccurrence, FakeActions


REQUEST = dict(connectionRef='fixture-connection', repository='org/repo', repositoryId=3,
    workflowId=8, workflowPath='.github/workflows/daily.yml', ref='main',
    slotTimezone='America/Los_Angeles', planOnly=True, inputs={'target': 'all'})
EXPECTED = datetime(2027, 1, 1, 20, tzinfo=timezone.utc)


def parameters(request=REQUEST):
    return {'workflow': {'instructions':'Dispatch only', 'publish':{'mode':'none'},
        'steps':[{'type':'tool', 'tool':{'id':TOOL_NAME, 'inputs':request}}]}}


def test_dispatch_contract_is_model_free_and_static():
    from moonmind.workflows.executions.execution_contract import workflow_requires_agent
    from moonmind.workflows.skills.tool_definitions import default_registry_tool_payload
    from moonmind.workflows.skills.tool_dispatcher import ToolActivityDispatcher
    payload = parameters()
    assert not workflow_requires_agent(payload['workflow'], payload)
    assert scheduled_dispatch_input(payload).admitted_value() == REQUEST
    assert default_registry_tool_payload(name=TOOL_NAME) == build_tool_definition()
    assert build_tool_definition()['requirements']['capabilities'] == ['integration:github']
    dispatcher = ToolActivityDispatcher()
    register_github_dispatch_tool_handler(dispatcher)
    assert dispatcher.registered_skill_handler(skill_name=TOOL_NAME) is not None
    for invalid in ({**REQUEST, 'token':'secret'}, {**REQUEST,'planOnly':'true'},
                    {**REQUEST,'inputs':{'expected_at':'2027-02-01'}}):
        with pytest.raises(ValidationError):
            GitHubDispatchInput.model_validate(invalid)
    payload['workflow']['steps'].append({'type':'agent','instructions':'do extra work'})
    with pytest.raises(ValueError, match='standalone'):
        scheduled_dispatch_input(payload)


@pytest.mark.asyncio
async def test_schedule_submission_admits_exact_target_and_reconstructs_saved_action(monkeypatch):
    from api_service.services.recurring_workflows_service import RecurringWorkflowsService, _normalize_target
    from api_service.services.repository_connections import RepositoryConnectionService
    from moonmind.security.operator_admission import OperatorAdmission
    from moonmind.security.resource_owner import OPERATOR_OWNER_ID

    actor = OperatorAdmission(via='loopback')
    async def admit(self, connection, repository, **kwargs):
        assert (connection, repository) == ('fixture-connection', 'org/repo')
        return {'connectionRef':connection,'repository':repository,'principalRef':'fixture',
                'scopeType':'system','scopeRef':None,'providerRepoId':'3','assignmentRevision':1}
    conn = SimpleNamespace(provider='git', hosting_service='github', endpoint_ref='https://github.com',
        allowed_operations=('actions_dispatch',), credential=SimpleNamespace(source='secret_ref'),
        policy_revision=1, credential_revision=1)
    async def connection(self, grant):
        return conn
    monkeypatch.setattr(RepositoryConnectionService,'admit_selected_use',admit)
    monkeypatch.setattr(RepositoryConnectionService,'admitted_selected_connection',connection)
    raw = {'workflowType':'MoonMind.UserWorkflow', 'initialParameters':parameters()}
    raw['initialParameters'][ADMISSIONS_PARAMETER]=[{'tool':TOOL_NAME, 'dispatch':{'ref':'attacker'}}]
    raw['initialParameters']['workflow'].pop('instructions')
    normalized = _normalize_target(raw)
    assert ADMISSIONS_PARAMETER not in normalized['initialParameters']
    await admit_schedule_dispatch(None, actor=actor, parameters=normalized['initialParameters'])
    admissions = normalized['initialParameters'][ADMISSIONS_PARAMETER]
    assert admissions[0]['dispatch'] == REQUEST
    from moonmind.workflows.executions.execution_contract import WorkflowExecutionSpec
    assert WorkflowExecutionSpec.model_validate(normalized['initialParameters']['workflow']).instructions
    definition = SimpleNamespace(id=uuid4(), name='fixture', owner_id=OPERATOR_OWNER_ID,
        owner_user_id=None, target=normalized, input_artifact_root_id=None, policy={})
    _, action = RecurringWorkflowsService(None)._workflow_bundle_for_definition(definition)
    assert action['initial_parameters'][ADMISSIONS_PARAMETER] == admissions
    from moonmind.workflows.temporal.workflows.run import MoonMindRunWorkflow
    assert MoonMindRunWorkflow._is_admitted_native_github_dispatch(action['initial_parameters'])
    assert not MoonMindRunWorkflow._is_admitted_native_github_dispatch(parameters())
    conn.allowed_operations = ('write','branch_write')
    with pytest.raises(ValueError, match='Actions dispatch'):
        await admit_schedule_dispatch(None, actor=actor, parameters=parameters())


@pytest.mark.asyncio
async def test_tool_dispatch_exact_rest_result_and_unknown_retries():
    occurrences = MemoryOccurrence()
    request = GitHubDispatchInput.model_validate(REQUEST)
    intent = request.intent(EXPECTED)
    posts = []
    direct = [False]
    def http(request):
        if request.method == 'POST':
            posts.append(request)
            return httpx.Response(502)
        if request.url.path == '/repos/org/repo':
            return httpx.Response(200, json={'id':3,'full_name':'org/repo'})
        if request.url.path.endswith('/workflows/8'):
            return httpx.Response(200, json={'id':8,'path':'.github/workflows/daily.yml','state':'active'})
        if request.url.path.endswith('/workflows/8/runs'):
            runs = [FakeActions(intent).run()] if direct[0] else []
            return httpx.Response(200, json={'total_count':len(runs),'workflow_runs':runs})
        assert request.url.path.endswith('/actions/runs/42')
        return httpx.Response(200, json=FakeActions(intent).run())
    async def load(request, workflow_id, run_id):
        return None, None, None, occurrences, EXPECTED, EXPECTED
    async def headers(*args):
        return {'Authorization':'Bearer fixture'}
    context = {'workflow_id':'fixture','run_id':'attempt-1'}
    for attempt in range(2):
        tool = GitHubDispatchTool(load_admission=load, acquire_headers=headers,
            http_transport=httpx.MockTransport(http), delays=())
        with pytest.raises(ToolFailure, match='GITHUB_DISPATCH_UNCERTAIN'):
            await tool(REQUEST, {**context,'run_id':str(attempt)})
    direct[0]=True
    tool = GitHubDispatchTool(load_admission=load, acquire_headers=headers,
        http_transport=httpx.MockTransport(http), delays=())
    result = await tool(REQUEST, context)
    assert result.outputs['githubRunId'] == 42
    assert result.outputs['deliveryState'] == 'accepted'
    assert result.outputs['githubRunStatus'] == 'queued'
    assert len(posts) == 1


@pytest.mark.asyncio
async def test_tool_refuses_absent_or_changed_authority_before_http():
    async def deny(*args):
        raise ValueError('unadmitted connection')
    async def headers(*args):
        pytest.fail('credential acquisition must not happen')
    def http(*args):
        pytest.fail('HTTP must not happen')
    tool = GitHubDispatchTool(load_admission=deny, acquire_headers=headers,
        http_transport=httpx.MockTransport(http), delays=())
    with pytest.raises(ToolFailure, match='GITHUB_DISPATCH_PREREQUISITE'):
        await tool(REQUEST, {'workflow_id':'fixture','run_id':'fixture'})


@pytest.mark.asyncio
async def test_actual_occurrence_claim_survives_separate_sqlite_sessions(tmp_path):
    import asyncio
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from api_service.db import models
    from api_service.services.github_dispatch_occurrence import resolve_dispatch_occurrence
    from moonmind.security.resource_owner import OPERATOR_OWNER_ID
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/dispatch.db')
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    tables = {models.RecurringWorkflowRun.__table__}
    while True:
        closure = tables | {fk.column.table for table in tables for fk in table.foreign_keys}
        if closure == tables:
            break
        tables = closure
    async with engine.begin() as conn:
        await conn.run_sync(lambda connection: models.Base.metadata.create_all(connection,tables=list(tables)))
    definition_id = uuid4()
    workflow_id = f'mm:{definition_id}-2027-01-01T20:00:00Z'
    async with sessions() as session:
        session.add(models.RecurringWorkflowDefinition(id=definition_id,name='fixture',cron='0 20 * * *',timezone='UTC',owner_id=OPERATOR_OWNER_ID,target={},policy={}))
        session.add(models.RecurringWorkflowRun(definition_id=definition_id,scheduled_for=EXPECTED,
            trigger=models.RecurringWorkflowRunTrigger.MANUAL))
        await session.commit()
    args = {'definition_id':definition_id,'workflow_id':workflow_id, 'run_id':'fixture',
        'expected_at':EXPECTED, 'original_owner':None}
    with pytest.raises(ValueError, match='Run now'):
        await resolve_dispatch_occurrence(sessions, plan_only=False, **args)
    occurrence = await resolve_dispatch_occurrence(sessions, plan_only=True, **args)
    assert await occurrence.known_run_id('fixture') is None
    claims = await asyncio.gather(*(occurrence.claim('fixture') for _ in range(3)))
    assert claims.count((True,None)) == 1
    assert claims.count((False,None)) == 2
    await occurrence.record_run('fixture',42)
    restarted = await resolve_dispatch_occurrence(sessions, plan_only=True, **args)
    assert await restarted.known_run_id('fixture') == 42
    assert await restarted.claim('fixture') == (False,42)
    await engine.dispose()


@pytest.mark.asyncio
async def test_builtin_dispatch_preset_expands_to_exact_native_tool(tmp_path):
    from pathlib import Path
    from api_service.services.presets.catalog import PresetCatalogService
    from tests.unit.api.test_batch_github_workflows_preset import _catalog_db
    from moonmind.workflows.executions.execution_contract import workflow_requires_agent
    async with _catalog_db(tmp_path) as sessions:
        async with sessions() as session:
            catalog = PresetCatalogService(session)
            await catalog.sync_seed_templates(seed_dir=Path('api_service/data/presets'))
            authored = dict(REQUEST)
            authored['workflowInputs'] = authored.pop('inputs')
            authored['repositoryId'] = str(authored['repositoryId'])
            authored['workflowId'] = str(authored['workflowId'])
            expanded = await catalog.expand_template(slug='github-actions-dispatch',inputs=authored,context={})
    assert len(expanded['steps']) == 1
    assert expanded['steps'][0]['tool']['id'] == TOOL_NAME
    assert GitHubDispatchInput.model_validate(expanded['steps'][0]['tool']['inputs']).admitted_value() == REQUEST
    assert not workflow_requires_agent({'steps':expanded['steps']},{})
    # Expanded presets carry planner provenance, not extra GitHub arguments.
    from moonmind.workflows.temporal.worker_runtime import _build_runtime_planner
    from moonmind.workflows.skills.tool_registry import ToolRegistrySnapshot, compute_registry_digest
    from moonmind.workflows.skills.tool_plan_contracts import parse_tool_definition
    from moonmind.workflows.skills.plan_validation import validate_plan_payload
    definitions = (parse_tool_definition(build_tool_definition()),)
    snapshot = ToolRegistrySnapshot(digest=compute_registry_digest(skills=definitions), artifact_ref='artifact://test',
        skills=definitions)
    authored_workflow = {'instructions':'Dispatch only', 'publish':{'mode':'none'},
        'steps':expanded['steps']}
    payload = _build_runtime_planner()(inputs={'workflow':authored_workflow}, parameters={}, snapshot=snapshot)
    validated = validate_plan_payload(payload=payload, registry_snapshot=snapshot)
    [node] = validated.plan.nodes
    assert GitHubDispatchInput.model_validate(node.inputs).admitted_value() == REQUEST
    assert node.options['authoredStepMetadata']['source']['kind'] == 'preset-derived'
    assert node.options['authoredStepMetadata']['type'] == 'tool'


@pytest.mark.asyncio
async def test_recurring_launch_metadata_never_loads_provider_profile(monkeypatch):
    from api_service.api.routers import executions
    async def fail_profile(*args, **kwargs):
        pytest.fail('Native dispatch must not look up provider readiness')
    monkeypatch.setattr(executions,'_load_provider_profile_for_runtime',fail_profile)
    monkeypatch.setattr(executions,'_load_default_provider_profile_for_runtime',fail_profile)
    payload = {'workflowType':'MoonMind.UserWorkflow','initialParameters':parameters()}
    metadata = await executions._resolve_recurring_runtime_metadata(payload,session=None)
    target = executions._build_recurring_target(payload,runtime_metadata=metadata)
    assert scheduled_dispatch_input(target['initialParameters']).admitted_value() == REQUEST


@pytest.mark.asyncio
async def test_native_dispatch_bypasses_scheduled_provider_readiness(monkeypatch):
    from unittest.mock import AsyncMock
    from api_service.api.routers import executions
    from api_service.services.recurring_workflows_service import RecurringWorkflowsService
    from moonmind.security.resource_owner import OPERATOR_OWNER_ID

    payload = {'workflowType': 'MoonMind.UserWorkflow', 'initialParameters': parameters()}
    metadata = await executions._resolve_recurring_runtime_metadata(payload, session=None)
    target = executions._build_recurring_target(payload, runtime_metadata=metadata)
    session = SimpleNamespace(scalar=AsyncMock(return_value=None))
    service = RecurringWorkflowsService(session)
    definition_id = uuid4()
    monkeypatch.setattr(service, '_lock_definition_for_update', AsyncMock(return_value=SimpleNamespace(
        id=definition_id, owner_id=OPERATOR_OWNER_ID, enabled=True, target=target,
    )))
    monkeypatch.setattr('api_service.services.recurring_workflows_service.current_owner_id', AsyncMock(return_value=OPERATOR_OWNER_ID))
    readiness = AsyncMock(side_effect=AssertionError('native dispatch must not inspect a provider'))
    monkeypatch.setattr(service, '_provider_wait_reason', readiness)
    assert await service._scheduled_provider_readiness(
        definition_id=definition_id, scheduled_for=EXPECTED, parameters=target['initialParameters'],
    ) is None
    readiness.assert_not_awaited()
