"""The two-owner rehearsal's checks against the real API, database and Temporal.

``tools/first_run_journey_3938.sh --two-owners`` runs these same phases on an
upgraded Compose stack. Here they drive the production routes over HTTP with the
rehearsal's own owner selection; only the workflow body is a stand-in.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
from types import SimpleNamespace

import pytest
import pytest_asyncio
import uvicorn
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from temporalio import workflow
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from api_service import auth_providers, operator_admission
from api_service.api.routers import executions as executions_router
from api_service.api.routers import provider_profiles as provider_profiles_router
from api_service.api.routers import recurring_workflows as recurring_router
from api_service.db import base as db_base
from api_service.db.models import Base, OmnigentAgentProfile
from api_service.main import app
from api_service.services import single_user_conversion
from api_service.services.omnigent_policies import seed_bootstrap_policies
from api_service.services.omnigent_agent_bootstrap_service import (
    CODEX_API_KEY_BUILTIN_PROFILE_ID, reconcile_bootstrap_agent_profile,
)
from moonmind.config.settings import settings
from moonmind.security import run_access
from moonmind.security.resource_owner import OPERATOR_OWNER_ID
from moonmind.workflows.temporal.activity_catalog import publication_task_queue
from moonmind.workflows.temporal.client import (
    MOONMIND_TEMPORAL_DATA_CONVERTER,
    TemporalClientAdapter,
)
from tests.integration.workflows.temporal.workflows.test_merge_automation_full_topology import (
    _register_search_attributes,
)
from tests.unit.services.test_default_omnigent_launch_authority import (
    _OPENCODE_HOST_IMAGE_REF,
    _SERVER_IMAGE_REF,
    _seed_default_deployment,
)
from tests.unit.services.test_omnigent_execution_plan_service import (
    _configure_ready_host_image_pair,
)
from tools import single_user_journey_checks as journey
from tools import two_owner_journey_api as launcher
from tools import two_owner_journey_launches as launch_reader

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]


@workflow.defn(name="MoonMind.UserWorkflow")
class HeldRun:
    """A run that stays open until someone who may cancels it."""

    @workflow.run
    async def run(self, _payload: dict) -> dict:
        await workflow.wait_condition(lambda: False)
        return {}


@pytest_asyncio.fixture
async def stack(control_plane_postgres_url, tmp_path, monkeypatch):
    engine = create_async_engine(control_plane_postgres_url)
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(db_base, "DATABASE_URL", control_plane_postgres_url)
    monkeypatch.setattr(db_base, "engine", engine)
    for module in (db_base, executions_router):
        monkeypatch.setattr(module, "async_session_maker", maker)
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path / "agent_jobs"))
    monkeypatch.setattr(settings.workflow, "temporal_artifact_backend", "local_fs")
    monkeypatch.setattr(
        settings.workflow, "temporal_artifact_root", str(tmp_path / "artifacts")
    )

    async def resolve_image(image):
        return _SERVER_IMAGE_REF if "server" in image else _OPENCODE_HOST_IMAGE_REF

    # Publish the conversion as startup does. Every request rechecks it, so the
    # work each owner saves must keep the instance admitted.
    monkeypatch.setenv("AUTH_PROVIDER", "disabled")
    monkeypatch.delenv("DEFAULT_USER_ID", raising=False)
    async with maker() as session:
        conversion = await single_user_conversion.run_guarded_upgrade(
            session, operator_authorized=True
        )
        assert conversion.published, conversion.to_sanitized_dict()

    async with maker() as session:
        # The real deployment observes both stock agents. The ownership
        # rehearsal now uses synthetic Codex API keys instead of OpenCode, so
        # its compatible managed Agent Profile must exist too. Without it the
        # API legitimately routes to direct Codex, which has no frozen snapshot.
        await _seed_default_deployment(session, monkeypatch, include_codex=True)
        await seed_bootstrap_policies(session, image_resolver=resolve_image)
        await session.commit()
        await reconcile_bootstrap_agent_profile(
            session, env={}, inventory=[
                {"id": "opencode-native-ui", "name": "opencode-native-ui",
                 "version": "1", "harness": "opencode-native", "capabilities": []},
                {"id": "codex-native-ui", "name": "codex-native-ui",
                 "version": "1", "harness": "codex-native", "capabilities": ["session.start"]},
            ],
        )
        assert await session.get(OmnigentAgentProfile, CODEX_API_KEY_BUILTIN_PROFILE_ID) is not None
    _configure_ready_host_image_pair(monkeypatch)
    monkeypatch.setenv("MOONMIND_OMNIGENT_GENERIC_CODEX_QUALIFIED", "true")
    monkeypatch.setenv("OMNIGENT_IMAGE_REF", _SERVER_IMAGE_REF)

    monkeypatch.setattr(
        auth_providers,
        "require_operator",
        launcher.select_owner(operator_admission.require_operator),
    )
    overrides = dict(app.dependency_overrides)
    async with await WorkflowEnvironment.start_local(
        data_converter=MOONMIND_TEMPORAL_DATA_CONVERTER
    ) as env:
        await _register_search_attributes(env)
        adapter = TemporalClientAdapter(client=env.client)
        monkeypatch.setattr(run_access, "_temporal", lambda: adapter)
        app.dependency_overrides.clear()
        for module in (executions_router, provider_profiles_router, recurring_router):
            app.dependency_overrides[module.get_temporal_client_adapter] = (
                lambda: adapter
            )
        server = uvicorn.Server(
            uvicorn.Config(
                app, host="127.0.0.1", port=0, lifespan="off", log_level="warning"
            )
        )
        serving = asyncio.create_task(server.serve())
        async with Worker(
            env.client,
            task_queue=publication_task_queue(
                settings.temporal.user_workflow_v2_task_queue
            ),
            workflows=[HeldRun],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            while not server.started:
                await asyncio.sleep(0.05)
            port = server.servers[0].sockets[0].getsockname()[1]
            try:
                yield SimpleNamespace(
                    base=f"http://127.0.0.1:{port}",
                    state=tmp_path / "state.json",
                    adapter=adapter,
                    serve_single_operator=lambda: monkeypatch.setattr(
                        auth_providers,
                        "require_operator",
                        operator_admission.require_operator,
                    ),
                )
            finally:
                server.should_exit = True
                await serving
                app.dependency_overrides.clear()
                app.dependency_overrides.update(overrides)
    await engine.dispose()


async def _check(stack, phase: str, *extra: str) -> str:
    """Run one phase the way the rehearsal does; return why it failed, if it did."""

    errors = io.StringIO()
    with contextlib.redirect_stderr(errors):
        failed = await asyncio.to_thread(
            journey.main,
            [
                phase,
                "--api-base",
                stack.base,
                "--state-file",
                str(stack.state),
                "--timeout",
                "40",
                *extra,
            ],
        )
    failures = [line for line in errors.getvalue().splitlines() if "FAILED" in line]
    assert bool(failures) == bool(failed), errors.getvalue()
    return "".join(failures)


async def _check_launches(stack) -> str:
    works = journey.owned_works(json.loads(stack.state.read_text()))
    runs = [
        (run["workflowId"], run["temporalRunId"])
        for _, work in works
        for run in work["runs"]
    ]
    launches = stack.state.with_name("launches.json")
    launches.write_text(
        json.dumps(await launch_reader.read_launches(stack.adapter, runs))
    )
    return await _check(stack, "owned_launches", "--launches", str(launches))


@pytest_asyncio.fixture
async def saved(stack):
    """One operator's work, saved and launched before anyone else exists."""

    api = journey.Api(stack.base)
    work = await asyncio.to_thread(journey.save_owned_work, api, timeout=40)
    stack.state.write_text(json.dumps({"ownedWork": work}))
    return work


async def test_each_owner_reaches_only_their_own_work(stack, saved):
    for phase in ("owned_work_retained", "owned_schedule", "two_owners"):
        assert await _check(stack, phase) == ""
    assert await _check_launches(stack) == ""
    state = json.loads(stack.state.read_text())
    assert len(state["ownedWork"]["runs"]) == 2
    assert set(state["owners"]) == {"second", "third"}

    # The rehearsal then restarts the API with its ordinary command.
    assert "HTTP 404" in await _check(stack, "owner_selection_off")
    stack.serve_single_operator()
    assert await _check(stack, "owner_selection_off") == ""


async def test_every_request_refused_to_others_works_for_its_owner(stack, saved):
    """Otherwise a malformed request would look like a refusal to everyone."""

    def send() -> dict[tuple[str, str], tuple[int, str]]:
        api = journey.Api(stack.base)
        answers = {}
        for value, _, method, path, body in journey.foreign_requests(saved, runs=True):
            status, payload = api.request(
                method,
                path.replace("{id}", journey.quote(value)),
                body=json.loads(json.dumps(body).replace("{id}", value)),
                expect=tuple(range(200, 600)),
            )
            if status >= 400:
                answers[method, path] = (status, payload.decode())
        return answers

    ((route, (status, reason)),) = (await asyncio.to_thread(send)).items()
    assert route == ("DELETE", "/api/v1/secrets/{id}")
    assert status == 409 and "is referenced by 1 consumer" in reason


async def test_the_ordinary_api_cannot_pass_as_two_owners(stack, saved):
    stack.serve_single_operator()
    assert "does not select owners" in await _check(stack, "two_owners")


@pytest.mark.parametrize(
    ("module", "name", "leaked"),
    [
        (executions_router, "may_access_run", "/api/executions/{id}"),
        (recurring_router, "admitted_owner_id", "/api/recurring-workflows"),
        (provider_profiles_router, "admitted_owner_id", "/api/v1/provider-profiles"),
    ],
)
async def test_one_route_that_forgets_the_owner_fails_the_rehearsal(
    stack, saved, monkeypatch, module, name, leaked
):
    async def anyone(*_args, **_kwargs):
        return True

    monkeypatch.setattr(
        module,
        name,
        anyone if name == "may_access_run" else lambda _user: OPERATOR_OWNER_ID,
    )
    failure = await _check(stack, "two_owners")
    assert "second" in failure and "operator's" in failure and leaked in failure


async def test_work_changed_by_an_upgrade_fails_the_rehearsal(stack, saved):
    api = journey.Api(stack.base)
    path = f"/api/recurring-workflows/{saved['definitionId']}"
    definition = await asyncio.to_thread(api.json, "GET", path)
    await asyncio.to_thread(
        api.json,
        "PATCH",
        path,
        body={"version": definition["version"], "enabled": False},
    )
    failure = await _check(stack, "owned_work_retained")
    assert "owned work changed" in failure and '"schedule"' in failure

    state = json.loads(stack.state.read_text())
    state["ownedWork"]["connectionId"] = "another-connection"
    stack.state.write_text(json.dumps(state))
    assert "expected" in await _check_launches(stack)
