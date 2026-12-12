"""Router tests for preset endpoints."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from api_service.api.routers.presets import (
    _get_catalog_service,
    _get_save_service,
    router,
)
from api_service.auth_providers import get_artifact_access, get_instance_access
from api_service.db.models import Base
from api_service.services.presets.catalog import (
    PresetCatalogService,
    PresetValidationError,
)
from moonmind.config.settings import settings
from tests.artifact_access import access_for_test


def _build_app() -> tuple[TestClient, AsyncMock, AsyncMock]:
    app = FastAPI()
    app.include_router(router)
    catalog = AsyncMock()
    saver = AsyncMock()
    app.dependency_overrides[_get_catalog_service] = lambda: catalog
    app.dependency_overrides[_get_save_service] = lambda: saver
    app.dependency_overrides[get_instance_access] = lambda: None
    app.dependency_overrides[get_artifact_access] = lambda: access_for_test("operator")
    settings.feature_flags.preset_catalog = True
    return TestClient(app, client=("127.0.0.1", 50000)), catalog, saver


def test_list_templates_success() -> None:
    client, catalog, _ = _build_app()
    catalog.list_templates.return_value = [
        {
            "slug": "example",
            "title": "Example",
            "description": "desc",
            "tags": ["demo"],
            "isFavorite": False,
            "recentAppliedAt": None,
            "requiredCapabilities": ["codex"],
            "inputs": [
                {
                    "name": "goal",
                    "label": "Goal",
                    "type": "text",
                    "required": True,
                }
            ],
            "inputSchema": {
                "type": "object",
                "required": ["goal"],
                "properties": {"goal": {"type": "string", "title": "Goal"}},
            },
            "uiSchema": {},
            "defaults": {},
            "releaseStatus": "active",
            "steps": [{"instructions": "do work"}],
            "annotations": {},
            "reviewedBy": None,
            "reviewedAt": None,
        }
    ]

    response = client.get("/api/presets")

    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["slug"] == "example"
    assert item["inputSchema"]["required"] == ["goal"]
    assert item["inputs"][0]["name"] == "goal"
    assert "steps" not in item


def test_list_templates_returns_declared_workflow_publish() -> None:
    client, catalog, _ = _build_app()
    catalog.list_templates.return_value = [
        {
            "slug": "tracker-only",
            "title": "Tracker Only",
            "description": "desc",
            "workflowPublish": {"mode": "none"},
        },
        {
            "slug": "no-policy",
            "title": "No Policy",
            "description": "desc",
        },
    ]

    response = client.get("/api/presets")

    assert response.status_code == 200
    items = {item["slug"]: item for item in response.json()["items"]}
    assert items["tracker-only"]["workflowPublish"] == {"mode": "none"}
    assert items["no-policy"]["workflowPublish"] is None


def test_list_templates_has_no_human_scope_when_omitted() -> None:
    client, catalog, _ = _build_app()
    catalog.list_templates.return_value = []

    response = client.get("/api/presets")

    assert response.status_code == 200
    kwargs = catalog.list_templates.await_args.kwargs
    assert "scope" not in kwargs
    assert "scope_ref" not in kwargs
    assert "user_id" not in kwargs


def test_expand_template_success() -> None:
    client, catalog, _ = _build_app()
    catalog.expand_template.return_value = {
        "steps": [{"id": "tpl:demo:1.0.0:01:abcd1234", "instructions": "do work"}],
        "composition": {
            "slug": "demo",
            "stepIds": ["tpl:demo:1.0.0:01:abcd1234"],
            "includes": [],
        },
        "appliedTemplate": {
            "slug": "demo",
            "inputs": {},
            "stepIds": ["tpl:demo:1.0.0:01:abcd1234"],
            "appliedAt": "2026-02-18T00:00:00+00:00",
        },
        "capabilities": ["codex", "git"],
        "warnings": [],
        "publish": {
            "mode": "none",
            "mergeAutomation": {
                "enabled": True,
                "finishMode": "fix_only",
            },
        },
    }

    response = client.post(
        "/api/presets/demo:expand",
        json={"inputs": {}, "options": {"enforceStepLimit": True}},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["appliedTemplate"]["slug"] == "demo"
    assert payload["composition"]["slug"] == "demo"
    assert payload["capabilities"] == ["codex", "git"]
    assert payload["publish"] == {
        "mode": "none",
        "mergeAutomation": {
            "enabled": True,
            "finishMode": "fix_only",
        },
    }


PLAN_RUN_STEP = {
    "kind": "security-plan-run",
    "planRef": "{{ inputs.plan_ref }}",
    "assessmentRef": "{{ inputs.assessment_ref }}",
    "launchBindings": "{{ inputs.launch_bindings }}",
    "excludedJobs": "{{ inputs.excluded_jobs }}",
    "previousAssessmentRef": "{{ inputs.previous_assessment_ref }}",
}


def _plan_run_preset(steps: list[dict]) -> dict:
    return {
        "slug": "plan-run",
        "title": "Plan run",
        "description": "Runs a retained plan.",
        "releaseStatus": "draft",
        "steps": steps,
    }


def test_a_plan_run_step_keeps_its_selection_through_create_and_detail() -> None:
    client, catalog, _ = _build_app()
    stored = [PLAN_RUN_STEP, {"instructions": "run"}]
    catalog.create_template.return_value = _plan_run_preset(stored)
    catalog.get_template.return_value = _plan_run_preset(stored)

    response = client.post(
        "/api/presets",
        json={
            "title": "Plan run",
            "description": "Runs a retained plan.",
            "steps": stored,
        },
    )

    assert response.status_code == 201
    # The catalog receives exactly the keys a plan-run step names, so its
    # validation sees the selected plan rather than a step without planRef.
    sent = catalog.create_template.await_args.kwargs["steps"]
    assert sent[0] == PLAN_RUN_STEP
    assert "planRef" not in sent[1] and sent[1]["instructions"] == "run"
    for payload in (response.json(), client.get("/api/presets/plan-run").json()):
        plan_run, step = payload["steps"]
        assert {key: plan_run[key] for key in PLAN_RUN_STEP} == PLAN_RUN_STEP
        assert "planRef" not in step


def test_expand_reads_a_plan_with_the_callers_artifact_authority() -> None:
    client, catalog, _ = _build_app()
    catalog.expand_template.return_value = {
        "steps": [],
        "composition": {"slug": "plan-run", "stepIds": [], "includes": []},
        "appliedTemplate": {
            "slug": "plan-run",
            "inputs": {},
            "stepIds": [],
            "appliedAt": "2026-02-18T00:00:00+00:00",
        },
    }

    response = client.post("/api/presets/plan-run:expand", json={"inputs": {}})

    assert response.status_code == 200
    options = catalog.expand_template.await_args.kwargs["options"]
    assert options.artifact_access is not None


@pytest.mark.parametrize(
    ("options", "records_recent_use"),
    [({"preview": True}, False), ({}, True)],
)
def test_view_steps_preview_expands_without_counting_as_a_recent_use(
    options, records_recent_use
) -> None:
    client, catalog, _ = _build_app()
    catalog.expand_template.return_value = {
        "steps": [{"id": "tpl:demo:01:abcd1234", "instructions": "do work"}],
        "appliedTemplate": {
            "slug": "demo",
            "inputs": {},
            "stepIds": ["tpl:demo:01:abcd1234"],
            "appliedAt": "2026-02-18T00:00:00+00:00",
        },
    }

    response = client.post(
        "/api/presets/demo:expand",
        json={
            "inputs": {},
            "context": {"repository": "Moon/Repo", "branch": "feature"},
            "options": options,
        },
    )

    assert response.status_code == 200
    kwargs = catalog.expand_template.await_args.kwargs
    assert kwargs["context"] == {"repository": "Moon/Repo", "branch": "feature"}
    assert kwargs["options"].records_recent_use is records_recent_use


def test_save_from_workflow_success() -> None:
    client, _, saver = _build_app()
    saver.save_from_workflow.return_value = {
        "slug": "saved-template",
        "title": "Saved Template",
        "description": "Saved",
        "tags": [],
        "isFavorite": False,
        "recentAppliedAt": None,
        "requiredCapabilities": [],
        "releaseStatus": "draft",
        "inputs": [],
        "steps": [{"instructions": "run"}],
        "annotations": {},
        "reviewedBy": None,
        "reviewedAt": None,
    }

    response = client.post(
        "/api/presets/save-from-workflow",
        json={
            "title": "Saved Template",
            "description": "Saved",
            "steps": [{"instructions": "run"}],
            "suggestedInputs": [],
            "tags": [],
        },
    )

    assert response.status_code == 201
    assert response.json()["slug"] == "saved-template"


_INCLUDE_ERROR = {
    "path": "steps[1].slug",
    "message": "Preset include target unavailable at root > gone:missing.",
    "code": "preset_include_missing",
    "includePath": ["root", "gone:missing"],
    "recoverable": True,
}


@pytest.mark.parametrize(
    ("path", "service_method"),
    [
        ("/api/presets", "create_template"),
        ("/api/presets/save-from-workflow", "save_from_workflow"),
    ],
)
def test_authoring_validation_errors_keep_structured_diagnostics(
    path: str, service_method: str
) -> None:
    client, catalog, saver = _build_app()
    service = catalog if service_method == "create_template" else saver
    getattr(service, service_method).side_effect = PresetValidationError(
        _INCLUDE_ERROR["message"], errors=[_INCLUDE_ERROR]
    )

    response = client.post(
        path,
        json={"title": "Root", "description": "Root", "steps": [{"instructions": "x"}]},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "template_validation_error",
        "message": _INCLUDE_ERROR["message"],
        "errors": [_INCLUDE_ERROR],
    }


@pytest.fixture
def catalog_client(tmp_path, monkeypatch):
    app = FastAPI()
    app.include_router(router)

    async def real_catalog():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/presets.db")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with AsyncSession(engine, expire_on_commit=False) as session:
                yield PresetCatalogService(session)
        finally:
            await engine.dispose()

    app.dependency_overrides[_get_catalog_service] = real_catalog
    app.dependency_overrides[get_instance_access] = lambda: None
    app.dependency_overrides[get_artifact_access] = lambda: access_for_test("operator")
    monkeypatch.setattr(settings.feature_flags, "preset_catalog", True)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        yield client


def test_create_preset_returns_reference_errors_from_the_catalog(catalog_client) -> None:
    client = catalog_client
    response = client.post(
        "/api/presets",
        json={
            "title": "Broken Root",
            "description": "Names what does not exist",
            "steps": [
                {"instructions": "Work", "skill": {"id": "no-such-skill"}},
                {
                    "type": "tool",
                    "instructions": "Fetch",
                    "tool": {"id": "no.such_tool", "inputs": {"key": "MM-1"}},
                },
            ],
        },
    )

    assert response.status_code == 422
    errors = response.json()["detail"]["errors"]
    assert [(error["path"], error["code"]) for error in errors] == [
        ("steps[0].skill.id", "skill_not_found"),
        ("steps[1].tool.id", "tool_not_found"),
    ]
    assert client.get("/api/presets").json()["items"] == []


def test_published_action_is_selectable_and_invalid_includes_are_not(catalog_client):
    client = catalog_client
    definition = {
        "slug": "review-docs",
        "title": "Review docs",
        "description": "Review and list documents.",
        "releaseStatus": "active",
        "inputs": [
            {"name": "directory", "label": "Directory", "type": "text", "required": True}
        ],
        "steps": [
            {
                "title": "Review scope",
                "instructions": "Review {{ inputs.directory }}.",
                "skill": {
                    "id": "document-health-review",
                    "args": {"target_scope": "{{ inputs.directory }}"},
                },
            },
            {
                "title": "List documents",
                "type": "tool",
                "instructions": "List documents.",
                "tool": {
                    "id": "document.discover",
                    "inputs": {"directory": "{{ inputs.directory }}"},
                },
            },
        ],
    }
    created = client.post("/api/presets", json=definition)
    assert created.status_code == 201, created.text
    for slug, child, code in [
        ("broken", "missing-child", "preset_include_missing"),
        ("cycle", "cycle", "preset_include_cycle"),
    ]:
        rejected = client.post(
            "/api/presets",
            json={
                **definition,
                "slug": slug,
                "title": slug,
                "steps": [{"kind": "include", "alias": "nested", "slug": child}],
            },
        )
        assert rejected.status_code == 422, rejected.text
        [error] = rejected.json()["detail"]["errors"]
        assert error["path"] == "steps[0].slug"
        assert error["code"] == code
        assert error["includePath"] == [slug, f"nested:{child}"]
    [selected] = client.get("/api/presets").json()["items"]
    assert selected["slug"] == "review-docs"
    detail = client.get(f"/api/presets/{selected['slug']}").json()
    assert detail["presetDigest"] == selected["presetDigest"]
    expanded = client.post(
        f"/api/presets/{selected['slug']}:expand",
        json={"inputs": {"directory": "docs/UI"}, "context": {"branch": "feature/docs"}},
    )
    assert expanded.status_code == 200, expanded.text
    # Compare the catalog's real output with the concrete Action submitted
    # by Create. Each expansion owns its timestamp and definition digest.
    submitted = json.loads(
        Path("frontend/src/runtime/fixtures/action-submission.json").read_text()
    )["tasks"]["preset"]
    result = expanded.json()
    application = result["appliedTemplate"]
    assert application["presetDigest"] == selected["presetDigest"]
    assert application["inputs"] == submitted["appliedStepTemplates"][0]["inputs"]
    assert application["stepIds"] == [step["id"] for step in submitted["steps"]]
    skill, tool = result["steps"]
    for step, authored in zip(result["steps"], submitted["steps"], strict=True):
        assert step["type"] == authored["type"]
        assert step["instructions"] == authored["instructions"]
        assert step["source"] == {
            **authored["source"],
            "presetDigest": selected["presetDigest"],
        }
    assert skill["skill"]["id"] == submitted["steps"][0]["skill"]["id"]
    assert skill["skill"]["args"] == submitted["steps"][0]["skill"]["inputs"]
    assert tool["tool"]["id"] == submitted["steps"][1]["tool"]["id"]
    assert tool["tool"]["inputs"] == submitted["steps"][1]["tool"]["inputs"]


def test_list_templates_returns_404_when_catalog_disabled() -> None:
    client, _, _ = _build_app()
    settings.feature_flags.preset_catalog = False

    try:
        response = client.get("/api/presets")
    finally:
        settings.feature_flags.preset_catalog = True

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "preset_catalog_disabled"


@pytest.mark.parametrize("key", ["scope", "scopeRef", "scope_ref"])
@pytest.mark.parametrize("method,path", [
    ("GET", "/api/presets"),
    ("GET", "/api/presets/demo"),
    ("POST", "/api/presets"),
    ("POST", "/api/presets/save-from-workflow"),
    ("POST", "/api/presets/demo:expand"),
    ("PUT", "/api/presets/demo/review"),
    ("DELETE", "/api/presets/demo"),
])
def test_retired_scope_query_is_rejected_before_catalog_use(key, method, path):
    client, catalog, saver = _build_app()

    response = client.request(method, path, params={key: ""}, json={})

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "legacy_preset_requires_refresh"
    assert not catalog.mock_calls
    assert not saver.mock_calls


@pytest.mark.parametrize("peer", ["127.0.0.1", "203.0.113.9"])
def test_presets_keep_account_free_local_admission_without_loading_user(
    monkeypatch, peer
):
    from api_service.db.base import get_async_session

    app = FastAPI()
    app.include_router(router)
    catalog = AsyncMock()
    catalog.list_templates.return_value = []
    app.dependency_overrides[_get_catalog_service] = lambda: catalog

    def session_provider() -> object:
        # Admission may only end its own probe transaction; nothing loads a user.
        return SimpleNamespace(in_transaction=lambda: False, rollback=AsyncMock())

    app.dependency_overrides[get_async_session] = session_provider
    from api_service.services import single_user_conversion
    monkeypatch.setattr(single_user_conversion, "completed_guarded_upgrade", AsyncMock(return_value=object()))
    monkeypatch.setattr(settings.feature_flags, "preset_catalog", True)
    response = TestClient(app, base_url="http://localhost", client=(peer, 50000)).get(
        "/api/presets"
    )
    assert response.status_code == (200 if peer == "127.0.0.1" else 401)
    if peer == "127.0.0.1":
        catalog.list_templates.assert_awaited_once()
    else:
        catalog.list_templates.assert_not_awaited()
