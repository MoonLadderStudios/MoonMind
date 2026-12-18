"""Two owners and an administrator of one MoonMind, and Alice's run.

Requests run through the mounted app and its real admission dependency. Only
the admission decision is replaced, because sign-in does not exist yet.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service import auth_providers
from api_service.api.routers import executions as executions_router
from api_service.api.routers import omnigent_bridge as bridge_router
from api_service.api.routers import omnigent_bridge_composition
from api_service.db import base as db_base
from api_service.db.models import (
    Base,
    ContainerJobRecord,
    MoonMindWorkflowState,
    OmnigentAgentProfile,
    OmnigentAgentProfileUsage,
    OmnigentBridgeSession,
    OmnigentSession,
    SettingsAuditEvent,
    TemporalArtifact,
    TemporalArtifactLink,
    TemporalExecutionCanonicalRecord,
    TemporalExecutionCloseStatus,
    TemporalExecutionOwnerType,
    TemporalExecutionRecord,
    TemporalWorkflowType,
    WorkflowCheckpointBranch,
)
from api_service.main import app
from api_service.services import single_user_conversion
from api_service.temporal_client import get_temporal_client_adapter
from moonmind.config.settings import settings
from moonmind.omnigent.bridge_proxy import OmnigentBridgeSessionProxy
from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore
from moonmind.omnigent.effective_capabilities import CAPABILITY_NAMES
from moonmind.schemas.agent_runtime_models import ManagedRunRecord
from moonmind.schemas.managed_session_models import CodexManagedSessionRecord
from moonmind.security import run_access
from moonmind.security.acting_owner import acting_owner
from moonmind.security.operator_admission import OperatorAdmission
from moonmind.security.resource_owner import OPERATOR_OWNER_ID
from moonmind.workflows.temporal.runtime.managed_session_store import (
    ManagedSessionStore,
)
from moonmind.workflows.temporal.runtime.store import ManagedRunStore

pytestmark = pytest.mark.asyncio

ALICE = str(uuid4())
BOB = str(uuid4())
ADMIN = str(uuid4())
RUN = "mm:11111111-1111-1111-1111-111111111111"
CONSUMER_RUN = "mm:00000000-0000-0000-0000-000000000000"
MISSING_RUN = "mm:99999999-9999-9999-9999-999999999999"
AGENT_RUN = "22222222-2222-2222-2222-222222222222"
MISSING_AGENT_RUN = "88888888-8888-8888-8888-888888888888"
JOB = f"container-job:{1:032x}"
MISSING_JOB = f"container-job:{9:032x}"
SECRET = "alice-only-output"
EVERY_CAPABILITY = dict.fromkeys(CAPABILITY_NAMES, True)
NOW = datetime(2026, 4, 8, tzinfo=UTC)

#: Route parameter values, as (Alice's, nobody's). The prefix tells apart the
#: routes that spell their parameter the same way.
IDS = {
    ("/api/agent-runs/", "{agent_run_id}"): (RUN, MISSING_RUN),
    ("/api/agent-runs/", "{id}"): (AGENT_RUN, MISSING_AGENT_RUN),
    ("/api/agent-runs/", "{session_id}"): ("sess-alice", "sess-nobody"),
    ("/api/sessions/", "{session_id}"): ("sess-alice", "sess-nobody"),
    ("/api/omnigent/v1/", "{session_id}"): ("conv_alice", "conv_nobody"),
    ("/api/omnigent/sessions/", "{session_id}"): ("oms_alice", "oms_nobody"),
    ("/api/", "{workflow_id}"): (RUN, MISSING_RUN),
    ("/api/", "{branch_id}"): ("branch-alice", "branch-nobody"),
    ("/api/", "{bridge_session_id}"): ("brs_alice", "brs_nobody"),
    ("/api/", "{chat_binding_id}"): ("cb_alice", "cb_nobody"),
    ("/api/", "{artifact_id}"): ("<artifact>", "art_nobody"),
    ("/api/", "{job_id}"): (JOB, MISSING_JOB),
}
#: Values of the parameters that do not name anyone's run.
FIXED = {
    "{namespace}": "default",
    "{run_id}": "run-alice",
    "{logical_step_id}": "build",
    "{execution_ordinal}": "1",
    "{request_id}": "req-1",
    "{stream_name}": "stdout",
    "{elicitation_id}": "elicit-1",
    "{file_id}": "file-1",
    "{path}": "README.md",
    "{omnigent_path}": "v1/sessions/cb_alice",
    "{host_id}": "host-1",
}
BODIES = {
    "/cancel": {"idempotencyKey": "k1"},
    "/remediation": {},
    "/remediation/approvals/{request_id}": {"decision": "approved"},
    "/quality-review": {
        "sourceRunId": "run-alice",
        "objective": "Review it.",
        "scope": "all",
        "candidateRefs": ["art_candidate"],
    },
    "/checkpoint-branches": {
        "source": {
            "runId": "run-alice",
            "checkpointBoundary": "after_execution",
            "checkpointRef": "artifact://art_checkpoint",
        },
        "label": "try again",
        "instructions": {"text": "Try again."},
        "workspacePolicy": "restore_pre_execution",
        "idempotencyKey": "k1",
    },
    "/verification": {"verifierArtifactRef": "artifact://art_verdict"},
    "/fork": {"instructions": {"text": "Try again."}, "idempotencyKey": "k1"},
    "/promote": {
        "expectedHeadStepExecutionId": "step-1",
        "gateEvidence": {},
        "sideEffectDisposition": {},
        "idempotencyKey": "k1",
    },
    "/archive": {"idempotencyKey": "k1"},
    "/publish": {
        "repository": "example/project",
        "baseBranch": "main",
        "headBranch": "try-again",
        "idempotencyKey": "k1",
    },
    "/checkpoint-branches/{branch_id}/continue": {
        "instructions": {"text": "Go on."},
        "idempotencyKey": "k1",
    },
    "/{workflow_id}/continue": {"idempotencyKey": "k1"},
    "/update": {"updateName": "SetTitle", "title": "Mine now"},
    "/signal": {"signalName": "Pause"},
    "/retry-from-step": {"idempotencyKey": "k1"},
    "/control": {
        "controlRequestId": "c1",
        "idempotencyKey": "k1",
        "action": "cancel_session",
        "reason": "stop it",
        "expectedSessionEpoch": 1,
    },
    "/attach": {
        "labels": {
            "moonmind.workflow_id": RUN,
            "moonmind.agent_run_id": AGENT_RUN,
            "moonmind.idempotency_key": "bridge-alice",
        }
    },
    "/events": {"type": "message", "data": {"text": "hello"}},
    "/resolve": {"decision": "approve"},
    "/complete": {},
    "/links": {
        "namespace": "default",
        "workflow_id": RUN,
        "run_id": "run-alice",
        "link_type": "output.primary",
    },
}
QUERY = {
    "/remediation-security-findings": {"runId": "run-alice"},
    "/compare": {"against": "branch-alice"},
    "/captured-evidence/download": {"ref": "art_evidence"},
}
#: Every route that names a run, or something a run owns, by its id. A route
#: added later is held to the same rule.
ROUTES = sorted(
    (method.upper(), path)
    for path, operations in app.openapi()["paths"].items()
    if re.match(
        r"/api/(executions/\{|agent-runs/|sessions/|artifacts/\{|v1/container-jobs/\{"
        r"|workflow-chat-bindings/|omnigent/(bridge-sessions/\{|sessions/|v1/sessions/\{))",
        path,
    )
    for method in operations
)


def person(owner_id: str) -> OperatorAdmission:
    return OperatorAdmission(
        via="loopback", owner_id=owner_id, is_admin=owner_id == ADMIN
    )


@pytest_asyncio.fixture
async def instance(tmp_path, monkeypatch):
    url = f"sqlite+aiosqlite:///{tmp_path}/owners.db"
    engine = create_async_engine(url, future=True)
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(db_base, "DATABASE_URL", url)
    monkeypatch.setattr(db_base, "engine", engine)
    for module in (db_base, executions_router, omnigent_bridge_composition):
        monkeypatch.setattr(module, "async_session_maker", maker)
    monkeypatch.setattr(settings.workflow, "temporal_artifact_backend", "local_fs")
    monkeypatch.setattr(
        settings.workflow, "temporal_artifact_root", str(tmp_path / "artifacts")
    )
    monkeypatch.setattr(settings.feature_flags, "container_jobs_enabled", True)
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_ARTIFACTS", str(tmp_path / "artifacts"))

    caller = {"owner": ALICE}

    async def admit(_request):
        return person(caller["owner"])

    async def converted(_session):
        return SimpleNamespace()

    async def unknown_to_temporal(workflow_id):
        raise LookupError(workflow_id)

    monkeypatch.setattr(auth_providers, "require_operator", admit)
    monkeypatch.setattr(single_user_conversion, "completed_guarded_upgrade", converted)
    monkeypatch.setattr(
        run_access,
        "_temporal",
        lambda: SimpleNamespace(describe_workflow=unknown_to_temporal),
    )

    temporal = AsyncMock()
    # Live queries go unanswered, so each page shows what is recorded.
    live = MagicMock()
    live.get_workflow_handle.return_value.query = AsyncMock(side_effect=TimeoutError)
    temporal.get_client.return_value = live
    temporal.describe_workflow.side_effect = unknown_to_temporal
    temporal.resolve_workflow_task_queue = MagicMock(return_value="mm.workflow")
    provider = AsyncMock()
    provider.get_session.return_value = {
        "id": "conv_alice",
        "status": "running",
        "text": SECRET,
        "moonmind": {
            "workflowId": RUN,
            "agentRunId": AGENT_RUN,
            "bridgeSessionId": "brs_alice",
            "hostProtocolMode": "proxy",
        },
    }

    async def resource(operation, *_args, **_kwargs):
        if operation in {"workspace_file", "workspace_diff", "session_file"}:
            return SECRET.encode()
        return {"files": [{"path": SECRET}]}

    async def stream(*_args, **_kwargs):
        yield {"type": "response.delta", "text": SECRET}

    provider.get_resource.side_effect = resource
    provider.stream_events = MagicMock(side_effect=stream)
    provider.post_event.return_value = {"ok": True}
    # Looking up whose session it is reads MoonMind's own record.
    proxy = SimpleNamespace(
        **{
            name: getattr(provider, name)
            for name in dir(OmnigentBridgeSessionProxy)
            if not name.startswith("_")
        }
    )
    proxy.get_session_owner = OmnigentBridgeSessionStore(maker).get_session_owner
    overrides = dict(app.dependency_overrides)
    app.dependency_overrides.clear()
    app.dependency_overrides[get_temporal_client_adapter] = lambda: temporal
    app.dependency_overrides[bridge_router._get_bridge_proxy] = lambda: proxy
    app.dependency_overrides[bridge_router._require_bridge_enabled] = lambda: (
        bridge_router._BRIDGE_CONFIG
    )

    async def request(owner: str, method: str, path: str, **kwargs):
        caller["owner"] = owner
        return await client.request(method, path, **kwargs)

    # Each request resolves its own owner; nothing carries over between them.
    with acting_owner(OPERATOR_OWNER_ID):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            yield SimpleNamespace(
                request=request,
                maker=maker,
                temporal=temporal,
                provider=provider,
                live=live,
                root=tmp_path,
            )
    app.dependency_overrides.clear()
    app.dependency_overrides.update(overrides)
    await engine.dispose()


async def _launch(instance, owner: str, run: str = RUN) -> SimpleNamespace:
    """A run of ``owner`` with everything a finished step leaves below it."""

    async with instance.maker() as session:
        for model in (TemporalExecutionCanonicalRecord, TemporalExecutionRecord):
            session.add(
                model(
                    workflow_id=run,
                    run_id="run-alice",
                    namespace="default",
                    workflow_type=TemporalWorkflowType.USER_WORKFLOW,
                    owner_type=TemporalExecutionOwnerType.USER,
                    owner_id=owner,
                    state=MoonMindWorkflowState.EXECUTING,
                    entry="user_workflow",
                    memo={"title": SECRET},
                )
            )
        session.add(
            WorkflowCheckpointBranch(
                branch_id="branch-alice",
                workflow_id=run,
                source_checkpoint_boundary="after_step",
                source_checkpoint_ref="art_checkpoint",
                workspace_policy="fresh",
                root_workflow_id=run,
                source_run_id="run-alice",
                label="Try again",
                runtime_context_policy="fresh",
            )
        )
        session.add(
            OmnigentBridgeSession(
                bridge_session_id="brs_alice",
                chat_binding_id="cb_alice",
                provider="omnigent",
                compatibility_profile="omnigent.server.v1",
                moonmind_workflow_id=run,
                moonmind_run_id="run-alice",
                moonmind_agent_run_id=AGENT_RUN,
                idempotency_key="bridge-alice",
                omnigent_endpoint_ref="default",
                omnigent_session_id="conv_alice",
                host_type="managed",
                status="active",
                first_message_state="not_prepared",
                provider_profile_id="provider-1",
                credential_generation=4,
                effective_launch_snapshot_json={
                    "executionProfileRef": "agent-profile://p/versions/7",
                    "executionProfileDigest": "sha256:agent",
                    "launchPolicyRef": "policy://launch/3",
                    "snapshotRef": "artifact://launch",
                    "policyAuthority": {
                        "snapshotRef": "artifact://policy",
                        "policyDigest": "sha256:policy",
                    },
                },
                terminal_refs={},
                metadata_={
                    "capabilities": EVERY_CAPABILITY,
                    "capabilityAuthority": {
                        "fresh": True,
                        "providerProfileGeneration": 4,
                        "upstream": EVERY_CAPABILITY,
                        "agentProfile": EVERY_CAPABILITY,
                        "launchPolicy": EVERY_CAPABILITY,
                        "state": {"sessionEpoch": 2, "capabilities": EVERY_CAPABILITY},
                    },
                },
            )
        )
        session.add(
            OmnigentSession(
                session_id="oms_alice", moonmind_workflow_id=run, provider="omnigent"
            )
        )
        session.add(
            ContainerJobRecord(
                job_id=JOB,
                owner_id=owner,
                owner_type="user",
                operator_access_granted=True,
                idempotency_key="job-alice",
                source_json={},
                request_json={},
            )
        )
        await session.commit()
    created = await instance.request(
        owner,
        "POST",
        "/api/artifacts",
        json={
            "content_type": "text/plain",
            "link": {
                "namespace": "default",
                "workflow_id": run,
                "run_id": "run-alice",
                "link_type": "output.primary",
            },
        },
    )
    assert created.status_code == 201, created.text
    artifact_id = created.json()["artifact_ref"]["artifact_id"]
    written = await instance.request(
        owner,
        "PUT",
        f"/api/artifacts/{artifact_id}/content",
        content=SECRET.encode(),
        headers={"content-type": "text/plain"},
    )
    assert written.status_code == 200, written.text
    async with instance.maker() as session:
        # What an agent writes is created by the worker, not by its owner.
        artifact = await session.get(TemporalArtifact, artifact_id)
        artifact.created_by_principal = "system:agent_runtime"
        await session.commit()
    output = instance.root / "artifacts" / "agent" / "output"
    output.parent.mkdir(parents=True)
    output.write_text(json.dumps({"text": SECRET}))
    ManagedRunStore(instance.root / "managed_runs").save(
        ManagedRunRecord(
            runId=AGENT_RUN,
            workflowId=run,
            agentId="codex",
            runtimeId="codex_cli",
            status="running",
            startedAt=NOW,
            workspacePath=str(instance.root),
            stdoutArtifactRef="agent/output",
            diagnosticsRef="agent/output",
        )
    )
    ManagedSessionStore(instance.root / "managed_sessions").save(
        CodexManagedSessionRecord(
            sessionId="sess-alice",
            sessionEpoch=1,
            agentRunId=run,
            containerId="container-1",
            threadId="thread-1",
            runtimeId="codex_cli",
            imageRef="image",
            controlUrl="http://127.0.0.1:1",
            status="ready",
            workspacePath=str(instance.root),
            sessionWorkspacePath=str(instance.root),
            artifactSpoolPath=str(instance.root),
            startedAt=NOW,
        )
    )
    return SimpleNamespace(artifact_id=artifact_id)


async def _call(instance, owner: str, method: str, template: str, *, missing=False):
    """One request to a route, naming Alice's things or ones nobody has."""

    path = template
    for (prefix, name), pair in IDS.items():
        if template.startswith(prefix) and name in path:
            value = pair[missing]
            path = path.replace(
                name, instance.run.artifact_id if value == "<artifact>" else value
            )
    for name, value in FIXED.items():
        path = path.replace(name, value)
    suffixes = [suffix for suffix in BODIES if template.endswith(suffix)]
    body = BODIES[max(suffixes, key=len)] if suffixes and method == "POST" else None
    if missing and body:
        body = json.loads(json.dumps(body).replace(RUN, MISSING_RUN))
    query = next((q for end, q in QUERY.items() if template.endswith(end)), None)
    request = instance.request(owner, method, path, json=body, params=query)
    try:
        # A live stream stays open for whoever may watch it.
        response = await asyncio.wait_for(
            request, 0.5 if template.endswith("/stream") else None
        )
    except TimeoutError:
        return 200, "<open stream>"
    text = response.text
    for pair in (*IDS.values(), (instance.run.artifact_id, "art_nobody")):
        text = text.replace(pair[missing], "<id>")
    return response.status_code, text


async def _rows(instance) -> dict:
    """Every stored row below a run, to prove that nothing was changed."""

    async with instance.maker() as session:
        return {
            model.__tablename__: [
                tuple(row)
                for row in await session.execute(
                    select(*model.__table__.c).order_by(*model.__table__.primary_key)
                )
            ]
            for model in (
                TemporalExecutionCanonicalRecord,
                WorkflowCheckpointBranch,
                OmnigentBridgeSession,
                OmnigentSession,
                TemporalArtifact,
                TemporalArtifactLink,
                ContainerJobRecord,
            )
        }


async def test_every_route_answers_another_owners_run_as_a_missing_one(instance):
    instance.run = await _launch(instance, ALICE)
    before = await _rows(instance)
    assert len(ROUTES) > 60

    for method, template in ROUTES:
        hers = await _call(instance, BOB, method, template)
        nobodys = await _call(instance, BOB, method, template, missing=True)
        assert hers == nobodys, (method, template)
        if template.endswith("/{run_id}/artifacts"):
            assert hers == (200, '{"artifacts":[],"next_cursor":null}')
        else:
            refusal = 403 if template.endswith("/attach") else 404
            assert hers[0] == refusal, (method, template, hers)

    assert await _rows(instance) == before
    assert instance.provider.mock_calls == []


async def _recorded_reads(instance) -> list[tuple]:
    async with instance.maker() as session:
        return [
            tuple(row)
            for row in await session.execute(
                select(
                    SettingsAuditEvent.key,
                    SettingsAuditEvent.user_id,
                    SettingsAuditEvent.actor_user_id,
                    SettingsAuditEvent.reason,
                ).where(
                    SettingsAuditEvent.event_type == run_access.ADMINISTRATOR_READ_EVENT
                )
            )
        ]


async def test_an_administrator_reads_a_run_on_record_and_drives_nothing(instance):
    instance.run = await _launch(instance, ALICE)
    reads = [route for route in ROUTES if route[0] == "GET"]
    for method, template in reads:
        hers = await _call(instance, ALICE, method, template)
        nobodys = await _call(instance, ALICE, method, template, missing=True)
        assert hers != nobodys, (method, template, hers)
    assert await _recorded_reads(instance) == []
    before = await _rows(instance)

    for method, template in ROUTES:
        theirs = await _call(instance, ADMIN, method, template)
        if method == "GET":
            # The same page its owner gets, apart from the controls of a chat.
            hers = await _call(instance, ALICE, method, template)
            assert theirs[0] == hers[0], (method, template, theirs)
            assert (SECRET in theirs[1]) == (SECRET in hers[1]), (method, template)
        elif not template.endswith(("/cancel", "/{omnigent_path}")):
            assert theirs == await _call(
                instance, ADMIN, method, template, missing=True
            ), (method, template)

    recorded = await _recorded_reads(instance)
    assert {row[1:3] for row in recorded} == {(UUID(ALICE), UUID(ADMIN))}
    assert {row[0] for row in recorded} == {RUN, f"container-job-workflow:{JOB}"}
    parts = [row[3] for row in recorded]
    assert len(parts) == len(set(parts)), "one page polled twice is one read"
    assert {"log", "diagnostics", "chat history", "container job log"} <= set(
        parts
    ), parts
    for owner, shown in ((ALICE, True), (BOB, False)):
        audit = await instance.request(owner, "GET", "/api/v1/settings/audit")
        assert audit.status_code == 200, audit.text
        seen = {item["key"] for item in audit.json()["items"]}
        assert (RUN in seen) is shown, (owner, seen)

    after = await _rows(instance)
    changed = {table for table in after if after[table] != before[table]}
    # Cancelling is the one thing an administrator may do to what is hers.
    assert changed <= {"container_jobs", "temporal_execution_sources"}, changed


async def test_the_owner_and_an_administrator_may_cancel(instance):
    instance.run = await _launch(instance, ALICE)
    path = f"/api/executions/{RUN}/cancel"

    refused = await instance.request(BOB, "POST", path, json={})
    assert refused.status_code == 404
    instance.temporal.cancel_workflow.assert_not_awaited()

    for person_id in (ADMIN, ALICE):
        accepted = await instance.request(person_id, "POST", path, json={})
        assert accepted.status_code == 202, accepted.text
    instance.temporal.cancel_workflow.assert_awaited()


async def test_only_the_owner_talks_to_the_live_session(instance):
    await _launch(instance, ALICE)
    base = "/api/workflow-chat-bindings/cb_alice/omnigent/v1/sessions/cb_alice"
    message = {"type": "message", "data": {"text": "carry on"}}

    unknown = await instance.request(BOB, "GET", base.replace("cb_alice", "cb_nobody"))
    for method, path, body in (
        ("GET", base, None),
        ("GET", f"{base}/stream", None),
        ("POST", f"{base}/events", message),
    ):
        refused = await instance.request(BOB, method, path, json=body)
        assert (refused.status_code, refused.text) == (404, unknown.text)
    pages = [
        await instance.request(BOB, "GET", f"/omnigent-ui/workflow-chat/{binding}")
        for binding in ("cb_alice", "cb_nobody")
    ]
    assert pages[0].status_code == pages[1].status_code == 404
    assert pages[0].text.replace("cb_alice", "cb_nobody") == pages[1].text
    assert instance.provider.mock_calls == []

    seen = await instance.request(ADMIN, "GET", base)
    assert seen.status_code == 200 and SECRET in seen.text, seen.text
    refused = await instance.request(ADMIN, "POST", f"{base}/events", json=message)
    assert refused.status_code == 403, refused.text
    instance.provider.post_event.assert_not_awaited()

    sent = await instance.request(ALICE, "POST", f"{base}/events", json=message)
    assert sent.status_code == 200, sent.text
    instance.provider.post_event.assert_awaited_once()


async def test_the_chat_binding_offers_an_administrator_a_view(instance):
    await _launch(instance, ALICE)
    path = f"/api/executions/{RUN}/chat-binding"

    hers = (await instance.request(ALICE, "GET", path)).json()
    assert hers["readOnly"] is False and hers["capabilities"]["sendMessage"] is True

    theirs = (await instance.request(ADMIN, "GET", path)).json()
    assert theirs["readOnly"] is True
    assert {name for name, on in theirs["capabilities"].items() if on} == {
        "viewTranscript",
        "readResources",
        "viewSubagents",
    }


async def test_lists_hold_only_what_the_caller_may_read(instance):
    run = await _launch(instance, ALICE)

    class NoWorkflows:
        current_page = ()
        next_page_token = None

        async def fetch_next_page(self, **_):
            return None

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    instance.live.list_workflows = MagicMock(side_effect=lambda *_, **__: NoWorkflows())
    instance.live.count_workflows = AsyncMock(
        return_value=SimpleNamespace(count=0, groups=[])
    )
    for owner, scoped in ((ALICE, True), (BOB, True), (ADMIN, False)):
        instance.live.reset_mock()
        for path in ("/api/executions", "/api/executions/facets?facet=targetRuntime"):
            response = await instance.request(owner, "GET", path)
            assert response.status_code == 200, response.text
        queries = [
            str(call.kwargs.get("query") or call.args[0])
            for call in (
                *instance.live.list_workflows.call_args_list,
                *instance.live.count_workflows.call_args_list,
            )
        ]
        assert queries
        for query in queries:
            assert (f'mm_owner_id="{owner}"' in query) is scoped, query

    # Naming somebody else narrows the caller's own list; it opens no other.
    response = await instance.request(
        BOB, "GET", f"/api/executions?ownerType=user&ownerId={ALICE}"
    )
    assert response.status_code in (200, 403)
    assert f'mm_owner_id="{ALICE}"' not in str(
        instance.live.list_workflows.call_args_list[-1]
    )

    for owner, found in ((ALICE, True), (BOB, False), (ADMIN, True)):
        response = await instance.request(owner, "GET", "/api/artifacts/collection")
        assert response.status_code == 200, response.text
        assert (run.artifact_id in response.text) is found, owner


def _launch_body(**parameters) -> dict:
    return {
        "workflowType": "MoonMind.UserWorkflow",
        "initialParameters": {
            "targetRuntime": "claude_code",
            "workflow": {"instructions": "Check the build."},
            **parameters,
        },
    }


async def test_a_launch_cannot_borrow_another_owners_run_or_output(instance):
    """Naming what is Alice's answers Bob exactly like naming what is nobody's."""

    run = await _launch(instance, ALICE)
    task = {
        "targetRuntime": "claude_code",
        "repository": "example/project",
        "workflow": {"instructions": "Check the build."},
    }

    def attached(artifact_id):
        file = {
            "artifactId": artifact_id,
            "filename": "notes.txt",
            "contentType": "text/plain",
            "sizeBytes": len(SECRET),
        }
        workflow = {**task["workflow"], "inputAttachments": [file]}
        return {"type": "workflow", "payload": {**task, "workflow": workflow}}

    for name, build, hers, nobodys in (
        ("parent", lambda x: _launch_body(parentWorkflowId=x), RUN, MISSING_RUN),
        (
            "input",
            lambda x: {**_launch_body(), "inputArtifactRef": x},
            run.artifact_id,
            "art_nobody",
        ),
        (
            "plan",
            lambda x: {**_launch_body(), "planArtifactRef": x},
            run.artifact_id,
            "art_nobody",
        ),
        ("attachment", attached, run.artifact_id, "art_nobody"),
        (
            "dependency",
            lambda x: {
                "type": "workflow",
                "payload": {
                    **task,
                    "workflow": {**task["workflow"], "dependsOn": [x]},
                },
            },
            RUN,
            MISSING_RUN,
        ),
        (
            "inherited runtime",
            lambda x: {
                "type": "workflow",
                "payload": {
                    **task,
                    "parentWorkflowId": x,
                    "runtimeInheritance": "parent",
                },
            },
            RUN,
            MISSING_RUN,
        ),
    ):
        answers = []
        for identifier in (hers, nobodys):
            response = await instance.request(
                BOB, "POST", "/api/executions", json=build(identifier)
            )
            answers.append(
                (response.status_code, response.text.replace(identifier, "<id>"))
            )
        assert answers[0] == answers[1], name
        assert 400 <= answers[0][0] < 500, (name, answers)
    instance.temporal.start_workflow.assert_not_awaited()


async def test_an_uploaded_file_belongs_to_its_uploader(instance):
    run = await _launch(instance, ALICE)
    link = {
        "namespace": "default",
        "workflow_id": RUN,
        "run_id": "run-alice",
        "link_type": "output.primary",
    }
    refused = await instance.request(
        BOB, "POST", "/api/artifacts", json={"content_type": "text/plain", "link": link}
    )
    assert refused.status_code == 404, refused.text

    created = await instance.request(
        BOB, "POST", "/api/artifacts", json={"content_type": "text/plain"}
    )
    artifact_id = created.json()["artifact_ref"]["artifact_id"]
    async with instance.maker() as session:
        artifact = await session.get(TemporalArtifact, artifact_id)
        assert artifact.created_by_principal == BOB
    for owner, status in ((BOB, 200), (ALICE, 404), (ADMIN, 200)):
        response = await instance.request(owner, "GET", f"/api/artifacts/{artifact_id}")
        assert response.status_code == status, (owner, response.text)
    # His own file does not become a way into her run.
    refused = await instance.request(
        BOB, "POST", f"/api/artifacts/{artifact_id}/links", json=link
    )
    assert refused.status_code == 404, refused.text
    # Nor may she, or an administrator, change what is his.
    for owner in (ALICE, ADMIN):
        response = await instance.request(
            owner, "DELETE", f"/api/artifacts/{artifact_id}"
        )
        assert response.status_code == 404, (owner, response.text)
    assert run.artifact_id != artifact_id


async def test_a_container_job_mounts_only_the_callers_workspace(instance):
    await _launch(instance, ALICE)

    async def submit(owner, workspace):
        response = await instance.request(
            owner,
            "POST",
            "/api/v1/container-jobs",
            json={
                "idempotencyKey": "mount",
                "source": {"source": "http", "callerRequestId": "req-1"},
                "spec": {
                    "image": "alpine",
                    "workspaceRef": workspace,
                    "resources": {"cpuMillis": 100, "memoryMiB": 64},
                },
            },
        )
        return response.status_code, response.text

    def of(run):
        return {"kind": "managed_runtime", "runtimeId": "codex", "agentRunId": run}

    answers = [
        await submit(BOB, workspace)
        for workspace in (
            of(RUN),
            of(MISSING_RUN),
            {"kind": "sandbox", "workspaceId": "run-alice"},
        )
    ]
    assert answers[0] == answers[1] == answers[2]
    assert 400 <= answers[0][0] < 500, answers
    instance.temporal.start_container_job.assert_not_awaited()

    accepted = await submit(ALICE, of(RUN))
    assert accepted[0] == 200, accepted
    async with instance.maker() as session:
        job = await session.scalar(
            select(ContainerJobRecord).where(
                ContainerJobRecord.idempotency_key == "mount"
            )
        )
        assert (job.owner_type, job.owner_id) == ("user", ALICE)


async def test_a_job_an_agent_launched_belongs_to_its_runs_owner(instance):
    """An agent submits as its step, so only the source run names the owner."""

    await _launch(instance, ALICE)
    async with instance.maker() as session:
        job = await session.get(ContainerJobRecord, JOB)
        job.owner_type, job.owner_id = "service", "step-execution-1"
        job.operator_access_granted = False
        job.source_json = {"source": "omnigent", "workflowId": RUN}
        await session.commit()
    path = f"/api/v1/container-jobs/{JOB}"
    stop = {"idempotencyKey": "stop"}

    for part in ("", "/logs", "/artifacts"):
        for owner, status in ((ALICE, 200), (ADMIN, 200), (BOB, 404)):
            answer = await instance.request(owner, "GET", path + part)
            assert answer.status_code == status, (owner, part, answer.text)
    assert {row[:3] for row in await _recorded_reads(instance)} == {
        (f"container-job-workflow:{JOB}", UUID(ALICE), UUID(ADMIN))
    }

    refused = await instance.request(BOB, "POST", f"{path}/cancel", json=stop)
    assert refused.status_code == 404, refused.text
    instance.temporal.signal_container_job_cancel.assert_not_awaited()
    for owner in (ADMIN, ALICE):
        accepted = await instance.request(owner, "POST", f"{path}/cancel", json=stop)
        assert accepted.status_code == 200, (owner, accepted.text)
    instance.temporal.signal_container_job_cancel.assert_awaited_with(JOB)


async def _finish_every_run(instance) -> None:
    """End the protection that keeps the files of a live run from deletion."""

    async with instance.maker() as session:
        for model in (TemporalExecutionCanonicalRecord, TemporalExecutionRecord):
            await session.execute(
                update(model).values(
                    state=MoonMindWorkflowState.COMPLETED,
                    close_status=TemporalExecutionCloseStatus.COMPLETED,
                    closed_at=datetime.now(UTC),
                )
            )
        await session.commit()


@pytest.mark.parametrize("used_as", ["input.attachment", "report.evidence"])
async def test_using_an_output_as_an_input_does_not_take_it_over(instance, used_as):
    """An administrator's run that reads Alice's output gains no control of it."""

    run = await _launch(instance, ALICE)
    path = f"/api/artifacts/{run.artifact_id}"
    async with instance.maker() as session:
        for model in (TemporalExecutionCanonicalRecord, TemporalExecutionRecord):
            session.add(
                model(
                    # Sorts before Alice's run, so order by name cannot decide.
                    workflow_id=CONSUMER_RUN,
                    run_id="run-admin",
                    namespace="default",
                    workflow_type=TemporalWorkflowType.USER_WORKFLOW,
                    owner_type=TemporalExecutionOwnerType.USER,
                    owner_id=ADMIN,
                    state=MoonMindWorkflowState.EXECUTING,
                    entry="user_workflow",
                )
            )
        session.add(
            TemporalArtifactLink(
                artifact_id=run.artifact_id,
                namespace="default",
                workflow_id=CONSUMER_RUN,
                run_id="run-admin",
                link_type=used_as,
                created_at=datetime.now(UTC) + timedelta(minutes=1),
            )
        )
        await session.commit()
    await _finish_every_run(instance)
    before = await _rows(instance)

    keep = {
        "namespace": "default",
        "workflow_id": CONSUMER_RUN,
        "run_id": "run-admin",
        "link_type": "output.primary",
    }
    for method, suffix, body in (("POST", "/links", keep), ("DELETE", "", None)):
        refused = await instance.request(ADMIN, method, path + suffix, json=body)
        assert refused.status_code == 404, (method, suffix, refused.text)
    assert await _rows(instance) == before

    deleted = await instance.request(ALICE, "DELETE", path)
    assert deleted.status_code == 200, deleted.text


@pytest.mark.parametrize("made_with_it", [True, False])
async def test_only_an_input_a_run_was_given_belongs_to_nobody(instance, made_with_it):
    """Alice controls the input snapshot her run made, not a shared Skill it read."""

    run = await _launch(instance, ALICE)
    path = f"/api/artifacts/{run.artifact_id}"
    async with instance.maker() as session:
        artifact = await session.get(TemporalArtifact, run.artifact_id)
        link = await session.scalar(
            select(TemporalArtifactLink).where(
                TemporalArtifactLink.artifact_id == run.artifact_id
            )
        )
        link.link_type = "input.agent_skill_body"
        link.created_at = artifact.created_at + timedelta(
            minutes=0 if made_with_it else 1
        )
        await session.commit()
    await _finish_every_run(instance)

    deleted = await instance.request(ALICE, "DELETE", path)
    assert deleted.status_code == (200 if made_with_it else 404), deleted.text


async def test_an_administrators_read_is_recorded_for_the_producing_run(instance):
    """A third run that used the output does not receive the record of a read."""

    run = await _launch(instance, ALICE)
    async with instance.maker() as session:
        session.add(
            TemporalArtifactLink(
                artifact_id=run.artifact_id,
                namespace="default",
                workflow_id=CONSUMER_RUN,
                run_id="run-other",
                link_type="input.attachment",
                created_at=datetime.now(UTC) + timedelta(minutes=1),
            )
        )
        await session.commit()

    read = await instance.request(ADMIN, "GET", f"/api/artifacts/{run.artifact_id}")
    assert read.status_code == 200, read.text
    assert await _recorded_reads(instance) == [
        (RUN, UUID(ALICE), UUID(ADMIN), f"artifact {run.artifact_id}")
    ]


async def test_a_shared_agent_profile_shows_only_own_runs(instance):
    await _launch(instance, ALICE)
    digest = "sha256:" + "a" * 64
    async with instance.maker() as session:
        session.add(
            OmnigentAgentProfile(
                profile_id="shared-agent",
                display_name="Shared",
                visibility="workspace",
                state="active",
                active_version=1,
            )
        )
        await session.flush()
        session.add_all(
            OmnigentAgentProfileUsage(
                consumer_type=kind,
                consumer_id=consumer,
                profile_id="shared-agent",
                version=1,
                digest=digest,
                effective_snapshot={"providerProfileRef": SECRET},
            )
            for kind, consumer in (("workflow", RUN), ("checkpoint", "branch-alice"))
        )
        await session.commit()
    path = "/api/omnigent/agent-profiles/shared-agent"

    for owner, consumers in (
        (ALICE, {RUN, "branch-alice"}),
        (BOB, set()),
        (OPERATOR_OWNER_ID, {RUN, "branch-alice"}),
    ):
        usage = await instance.request(owner, "GET", f"{path}/usage")
        assert usage.status_code == 200, usage.text
        assert {item["consumerId"] for item in usage.json()} == consumers

    # A snapshot names the provider profile the run uses.
    for kind, hers, nobodys in (
        ("workflow", RUN, MISSING_RUN),
        ("checkpoint", "branch-alice", "branch-nobody"),
    ):
        answers = []
        for identifier in (hers, nobodys):
            response = await instance.request(
                BOB,
                "POST",
                f"{path}/snapshot",
                json={"consumerType": kind, "consumerId": identifier},
            )
            answers.append((response.status_code, response.text))
        assert answers[0] == answers[1]
        assert answers[0][0] == 403
        own = await instance.request(
            ALICE,
            "POST",
            f"{path}/snapshot",
            json={"consumerType": kind, "consumerId": hers},
        )
        assert own.status_code == 201, own.text


async def test_with_login_off_the_operator_keeps_every_run(instance):
    """Existing installations: whoever an older release recorded, one operator."""

    instance.run = await _launch(instance, ALICE)
    for method, template in ROUTES:
        if method != "GET":
            continue
        hers = await _call(instance, ALICE, method, template)
        operators = await _call(instance, OPERATOR_OWNER_ID, method, template)
        assert operators[0] == hers[0], (method, template, operators)
    assert await _recorded_reads(instance) == []

    binding = await instance.request(
        OPERATOR_OWNER_ID, "GET", f"/api/executions/{RUN}/chat-binding"
    )
    assert binding.json()["readOnly"] is False
    renamed = await instance.request(
        OPERATOR_OWNER_ID,
        "POST",
        f"/api/executions/{RUN}/update",
        json={"updateName": "SetTitle", "title": "Renamed"},
    )
    assert renamed.status_code == 200, renamed.text
