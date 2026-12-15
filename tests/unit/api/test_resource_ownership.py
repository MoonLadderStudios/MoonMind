"""Two owners of one MoonMind reach only their own credentials and schedules.

Requests run through the mounted app and its real admission dependency. Only
the admission decision is replaced, because sign-in does not exist yet.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service import auth_providers
from api_service.api.routers import executions as executions_router
from api_service.api.routers import provider_profiles as provider_profiles_router
from api_service.api.routers import recurring_workflows as recurring_router
from api_service.api.routers.omnigent_bridge import (
    _get_bridge_proxy,
    _require_bridge_enabled,
)
from api_service.db import base as db_base
from api_service.db.models import (
    Base,
    ManagedAgentOAuthSession,
    ManagedAgentProviderProfile,
    ManagedSecret,
    OAuthSessionStatus,
    OmnigentAgentProfile,
    OmnigentAgentProfileUsage,
    ProviderCredentialSource,
    RecurringWorkflowDefinition,
    RepositoryConnectionRecord,
    SettingsOverride,
)
from api_service.main import app
from api_service.services import single_user_conversion
from moonmind.security.acting_owner import acting_owner
from moonmind.security.operator_admission import OperatorAdmission
from moonmind.security.resource_owner import OPERATOR_OWNER_ID
from moonmind.workflows.temporal.runtime.providers.registry import get_provider_default

pytestmark = pytest.mark.asyncio

ALICE = str(uuid4())
BOB = str(uuid4())
TARGET = {
    "workflowType": "MoonMind.UserWorkflow",
    "initialParameters": {
        "targetRuntime": "claude_code",
        "workflow": {"instructions": "Check the build."},
    },
}


@pytest_asyncio.fixture
async def instance(tmp_path, monkeypatch):
    url = f"sqlite+aiosqlite:///{tmp_path}/owners.db"
    engine = create_async_engine(url, future=True)
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(db_base, "DATABASE_URL", url)
    monkeypatch.setattr(db_base, "engine", engine)
    monkeypatch.setattr(db_base, "async_session_maker", maker)

    caller = {"owner": ALICE}

    async def admit(_request):
        return OperatorAdmission(via="loopback", owner_id=caller["owner"])

    async def converted(_session):
        return SimpleNamespace()

    monkeypatch.setattr(auth_providers, "require_operator", admit)
    monkeypatch.setattr(single_user_conversion, "completed_guarded_upgrade", converted)
    monkeypatch.setattr(
        "moonmind.auth.github_app_setup._deployment_git_client_policy",
        lambda: {
            "pinnedVersion": "2.46.0",
            "toolBundleRef": "repository-client:git-system",
            "executableSha256": "sha256:git",
        },
    )

    temporal = AsyncMock()
    temporal.get_client.return_value = MagicMock()
    temporal.resolve_workflow_task_queue = MagicMock(return_value="mm.workflow")
    overrides = dict(app.dependency_overrides)
    app.dependency_overrides.clear()
    for dependency in (
        provider_profiles_router.get_temporal_client_adapter,
        recurring_router.get_temporal_client_adapter,
    ):
        app.dependency_overrides[dependency] = lambda: temporal

    async def request(owner: str, method: str, path: str, **kwargs):
        caller["owner"] = owner
        return await client.request(method, path, **kwargs)

    # Each request resolves its own owner; nothing carries over between them.
    with acting_owner(OPERATOR_OWNER_ID):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            yield SimpleNamespace(request=request, maker=maker, temporal=temporal)
    app.dependency_overrides.clear()
    app.dependency_overrides.update(overrides)
    await engine.dispose()


async def _create_secret(instance, owner: str, slug: str, value: str) -> None:
    response = await instance.request(
        owner, "POST", "/api/v1/secrets", json={"slug": slug, "plaintext": value}
    )
    assert response.status_code == 201, response.text


async def _create_connection(instance, owner: str) -> str:
    response = await instance.request(
        owner,
        "POST",
        "/api/v1/repository-connections/pat",
        json={
            "requestId": "create-team",
            "connectionId": "team",
            "displayName": "Team",
            "githubOwner": "example",
            "token": "github_pat_" + owner.replace("-", "")[:30] + "A" * 10,
            "allowedOperations": ["read"],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _create_profile(instance, owner: str, **values) -> str:
    body = {
        "profile_id": "claude-main",
        "runtime_id": "claude_code",
        "provider_id": "anthropic",
        "authentication_method": "api_key",
        "is_default": True,
        **values,
    }
    body["preset_version"] = (
        provider_profiles_router.get_provider_profile_creation_preset(
            runtime_id=body["runtime_id"],
            provider_id=body["provider_id"],
            authentication_method=provider_profiles_router.ProviderProfileAuthenticationMethod(
                body["authentication_method"]
            ),
        ).version
    )
    response = await instance.request(
        owner, "POST", "/api/v1/provider-profiles", json=body
    )
    assert response.status_code == 201, response.text
    return response.json()["profile_id"]


async def _connect_profile(instance, monkeypatch, owner: str, profile_id: str) -> None:
    """Store the owner's own key through the setup route, as their default."""

    async def accepted(_provider_id, _api_key):
        return None

    async def idle_profile():
        yield SimpleNamespace(lease=SimpleNamespace(lease_id="test-lease"))

    monkeypatch.setattr(provider_profiles_router, "validate_provider_api_key", accepted)
    guard = provider_profiles_router._credential_validation_guard
    app.dependency_overrides[guard] = idle_profile
    try:
        response = await instance.request(
            owner,
            "POST",
            f"/api/v1/provider-profiles/{profile_id}/credentials/api-key",
            json={"api_key": "sk-ant-" + owner, "make_default": True},
        )
    finally:
        del app.dependency_overrides[guard]
    assert response.status_code == 200, response.text


async def _create_schedule(instance, owner: str) -> str:
    response = await instance.request(
        owner,
        "POST",
        "/api/recurring-workflows",
        json={"name": "Nightly", "cron": "0 3 * * *", "target": TARGET},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _create_sign_in(instance, profile_id: str, owner: str) -> str:
    session_id = f"oauth-{uuid4().hex}"
    async with instance.maker() as session:
        session.add(
            ManagedAgentOAuthSession(
                session_id=session_id,
                runtime_id="claude_code",
                profile_id=profile_id,
                auth_mode=ProviderCredentialSource.OAUTH_VOLUME,
                status=OAuthSessionStatus.AWAITING_USER,
                metadata_json={"owner_id": owner},
            )
        )
        await session.commit()
    return session_id


#: A valid body for every route that takes one, so that a request gets as far
#: as looking the resource up.
BODIES = {
    ("PATCH", "/api/v1/provider-profiles/{profile_id}"): {"account_label": "x"},
    ("POST", "/api/v1/provider-profiles/{profile_id}/model-tiers:preview"): {
        "steps": []
    },
    ("POST", "/api/v1/provider-profiles/{profile_id}/credentials/api-key"): {
        "api_key": "placeholder"
    },
    ("POST", "/api/v1/provider-profiles/{profile_id}/manual-auth/commit"): {
        "token": "placeholder"
    },
    ("PUT", "/api/v1/secrets/{slug}"): {"plaintext": "changed"},
    ("POST", "/api/v1/secrets/{slug}/rotate"): {"plaintext": "changed"},
    ("PUT", "/api/v1/secrets/{slug}/status"): {"status": "disabled"},
    ("PATCH", "/api/v1/repository-connections/{connection_id}"): {
        "requestId": "r1",
        "expectedPolicyRevision": 1,
        "displayName": "x",
    },
    ("POST", "/api/v1/repository-connections/{connection_id}/disable"): {
        "requestId": "r2"
    },
    ("POST", "/api/v1/repository-connections/{connection_id}/enable"): {
        "requestId": "r3"
    },
    ("POST", "/api/v1/repository-connections/{connection_id}/assignments"): {
        "requestId": "r4",
        "repository": "example/project",
    },
    ("POST", "/api/v1/repository-connections/{connection_id}/assignments/remove"): {
        "requestId": "r5",
        "providerRepoId": "1",
        "repository": "example/project",
    },
    ("PATCH", "/api/recurring-workflows/{definition_id}"): {
        "version": 1,
        "enabled": False,
    },
    ("POST", "/api/recurring-workflows/{definition_id}/assessment-proposal"): {
        "authorizationRef": "assessment:x"
    },
}
#: Every route that addresses one of these resources by its id, so a route
#: added later is held to the same rule.
ROUTES = sorted(
    (method.upper(), path)
    for path, operations in app.openapi()["paths"].items()
    if path.startswith(
        (
            "/api/v1/provider-profiles/{",
            "/api/v1/secrets/{",
            "/api/v1/repository-connections/{",
            "/api/recurring-workflows/{",
            "/api/v1/oauth-sessions/{",
        )
    )
    for method in operations
)


async def _snapshot(instance) -> dict:
    """Every stored row of the owned tables, to prove nothing was changed."""

    tables = (
        ManagedSecret,
        ManagedAgentProviderProfile,
        ManagedAgentOAuthSession,
        RecurringWorkflowDefinition,
        RepositoryConnectionRecord,
    )
    async with instance.maker() as session:
        return {
            model.__tablename__: [
                tuple(row)
                for row in await session.execute(
                    select(*model.__table__.c).order_by(*model.__table__.primary_key)
                )
            ]
            for model in tables
        }


async def test_every_route_answers_another_owners_id_as_a_missing_one(instance):
    await _create_secret(instance, ALICE, "deploy-key", "alice-value")
    connection_id = await _create_connection(instance, ALICE)
    profile_id = await _create_profile(instance, ALICE)
    schedule_id = await _create_schedule(instance, ALICE)
    session_id = await _create_sign_in(instance, profile_id, ALICE)
    owned = {
        "{slug}": ("deploy-key", "no-such-key"),
        "{connection_id}": (connection_id, "no-such-connection"),
        "{profile_id}": (profile_id, "no-such-profile"),
        "{definition_id}": (schedule_id, str(uuid4())),
        "{session_id}": (session_id, "oauth-" + uuid4().hex),
    }
    before = await _snapshot(instance)
    assert len(ROUTES) > 25

    for method, template in ROUTES:
        name = next(name for name in owned if name in template)
        answers = []
        for identifier in owned[name]:
            path = template.replace(name, identifier).replace("{request_id}", "r1")
            response = await instance.request(
                BOB, method, path, json=BODIES.get((method, template))
            )
            text = response.text.replace(identifier, "<id>")
            text = re.sub(r'"checkedAt":"[^"]+"', '"checkedAt":"<now>"', text)
            answers.append((response.status_code, text))
        assert answers[0] == answers[1], (method, template)
        # These two report on a reference, so a missing secret is an answer.
        reports = template.endswith(("{slug}/usage", "{slug}/validate"))
        assert answers[0][0] == (200 if reports else 404), (method, template, answers)

    assert await _snapshot(instance) == before
    instance.temporal.trigger_schedule.assert_not_awaited()


async def test_lists_hold_only_the_callers_own(instance):
    await _create_secret(instance, ALICE, "deploy-key", "alice-value")
    await _create_connection(instance, ALICE)
    await _create_profile(instance, ALICE)
    await _create_schedule(instance, ALICE)

    for path in (
        "/api/v1/secrets",
        "/api/v1/repository-connections",
        "/api/v1/provider-profiles",
        "/api/recurring-workflows",
    ):
        sizes = {}
        for owner in (ALICE, BOB):
            response = await instance.request(owner, "GET", path)
            assert response.status_code == 200, response.text
            body = response.json()
            items = (
                body
                if isinstance(body, list)
                else body.get("items", body.get("connections"))
            )
            sizes[owner] = len(items)
        assert sizes[ALICE] > 0 and sizes[BOB] == 0, (path, sizes)


async def test_two_owners_use_the_same_names_organization_and_default(
    instance, monkeypatch
):
    for owner in (ALICE, BOB):
        await _create_secret(instance, owner, "deploy-key", f"value-of-{owner}")
        await _create_connection(instance, owner)
        profile_id = await _create_profile(instance, owner)
        await _connect_profile(instance, monkeypatch, owner, profile_id)

    async with instance.maker() as session:
        stored = {
            row.owner_id: row.ciphertext
            for row in await session.scalars(
                select(ManagedSecret).where(ManagedSecret.slug == "deploy-key")
            )
        }
        defaults = {
            row.owner_id: row.is_default
            for row in await session.scalars(select(ManagedAgentProviderProfile))
        }
        organizations = {
            row.owner_ref: row.github_owner
            for row in await session.scalars(select(RepositoryConnectionRecord))
        }
    assert stored == {ALICE: f"value-of-{ALICE}", BOB: f"value-of-{BOB}"}
    assert defaults == {ALICE: True, BOB: True}
    assert organizations == {ALICE: "example", BOB: "example"}


async def test_only_the_owner_runs_edits_and_deletes_a_schedule(instance):
    schedule_id = await _create_schedule(instance, ALICE)
    path = f"/api/recurring-workflows/{schedule_id}"
    edited = await instance.request(
        ALICE, "PATCH", path, json={"version": 1, "name": "Weekly"}
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["name"] == "Weekly"
    assert (await instance.request(ALICE, "DELETE", path)).status_code == 204


async def test_a_schedules_runs_belong_to_its_owner(instance):
    await _create_schedule(instance, ALICE)
    await _create_schedule(instance, OPERATOR_OWNER_ID)

    owners = []
    for call in instance.temporal.create_schedule.await_args_list:
        attributes = call.kwargs["search_attributes"]
        owners.append((attributes["mm_owner_type"], attributes["mm_owner_id"]))
    assert owners == [("user", ALICE), ("system", "system")]


async def test_a_profile_cannot_name_another_owners_secret(instance):
    await _create_secret(instance, ALICE, "alice-key", "alice-value")
    answers = []
    for slug in ("alice-key", "no-such-key"):
        profile_id = await _create_profile(
            instance, BOB, profile_id=f"bob-{len(answers)}", is_default=False
        )
        response = await instance.request(
            BOB,
            "PATCH",
            f"/api/v1/provider-profiles/{profile_id}",
            json={"secret_refs": {"anthropic_api_key": f"db://{slug}"}},
        )
        answers.append(
            (
                response.status_code,
                response.text.replace(slug, "<slug>").replace(profile_id, "<id>"),
            )
        )
    assert answers[0][0] == answers[1][0]
    statuses = []
    for number in range(2):
        listed = await instance.request(BOB, "GET", "/api/v1/provider-profiles")
        profile = sorted(listed.json(), key=lambda item: item["profile_id"])[number]
        statuses.append(profile["readiness"]["launch_ready"])
    assert statuses == [False, False]


async def test_a_sign_in_writes_only_to_its_profile_owners_volume(
    instance, monkeypatch
):
    monkeypatch.setattr(
        "api_service.services.oauth_session_service.start_oauth_session_workflow",
        AsyncMock(),
    )
    oauth = {"authentication_method": "oauth"}
    profiles = {
        owner: await _create_profile(instance, owner, **oauth) for owner in (ALICE, BOB)
    }
    async with instance.maker() as session:
        volumes = dict(
            (
                await session.execute(
                    select(
                        ManagedAgentProviderProfile.owner_id,
                        ManagedAgentProviderProfile.volume_ref,
                    )
                )
            ).all()
        )
    assert volumes[ALICE] and volumes[BOB] and volumes[ALICE] != volumes[BOB]

    async def sign_in(owner, profile_id, **values):
        return await instance.request(
            owner,
            "POST",
            "/api/v1/oauth-sessions",
            json={
                "runtime_id": "claude_code",
                "profile_id": profile_id,
                "account_label": "Work",
                **values,
            },
        )

    for owner in (ALICE, BOB):
        started = await sign_in(owner, profiles[owner])
        assert started.status_code == 201, started.text
    async with instance.maker() as session:
        used = {
            row.profile_id: row.volume_ref
            for row in await session.scalars(select(ManagedAgentOAuthSession))
        }
    # Without naming a volume, no one falls back to the runtime's shared default.
    assert used == {profiles[owner]: volumes[owner] for owner in (ALICE, BOB)}

    foreign = await sign_in(BOB, profiles[ALICE])
    missing = await sign_in(BOB, "never-created")
    assert (foreign.status_code, foreign.text) == (missing.status_code, missing.text)
    assert foreign.status_code == 404

    # Alice's volume, the deployment's own and an unknown one answer alike, both
    # for a sign-in and for pointing an existing profile at it.
    default = get_provider_default("claude_code", "volume_ref")
    attempts = []
    for volume in (volumes[ALICE], default, "never-created"):
        signed = await sign_in(BOB, profiles[BOB], volume_ref=volume)
        pointed = await instance.request(
            BOB,
            "PATCH",
            f"/api/v1/provider-profiles/{profiles[BOB]}",
            json={"volume_ref": volume},
        )
        attempts.append(
            (signed.status_code, signed.text, pointed.status_code, pointed.text)
        )
    assert attempts[0] == attempts[1] == attempts[2]
    assert attempts[0][0] == attempts[0][2] == 404


async def test_a_launch_cannot_select_another_owners_profile(instance, monkeypatch):
    profile_id = await _create_profile(instance, ALICE)
    await _connect_profile(instance, monkeypatch, ALICE, profile_id)
    service = AsyncMock()
    app.dependency_overrides[executions_router._get_service] = lambda: service
    app.dependency_overrides[executions_router.get_temporal_client] = AsyncMock

    answers = []
    for identifier in (profile_id, "no-such-profile"):
        response = await instance.request(
            BOB,
            "POST",
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "targetRuntime": "claude_code",
                    "repository": "example/project",
                    "workflow": {
                        "instructions": "Check the build.",
                        "runtime": {
                            "mode": "claude_code",
                            "profileId": identifier,
                        },
                    },
                },
            },
        )
        answers.append(
            (response.status_code, response.text.replace(identifier, "<id>"))
        )
    assert answers[0] == answers[1]
    assert 400 <= answers[0][0] < 500 and "<id>" in answers[0][1], answers[0]
    service.create_execution.assert_not_awaited()


async def test_credential_settings_are_each_owners_own(instance):
    key = "integrations.github.token_ref"
    shared = "workflow.default_publish_mode"
    for owner in (ALICE, BOB):
        await _create_secret(instance, owner, "github", f"value-of-{owner}")
    await _create_secret(instance, ALICE, "alice-only", "alice-value")

    async def write(owner, changes, versions):
        return await instance.request(
            owner,
            "PATCH",
            "/api/v1/settings",
            json={"changes": changes, "expected_versions": versions},
        )

    async def read(owner) -> dict:
        response = await instance.request(owner, "GET", "/api/v1/settings/effective")
        assert response.status_code == 200, response.text
        return {
            name: value["value"] for name, value in response.json()["values"].items()
        }

    saved = await write(ALICE, {key: "db://alice-only"}, {key: 1})
    assert saved.status_code == 200, saved.text
    assert (await read(ALICE))[key] == "db://alice-only"
    # Neither another person nor the single operator sees or inherits it.
    assert (await read(BOB))[key] is None
    assert (await read(OPERATOR_OWNER_ID))[key] is None

    own = await write(BOB, {key: "db://github"}, {key: 1})
    assert own.status_code == 200, own.text
    assert (await read(ALICE))[key] == "db://alice-only"

    # Deployment-wide settings stay shared.
    changed = await write(ALICE, {shared: "branch"}, {shared: 1})
    assert changed.status_code == 200, changed.text
    assert (await read(BOB))[shared] == "branch"

    reset = await instance.request(ALICE, "DELETE", f"/api/v1/settings/{key}")
    assert reset.status_code == 200, reset.text
    assert (await read(ALICE))[key] is None
    assert (await read(BOB))[key] == "db://github"

    async with instance.maker() as session:
        # These rows carry a person but are not account-era data to convert.
        assert not await single_user_conversion._has_pending_settings_conversion(
            session
        )
        owners = {
            row.user_id
            for row in await session.scalars(
                select(SettingsOverride).where(SettingsOverride.key == key)
            )
        }
    assert owners == {UUID(ALICE), UUID(BOB)}


async def test_the_operators_environment_credential_is_not_inherited(
    instance, monkeypatch
):
    monkeypatch.setenv("MOONMIND_GITHUB_TOKEN_REF", "env://GITHUB_TOKEN")
    values = {}
    for owner in (OPERATOR_OWNER_ID, ALICE):
        response = await instance.request(owner, "GET", "/api/v1/settings/effective")
        values[owner] = response.json()["values"]["integrations.github.token_ref"][
            "value"
        ]
    assert values == {OPERATOR_OWNER_ID: "env://GITHUB_TOKEN", ALICE: None}


async def test_settings_history_hides_another_owners_credential_choices(instance):
    key = "integrations.github.token_ref"
    await _create_secret(instance, ALICE, "github", "alice-value")
    saved = await instance.request(
        ALICE,
        "PATCH",
        "/api/v1/settings",
        json={"changes": {key: "db://github"}, "expected_versions": {key: 1}},
    )
    assert saved.status_code == 200, saved.text

    seen = {}
    for owner in (ALICE, BOB, OPERATOR_OWNER_ID):
        response = await instance.request(owner, "GET", "/api/v1/settings/audit")
        assert response.status_code == 200, response.text
        seen[owner] = {item["key"] for item in response.json()["items"]}
    assert key in seen[ALICE]
    assert key not in seen[BOB] | seen[OPERATOR_OWNER_ID]
    assert "secrets.github" not in seen[BOB] | seen[OPERATOR_OWNER_ID]


async def test_a_shared_agent_profile_shows_only_own_schedules(instance):
    schedules = {
        owner: await _create_schedule(instance, owner) for owner in (ALICE, BOB)
    }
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
                consumer_type="schedule",
                consumer_id=schedule_id,
                profile_id="shared-agent",
                version=1,
                digest="sha256:" + "a" * 64,
                effective_snapshot={"providerProfileRef": f"profile-of-{owner}"},
            )
            for owner, schedule_id in schedules.items()
        )
        await session.commit()
    path = "/api/omnigent/agent-profiles/shared-agent"

    for owner, schedule_id in schedules.items():
        usage = await instance.request(owner, "GET", f"{path}/usage")
        assert usage.status_code == 200, usage.text
        assert [item["consumerId"] for item in usage.json()] == [schedule_id]

    # A snapshot names the schedule's provider profile.
    app.dependency_overrides[_require_bridge_enabled] = lambda: None
    app.dependency_overrides[_get_bridge_proxy] = lambda: None
    answers = []
    for identifier in (schedules[ALICE], str(uuid4()), "not-a-schedule"):
        response = await instance.request(
            BOB,
            "POST",
            f"{path}/snapshot",
            json={"consumerType": "schedule", "consumerId": identifier},
        )
        answers.append((response.status_code, response.text))
    assert answers[0] == answers[1] == answers[2]
    assert answers[0][0] == 403
