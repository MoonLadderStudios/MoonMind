"""The schedule conversion endpoints: start or reattach, then read the answer."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from api_service.api.routers import executions
from api_service.auth_providers import get_artifact_access, get_instance_access
from api_service.db.base import get_async_session
from api_service.db.models import MoonMindWorkflowState, TemporalExecutionCloseStatus
from moonmind.provider_profiles.model_families import first_party_family_tier_template
from moonmind.security.operator_admission import OperatorAdmission
from moonmind.workflows.recurring import schedule_conversion as conversion
from tests.artifact_access import access_for_test
from tests.helpers.execution_api import _build_execution_record

LA = "America/Los_Angeles"
REQUEST = {
    "requestId": "req-0001-abcdef",
    "text": "Every weekday at 9am",
    "timezone": LA,
}


def _profile(**overrides) -> SimpleNamespace:
    tiers, _ = first_party_family_tier_template("claude_code", "anthropic")
    fields = {
        "profile_id": "claude-main",
        "runtime_id": "claude_code",
        "provider_id": "anthropic",
        "enabled": True,
        "auth_state": "connected",
        "default_model": None,
        "default_effort": None,
        "model_tiers": tiers,
        "default_model_tier": 2,
        "model_catalog_evidence_json": None,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _conversion_record(*, state=MoonMindWorkflowState.EXECUTING, close_status=None):
    request = conversion.ScheduleConversionRequest.model_validate(REQUEST)
    selection = conversion.select_small_model(_profile())
    record = _build_execution_record(state=state)
    record.workflow_id = "mm:conversion"
    record.close_status = close_status
    record.parameters = {
        "workflow": conversion.conversion_workflow_payload(request, selection)[
            "workflow"
        ],
        "reportOutput": {"enabled": True, "reportType": "schedule_conversion"},
    }
    return record


@pytest.fixture
def api(monkeypatch):
    app = FastAPI()
    app.include_router(executions.router)
    operator = OperatorAdmission(via="loopback")
    app.dependency_overrides[get_instance_access] = lambda: operator
    app.dependency_overrides[get_artifact_access] = lambda: access_for_test("operator")
    service = AsyncMock()
    service.find_create_execution.return_value = None
    app.dependency_overrides[executions._get_service] = lambda: service
    app.dependency_overrides[get_async_session] = lambda: SimpleNamespace(
        get=AsyncMock(return_value=None)
    )
    admitted = executions._serialize_execution(_conversion_record())
    create = AsyncMock(return_value=admitted)
    monkeypatch.setattr(executions, "create_execution", create)
    load = AsyncMock(return_value=_profile())
    monkeypatch.setattr(executions, "load_provider_profile_for_runtime", load)
    default_profile = AsyncMock(return_value=_profile(profile_id="claude-default"))
    monkeypatch.setattr(
        executions, "_load_default_provider_profile_for_runtime", default_profile
    )
    defaults = SimpleNamespace(provider_profile_ref=None)

    class Catalog:
        def __init__(self, session):
            pass

        async def workflow_creation_defaults(self):
            return defaults

    monkeypatch.setattr(
        "api_service.services.settings_catalog.SettingsCatalogService", Catalog
    )
    route = AsyncMock(return_value="omnigent")
    monkeypatch.setattr(
        "api_service.services.profile_execution_selection.profile_route_runtime",
        route,
    )
    mismatch = AsyncMock(return_value=None)
    monkeypatch.setattr(executions, "_admitted_conversion_mismatch", mismatch)
    artifacts = AsyncMock()
    monkeypatch.setattr(
        executions, "get_temporal_artifact_service", lambda *_a, **_k: artifacts
    )
    return SimpleNamespace(
        app=app,
        service=service,
        create=create,
        load=load,
        default_profile=default_profile,
        defaults=defaults,
        route=route,
        mismatch=mismatch,
        artifacts=artifacts,
    )


async def _call(app, method, url, **kwargs):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.request(method, url, **kwargs)


async def _convert(api, **overrides):
    return await _call(
        api.app,
        "POST",
        "/api/executions/schedule-conversions",
        json={**REQUEST, **overrides},
    )


@pytest.mark.asyncio
async def test_valid_cron_is_returned_without_starting_a_run(api):
    response = await _convert(api, text="0 9 * * 1-5")

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ok"
    assert response.json()["cron"] == "0 9 * * 1-5"
    assert response.json()["timezone"] == LA
    api.service.find_create_execution.assert_not_awaited()
    api.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_convert_starts_one_helper_run_for_the_selected_profile(api):
    response = await _convert(api, profileId="claude-main")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "pending"
    assert body["execution"]["workflowId"] == "mm:conversion"
    assert body["deadlineSeconds"] == conversion.CONVERSION_CLIENT_DEADLINE_SECONDS
    assert api.load.await_args.kwargs["profile_id"] == "claude-main"
    submitted = api.create.await_args.kwargs["payload"]["payload"]
    assert submitted["idempotencyKey"] == conversion.conversion_identity(
        conversion.ScheduleConversionRequest.model_validate(
            {**REQUEST, "profileId": "claude-main"}
        )
    )
    assert submitted["workflow"]["runtime"]["providerProfileRef"] == "claude-main"
    assert submitted["workflow"]["runtime"]["model"].startswith("claude-haiku-")
    assert submitted["omnigent"] == {"session": {"toolAccess": "none"}}
    api.mismatch.assert_awaited_once()


@pytest.mark.asyncio
async def test_omitted_profile_uses_the_configured_default_then_claude_default(api):
    api.defaults.provider_profile_ref = "configured-default"
    await _convert(api)
    assert api.load.await_args.kwargs["profile_id"] == "configured-default"

    api.defaults.provider_profile_ref = None
    api.load.reset_mock()
    response = await _convert(api)
    api.load.assert_not_awaited()
    api.default_profile.assert_awaited_once()
    assert response.json()["status"] == "pending"
    runtime = api.create.await_args.kwargs["payload"]["payload"]["workflow"]["runtime"]
    assert runtime["providerProfileRef"] == "claude-default"


@pytest.mark.asyncio
async def test_a_retried_convert_reattaches_before_any_resolution(api):
    existing = _conversion_record()
    api.service.find_create_execution.return_value = existing
    api.service.describe_execution.return_value = existing
    api.service.ensure_create_started.return_value = existing

    response = await _convert(api)

    assert response.json()["status"] == "pending"
    assert response.json()["execution"]["workflowId"] == "mm:conversion"
    api.create.assert_not_awaited()
    api.load.assert_not_awaited()
    api.default_profile.assert_not_awaited()
    api.service.ensure_create_started.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profile", "route", "message"),
    [
        (
            _profile(runtime_id="codex_cli", provider_id="openai"),
            "omnigent",
            "Claude Code",
        ),
        (_profile(model_tiers=[]), "omnigent", "no Haiku or Luna"),
        (_profile(), "claude_code", "launches directly"),
    ],
)
async def test_unavailable_small_model_route_never_starts_a_run(
    api, profile, route, message
):
    api.load.return_value = profile
    api.route.return_value = route

    response = await _convert(api, profileId="claude-main")

    assert response.status_code == 200
    assert response.json()["status"] == "unavailable"
    assert message in response.json()["message"]
    api.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_profile_is_unavailable(api):
    api.load.side_effect = executions.ProviderProfileNotFoundError("missing")

    response = await _convert(api, profileId="missing")

    assert response.json() == {**response.json(), "status": "unavailable"}
    assert "was not found" in response.json()["message"]


@pytest.mark.asyncio
async def test_an_admitted_plan_that_differs_is_canceled_and_unavailable(api):
    api.mismatch.return_value = "it was admitted with claude-opus-5-5"

    response = await _convert(api)

    body = response.json()
    assert body["status"] == "unavailable"
    assert "claude-opus-5-5" in body["message"] and "canceled" in body["message"]
    api.service.cancel_execution.assert_awaited_once()
    assert api.service.cancel_execution.await_args.kwargs["workflow_id"] == (
        "mm:conversion"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selected", "admitted", "mismatch"),
    [
        ("anthropic/claude-haiku-5-5", "anthropic/claude-haiku-5-5", None),
        ("anthropic/claude-haiku-5-5", "claude-haiku-5-5", None),
        ("claude-haiku-5-5", "anthropic/claude-haiku-5-5", None),
        (
            "anthropic/claude-haiku-5-5",
            "anthropic/claude-opus-5-5",
            "it was admitted with claude-opus-5-5",
        ),
    ],
)
async def test_admitted_model_is_compared_with_the_selection_alike(
    monkeypatch, selected, admitted, mismatch
):
    plan = SimpleNamespace(
        harnessId="claude-native",
        modelConfig=SimpleNamespace(qualifiedId=admitted),
    )
    monkeypatch.setattr(
        "api_service.services.assessment_model_delivery._source_plan",
        AsyncMock(return_value=SimpleNamespace(payload=plan)),
    )
    monkeypatch.setattr(
        executions, "get_temporal_artifact_service", lambda *_a, **_k: AsyncMock()
    )

    result = await executions._admitted_conversion_mismatch(
        admitted=SimpleNamespace(workflow_id="mm:conversion"),
        selection=SimpleNamespace(model=selected),
        session=SimpleNamespace(get=AsyncMock(return_value=object())),
        access=access_for_test("operator"),
    )

    assert result == mismatch


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"text": "x" * 1001},
        {"text": ""},
        {"timezone": "Mars/Olympus"},
        {"requestId": "short"},
        {"model": "claude-opus-5-5"},
    ],
)
async def test_invalid_requests_are_rejected_before_any_work(api, overrides):
    response = await _convert(api, **overrides)

    assert response.status_code == 422
    api.create.assert_not_awaited()


def _report(api, body: bytes, *, size: int | None = None):
    report = SimpleNamespace(
        artifact_id="art_report",
        status=executions.TemporalArtifactStatus.COMPLETE,
        size_bytes=len(body),
    )
    preview = SimpleNamespace(
        artifact_id="art_preview", size_bytes=len(body) if size is None else size
    )
    api.artifacts.list_for_execution.return_value = [report]
    api.artifacts.get_metadata.return_value = (
        report,
        [],
        False,
        SimpleNamespace(default_read_ref=preview),
    )
    api.artifacts.read.return_value = (preview, body)


async def _result(api, record):
    api.service.describe_execution.return_value = record
    return await _call(
        api.app, "GET", f"/api/executions/{record.workflow_id}/schedule-conversion"
    )


def _completed():
    return _conversion_record(
        state=MoonMindWorkflowState.COMPLETED,
        close_status=TemporalExecutionCloseStatus.COMPLETED,
    )


@pytest.mark.asyncio
async def test_completed_run_returns_the_validated_answer(api):
    answer = {"status": "ok", "cron": "0 9 * * 1-5", "timezone": LA}
    _report(api, f"# Schedule conversion\n\n{json.dumps(answer)}\n".encode())

    response = await _result(api, _completed())

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["status"], body["cron"], body["timezone"]) == ("ok", "0 9 * * 1-5", LA)
    assert body["execution"]["workflowId"] == "mm:conversion"
    diagnostics = body["diagnostics"]
    assert diagnostics["model"].startswith("claude-haiku-")
    assert diagnostics["maxAgentAttempts"] == 1
    assert "elapsedMs" in diagnostics and "usage" in diagnostics
    # Only the policy's readable copy is read.
    assert api.artifacts.read.await_args.kwargs["artifact_id"] == "art_preview"


@pytest.mark.asyncio
async def test_clarification_is_returned_without_a_schedule(api):
    answer = {"status": "needs_clarification", "question": "9am or 9pm?"}
    _report(api, json.dumps(answer).encode())

    body = (await _result(api, _completed())).json()

    assert body["status"] == "needs_clarification"
    assert body["question"] == "9am or 9pm?"
    assert body["cron"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "size", "message"),
    [
        (b"Every weekday at nine.", None, "not one JSON object"),
        (
            b'{"status":"ok","cron":"0 9 * * *","timezone":"Etc/UTC"}',
            None,
            "fixed offset",
        ),
        (b"{}", 100_000, "larger"),
    ],
)
async def test_unusable_answers_fail_without_a_schedule(api, body, size, message):
    _report(api, body, size=size)

    result = (await _result(api, _completed())).json()

    assert result["status"] == "failed"
    assert message in result["message"]
    assert result["cron"] is None


@pytest.mark.asyncio
async def test_missing_answer_fails(api):
    api.artifacts.list_for_execution.return_value = []

    result = (await _result(api, _completed())).json()

    assert result["status"] == "failed"
    assert "saved no answer" in result["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "close_status", "status"),
    [
        (MoonMindWorkflowState.EXECUTING, None, "pending"),
        (
            MoonMindWorkflowState.FAILED,
            TemporalExecutionCloseStatus.FAILED,
            "failed",
        ),
        (
            MoonMindWorkflowState.CANCELED,
            TemporalExecutionCloseStatus.CANCELED,
            "failed",
        ),
    ],
)
async def test_unfinished_and_failed_runs_report_their_state(
    api, state, close_status, status
):
    record = _conversion_record(state=state, close_status=close_status)

    result = (await _result(api, record)).json()

    assert result["status"] == status
    assert result["cron"] is None
    api.artifacts.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_runs_are_not_conversion_results(api):
    record = _completed()
    record.parameters = {"workflow": {"title": "Ordinary run"}}

    response = await _result(api, record)

    # Its reader learns it is not a conversion, unlike a run nobody has.
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "schedule_conversion_not_found"


def test_conversion_answers_are_not_asked_for_a_prose_report():
    assert (
        executions._report_output_instruction(
            {"enabled": True, "reportType": "schedule_conversion"}
        )
        == ""
    )
    assert "report output contract" in executions._report_output_instruction(
        {"enabled": True, "reportType": "agent_run_report"}
    )
