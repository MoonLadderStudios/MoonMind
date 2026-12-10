"""Source Control connection routes (MoonLadderStudios/MoonMind#4019).

Real-database coverage for first- and two-connection PAT setup, lost
acknowledgment reconciliation, rotation conflicts, disable, verified
assignments, and selected-connection probing. Tokens and SecretRefs never
appear in responses; caller identity comes from the admission dependency.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.api.routers import repository_connections as router_module
from api_service.auth_providers import get_instance_access
from api_service.db.base import get_async_session
from api_service.db.models import (
    Base,
    ManagedSecret,
    RepositoryConnectionAssignment,
    RepositoryConnectionRecord,
)

pytestmark = pytest.mark.asyncio

TOKEN_A = "github_pat_" + "A" * 40
TOKEN_B = "github_pat_" + "B" * 40
TOKEN_ROTATED = "github_pat_" + "R" * 40


@pytest_asyncio.fixture
async def harness(tmp_path, monkeypatch):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/source-control-4019.db", future=True
    )
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    monkeypatch.setattr(
        "moonmind.auth.github_app_setup._deployment_git_client_policy",
        lambda: {
            "pinnedVersion": "2.46.0",
            "toolBundleRef": "repository-client:git-system",
            "executableSha256": "sha256:git",
        },
    )
    app = FastAPI()
    app.include_router(router_module.router, prefix="/api/v1/repository-connections")
    principal = {"id": "principal:operator"}

    async def _user():
        return SimpleNamespace(id=principal["id"])

    async def _session():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_instance_access] = _user
    app.dependency_overrides[get_async_session] = _session
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield SimpleNamespace(client=client, app=app, maker=maker, principal=principal)
    await engine.dispose()


def _create_body(name: str, connection_id: str, request_id: str, token: str) -> dict:
    return {
        "requestId": request_id,
        "connectionId": connection_id,
        "displayName": name,
        "token": token,
        "allowedOperations": ["read", "write"],
    }


async def _count(maker, model) -> int:
    async with maker() as session:
        return int(
            (
                await session.execute(select(func.count()).select_from(model))
            ).scalar_one()
        )


def _assert_no_secret_material(text: str) -> None:
    for token in (TOKEN_A, TOKEN_B, TOKEN_ROTATED):
        assert token not in text
    assert "credentialRef" not in text
    assert "repository-connection/" not in text


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, ["read", "merge_request"]),
        ({"allowedOperations": ["read"]}, ["read"]),
        ({"hostingService": "generic_git", "endpointRef": "https://gitlab.example.com"}, ["read"]),
    ],
)
async def test_pat_create_default_merge_permission(harness, options, expected):
    body = _create_body("Test connection", "test-connection", "req-1", TOKEN_A)
    del body["allowedOperations"]
    created = await harness.client.post(
        "/api/v1/repository-connections/pat", json={**body, **options}
    )
    assert created.status_code == 201, created.text
    assert created.json()["allowedOperations"] == expected


async def test_first_and_second_pat_connections_list_without_token_exposure(harness):
    client = harness.client
    first = await client.post(
        "/api/v1/repository-connections/pat",
        json=_create_body("Personal GitHub", "personal-github", "req-1", TOKEN_A),
    )
    assert first.status_code == 201, first.text
    _assert_no_secret_material(first.text)
    body = first.json()
    assert body["id"] == "personal-github"
    assert body["displayName"] == "Personal GitHub"
    assert body["credentialKind"] == "personal_access_token"
    assert body["policyRevision"] == 1
    # Zero assignments is explicit, not wildcard authority.
    assert body["assignments"] == []

    second = await client.post(
        "/api/v1/repository-connections/pat",
        json=_create_body("Work GitHub", "work-github", "req-2", TOKEN_B),
    )
    assert second.status_code == 201, second.text

    listed = await client.get("/api/v1/repository-connections")
    assert listed.status_code == 200
    _assert_no_secret_material(listed.text)
    assert [item["id"] for item in listed.json()["items"]] == [
        "personal-github",
        "work-github",
    ]

    async with harness.maker() as session:
        record = (
            await session.execute(
                select(RepositoryConnectionRecord).where(
                    RepositoryConnectionRecord.connection_id == "personal-github"
                )
            )
        ).scalar_one()
        slug = record.credential_config["credentialRef"]["key"]
        secret = (
            await session.execute(
                select(ManagedSecret).where(ManagedSecret.slug == slug)
            )
        ).scalar_one()
        assert secret.ciphertext == TOKEN_A
        assert record.owner_ref == "principal:operator"
    assert await _count(harness.maker, ManagedSecret) == 2


async def test_github_owner_routes_each_repository_to_its_token(harness, monkeypatch):
    from api_service.api.routers.executions import _route_omitted_git_connection
    from api_service.db import base
    from api_service.services.repository_connections import RepositoryConnectionService
    from moonmind.auth.github_credentials import resolve_connection_github_credential

    monkeypatch.setattr(base, "async_session_maker", harness.maker)
    for login, connection_id, token in (
        ("G3-Qrtr", "work", TOKEN_A),
        ("octocat", "personal", TOKEN_B),
    ):
        response = await harness.client.post(
            "/api/v1/repository-connections/pat",
            json={
                **_create_body(login, connection_id, connection_id, token),
                "githubOwner": login,
            },
        )
        assert response.status_code == 201, response.text
        assert response.json()["githubOwner"] == login.lower()
        assert response.json()["assignments"] == []
        _assert_no_secret_material(response.text)

    principal = harness.principal["id"]
    authority = {"principal_ref": principal, "principal_scope": ("system", None)}
    async with harness.maker() as session:
        service = RepositoryConnectionService(session)
        for repository, connection_id, token in (
            ("g3-qrtr/crash_server_main", "work", TOKEN_A),
            ("G3-QRTR/new-repository", "work", TOKEN_A),
            ("octocat/crash_server_main", "personal", TOKEN_B),
        ):
            target = {
                "provider": "git",
                "repository": {"name": repository},
                "branch": {"name": "main"},
            }
            routed = await _route_omitted_git_connection(
                session, principal=principal, value=target
            )
            assert routed["connectionRef"] == connection_id
            [candidate] = await service.launch_candidates(repository, **authority)
            assignment = await service.launch_assignment(candidate.connection, repository)
            assert assignment.identity.canonical_remote == (
                f"https://github.com/{repository.lower()}.git"
            )
            assert assignment.identity.provider_repo_id is None
            routes = await service.list_admitted_routes(
                identity=assignment.identity, **authority
            )
            assert routes == [(candidate.connection, assignment)]
            resolved = await resolve_connection_github_credential(
                candidate.connection, repo=repository
            )
            assert resolved.token == token

        for repository in (
            "g3-qrtr-other/project", "octo/g3-qrtr", "g3-qrtr/..",
            "https://elsewhere.example/g3-qrtr/project.git", "g3-qrtr/group/project",
        ):
            assert await service.launch_candidates(repository, **authority) == []
        assert await service.launch_candidates(
            "g3-qrtr/project", principal_ref="unadmitted", principal_scope=("system", None)
        ) == []
    assert await _count(harness.maker, RepositoryConnectionAssignment) == 0


async def test_owner_edit_conflict_and_removal_preserve_other_routes(harness):
    from api_service.services.repository_connections import RepositoryConnectionService

    api = "/api/v1/repository-connections"
    for connection_id, token in (("work", TOKEN_A), ("personal", TOKEN_B)):
        response = await harness.client.post(
            f"{api}/pat", json=_create_body(connection_id, connection_id, connection_id, token)
        )
        assert response.status_code == 201

    async def set_owner(connection_id, owner, revision, request_id):
        return await harness.client.patch(
            f"{api}/{connection_id}",
            json={
                "githubOwner": owner,
                "expectedPolicyRevision": revision,
                "requestId": request_id,
            },
        )

    added = await set_owner("work", "g3-qrtr", 1, "add")
    assert added.status_code == 200, added.text
    assert added.json()["policyRevision"] == 2
    assert added.json()["credentialRevision"] == 1
    duplicate = await set_owner("personal", "G3-QRTR", 1, "duplicate")
    assert duplicate.status_code == 409, duplicate.text
    assert "g3-qrtr" in duplicate.json()["detail"].lower()
    create_duplicate = await harness.client.post(
        f"{api}/pat",
        json={**_create_body("Third", "third", "third", TOKEN_A), "githubOwner": "g3-qrtr"},
    )
    assert create_duplicate.status_code == 409
    assert await _count(harness.maker, ManagedSecret) == 2
    for invalid in ("*", "g3-qrtr/project", "https://github.com/g3-qrtr"):
        assert (await set_owner("work", invalid, 2, "invalid")).status_code == 422
    removed = await set_owner("work", None, 2, "remove")
    assert removed.status_code == 200
    assert removed.json()["githubOwner"] is None
    assert (await set_owner("personal", "g3-qrtr", 1, "transfer")).status_code == 200
    async with harness.maker() as session:
        [candidate] = await RepositoryConnectionService(session).launch_candidates(
            "g3-qrtr/project",
            principal_ref=harness.principal["id"],
            principal_scope=("system", None),
        )
        assert candidate.connection.id == "personal"


async def test_create_branch_picker_reads_with_the_repository_owners_token(
    harness, monkeypatch
):
    from api_service.api.routers import workflow_console
    from api_service.api.routers import workflow_console_view_model as view
    from api_service.db import base
    from moonmind.config.settings import settings

    harness.app.include_router(workflow_console.router)
    monkeypatch.setattr(base, "async_session_maker", harness.maker)
    monkeypatch.setattr(settings.github, "github_enabled", True)
    monkeypatch.setattr(settings.github, "github_token", "deployment-test-credential")
    observed = []

    async def metadata(token, repository):
        observed.append((token, repository))
        return "main", None

    monkeypatch.setattr(view, "_get_cached_repository_default_branch_async", metadata)
    for owner, token in (("g3-qrtr", TOKEN_A), ("octocat", TOKEN_B)):
        saved = await harness.client.post(
            "/api/v1/repository-connections/pat",
            json={**_create_body(owner, owner, owner, token), "githubOwner": owner},
        )
        assert saved.status_code == 201
        repository = f"{owner}/crash_server_main"
        response = await harness.client.get(
            "/api/github/branches/metadata", params={"repository": repository}
        )
        assert response.status_code == 200, response.text
        assert response.json()["defaultBranch"] == "main"

    assert observed == [
        (TOKEN_A, "g3-qrtr/crash_server_main"),
        (TOKEN_B, "octocat/crash_server_main"),
    ]


async def test_lost_create_acknowledgment_reconciles_without_duplicates(harness):
    client = harness.client
    body = _create_body("Personal GitHub", "personal-github", "req-1", TOKEN_A)
    first = await client.post("/api/v1/repository-connections/pat", json=body)
    assert first.status_code == 201
    retry = await client.post("/api/v1/repository-connections/pat", json=body)
    assert retry.status_code == 201, retry.text
    assert retry.json() == first.json()
    assert await _count(harness.maker, RepositoryConnectionRecord) == 1
    assert await _count(harness.maker, ManagedSecret) == 1

    # A different request reusing the ID is a conflict, never a suffixed row.
    clash = await client.post(
        "/api/v1/repository-connections/pat",
        json=_create_body("Personal GitHub", "personal-github", "req-9", TOKEN_B),
    )
    assert clash.status_code == 409
    assert await _count(harness.maker, RepositoryConnectionRecord) == 1
    assert await _count(harness.maker, ManagedSecret) == 1


async def test_rotation_advances_credential_and_stale_revision_conflicts(harness):
    client = harness.client
    await client.post(
        "/api/v1/repository-connections/pat",
        json=_create_body("Personal GitHub", "personal-github", "req-1", TOKEN_A),
    )
    rotated = await client.patch(
        "/api/v1/repository-connections/personal-github",
        json={
            "requestId": "req-rotate",
            "expectedPolicyRevision": 1,
            "token": TOKEN_ROTATED,
        },
    )
    assert rotated.status_code == 200, rotated.text
    _assert_no_secret_material(rotated.text)
    assert rotated.json()["credentialRevision"] == 2
    assert rotated.json()["policyRevision"] == 2

    replay = await client.patch(
        "/api/v1/repository-connections/personal-github",
        json={
            "requestId": "req-rotate",
            "expectedPolicyRevision": 1,
            "token": TOKEN_ROTATED,
        },
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["credentialRevision"] == 2
    assert await _count(harness.maker, ManagedSecret) == 2

    stale = await client.patch(
        "/api/v1/repository-connections/personal-github",
        json={
            "requestId": "req-stale",
            "expectedPolicyRevision": 1,
            "token": TOKEN_B,
        },
    )
    assert stale.status_code == 409
    stale_rename = await client.patch(
        "/api/v1/repository-connections/personal-github",
        json={
            "requestId": "req-stale-name",
            "expectedPolicyRevision": 1,
            "displayName": "Renamed",
        },
    )
    assert stale_rename.status_code == 409
    current = await client.get("/api/v1/repository-connections/personal-github")
    assert current.json()["displayName"] == "Personal GitHub"
    assert current.json()["credentialRevision"] == 2
    assert await _count(harness.maker, ManagedSecret) == 2

    renamed = await client.patch(
        "/api/v1/repository-connections/personal-github",
        json={
            "requestId": "req-name",
            "expectedPolicyRevision": 2,
            "displayName": "Renamed",
        },
    )
    assert renamed.status_code == 200
    assert renamed.json()["displayName"] == "Renamed"
    assert renamed.json()["credentialRevision"] == 2


async def test_disable_keeps_the_record_and_rejects_other_principals(harness):
    client = harness.client
    await client.post(
        "/api/v1/repository-connections/pat",
        json=_create_body("Personal GitHub", "personal-github", "req-1", TOKEN_A),
    )
    harness.principal["id"] = "principal:stranger"
    denied = await client.post(
        "/api/v1/repository-connections/personal-github/disable",
        json={"requestId": "req-disable-x"},
    )
    assert denied.status_code in {403, 404}
    hidden = await client.get("/api/v1/repository-connections")
    assert hidden.json()["items"] == []
    harness.principal["id"] = "principal:operator"
    disabled = await client.post(
        "/api/v1/repository-connections/personal-github/disable",
        json={"requestId": "req-disable"},
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["lifecycle"] == "disabled"
    listed = await client.get("/api/v1/repository-connections")
    assert listed.json()["items"][0]["lifecycle"] == "disabled"
    detail = await client.get("/api/v1/repository-connections/personal-github")
    assert detail.status_code == 200
    assert detail.json()["lifecycle"] == "disabled"


async def test_enable_restores_a_disabled_connection_with_its_records(harness):
    client = harness.client
    await client.post(
        "/api/v1/repository-connections/pat",
        json=_create_body("Personal GitHub", "personal-github", "req-1", TOKEN_A),
    )
    disabled = await client.post(
        "/api/v1/repository-connections/personal-github/disable",
        json={"requestId": "req-disable"},
    )
    assert disabled.json()["lifecycle"] == "disabled"

    harness.principal["id"] = "principal:stranger"
    denied = await client.post(
        "/api/v1/repository-connections/personal-github/enable",
        json={"requestId": "req-enable-x"},
    )
    assert denied.status_code in {403, 404}
    harness.principal["id"] = "principal:operator"

    enabled = await client.post(
        "/api/v1/repository-connections/personal-github/enable",
        json={"requestId": "req-enable"},
    )
    assert enabled.status_code == 200, enabled.text
    _assert_no_secret_material(enabled.text)
    body = enabled.json()
    assert body["lifecycle"] == "active"
    assert body["policyRevision"] == disabled.json()["policyRevision"] + 1
    assert body["credentialRevision"] == 1

    # A lost acknowledgment replays the recorded outcome without another change.
    replay = await client.post(
        "/api/v1/repository-connections/personal-github/enable",
        json={"requestId": "req-enable"},
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == body
    assert await _count(harness.maker, RepositoryConnectionRecord) == 1
    assert await _count(harness.maker, ManagedSecret) == 1

    missing = await client.post(
        "/api/v1/repository-connections/missing/enable",
        json={"requestId": "req-enable-missing"},
    )
    assert missing.status_code == 404


async def test_lifecycle_replay_reports_a_superseded_outcome(harness):
    client = harness.client
    await client.post(
        "/api/v1/repository-connections/pat",
        json=_create_body("Personal GitHub", "personal-github", "req-1", TOKEN_A),
    )
    await client.post(
        "/api/v1/repository-connections/personal-github/disable",
        json={"requestId": "req-disable"},
    )
    enabled = await client.post(
        "/api/v1/repository-connections/personal-github/enable",
        json={"requestId": "req-enable"},
    )
    assert enabled.json()["lifecycle"] == "active"
    disabled_again = await client.post(
        "/api/v1/repository-connections/personal-github/disable",
        json={"requestId": "req-disable-again"},
    )
    assert disabled_again.json()["lifecycle"] == "disabled"

    # Retrying the earlier enable must not answer 200 with a disabled record.
    retried = await client.post(
        "/api/v1/repository-connections/personal-github/enable",
        json={"requestId": "req-enable"},
    )
    assert retried.status_code == 409, retried.text
    assert "superseded" in retried.json()["detail"]
    detail = await client.get("/api/v1/repository-connections/personal-github")
    assert detail.json()["lifecycle"] == "disabled"


async def test_browser_supplied_identity_fields_are_rejected(harness):
    response = await harness.client.post(
        "/api/v1/repository-connections/pat",
        json={
            **_create_body("Personal GitHub", "personal-github", "req-1", TOKEN_A),
            "ownerRef": "principal:someone-else",
        },
    )
    assert response.status_code == 422
    assert await _count(harness.maker, RepositoryConnectionRecord) == 0


async def test_assignment_is_verified_and_outage_preserves_assignments(
    harness, monkeypatch
):
    client = harness.client
    await client.post(
        "/api/v1/repository-connections/pat",
        json=_create_body("Personal GitHub", "personal-github", "req-1", TOKEN_A),
    )
    seen: list[tuple[str, str]] = []

    async def _observe(connection, repository):
        seen.append((connection.id, repository))
        return {"id": "101", "fullName": "Acme/Widgets"}

    monkeypatch.setattr(router_module, "observe_github_repository", _observe)
    assigned = await client.post(
        "/api/v1/repository-connections/personal-github/assignments",
        json={
            "requestId": "req-assign",
            "repository": "acme/widgets",
            "operations": ["read", "write"],
        },
    )
    assert assigned.status_code == 200, assigned.text
    assert seen == [("personal-github", "acme/widgets")]
    assert assigned.json()["assignments"] == [
        {
            "repository": "Acme/Widgets",
            "providerRepoId": "101",
            "operations": ["read", "write"],
            "revision": 1,
            "verified": True,
        }
    ]

    async def _outage(connection, repository):
        raise HTTPException(status_code=503, detail="GitHub is unavailable")

    monkeypatch.setattr(router_module, "observe_github_repository", _outage)
    failed = await client.post(
        "/api/v1/repository-connections/personal-github/assignments",
        json={"requestId": "req-assign-2", "repository": "acme/gadgets"},
    )
    assert failed.status_code == 503
    current = await client.get("/api/v1/repository-connections/personal-github")
    assert [item["repository"] for item in current.json()["assignments"]] == [
        "Acme/Widgets"
    ]

    removed = await client.post(
        "/api/v1/repository-connections/personal-github/assignments/remove",
        json={
            "requestId": "req-remove",
            "providerRepoId": "101",
            "repository": "Acme/Widgets",
        },
    )
    assert removed.status_code == 200, removed.text
    assert removed.json()["assignments"] == []
    assert await _count(harness.maker, RepositoryConnectionAssignment) == 0


async def test_observe_repository_reads_with_the_connection_token(harness, monkeypatch):
    await harness.client.post(
        "/api/v1/repository-connections/pat",
        json=_create_body("Personal GitHub", "personal-github", "req-1", TOKEN_A),
    )
    async with harness.maker() as session:
        from api_service.services.repository_connections import (
            RepositoryConnectionService,
        )

        connection = await RepositoryConnectionService(session).get_connection(
            "personal-github",
            principal_ref="principal:operator",
            principal_scope=("system", None),
        )

    async def _resolve(ref: str) -> tuple[str, str]:
        assert ref == "db://repository-connection/personal-github/credential-1"
        return TOKEN_A, f"{ref}:credential:1:policy:1"

    monkeypatch.setenv("GITHUB_TOKEN", "global-token-must-not-be-used")
    monkeypatch.setattr(
        "moonmind.auth.github_credentials._resolve_secret_ref_with_revision", _resolve
    )
    requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"id": 7, "full_name": "acme/widgets"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        router_module.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(_handler)),
    )
    observed = await router_module.observe_github_repository(connection, "acme/widgets")
    assert observed == {"id": "7", "fullName": "acme/widgets"}
    assert str(requests[0].url) == "https://api.github.com/repos/acme/widgets"
    assert TOKEN_A in requests[0].headers["Authorization"]

    def _down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    monkeypatch.setattr(
        router_module.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(_down)),
    )
    with pytest.raises(HTTPException) as outage:
        await router_module.observe_github_repository(connection, "acme/widgets")
    assert outage.value.status_code == 503


async def test_selected_connection_probe_uses_only_that_connection(
    harness, monkeypatch
):
    from api_service.api.routers import settings as settings_router
    from api_service.db import base as db_base

    await harness.client.post(
        "/api/v1/repository-connections/pat",
        json=_create_body("Personal GitHub", "personal-github", "req-1", TOKEN_A),
    )
    monkeypatch.setattr(db_base, "async_session_maker", harness.maker)

    async def _resolve(ref: str) -> str:
        assert ref == "db://repository-connection/personal-github/credential-1"
        return TOKEN_A

    monkeypatch.setenv("GITHUB_TOKEN", "global-token-must-not-be-used")
    monkeypatch.setattr(
        "moonmind.auth.github_credentials._resolve_secret_ref", _resolve
    )
    seen: dict = {}

    async def _probe(**kwargs):
        seen.update(kwargs)
        return {"repo": kwargs["repo"], "observations": {"read": "verified"}}

    monkeypatch.setattr(settings_router, "probe_github_token", _probe)
    app = FastAPI()
    app.include_router(settings_router.router, prefix="/api/v1")
    app.dependency_overrides[settings_router.SETTINGS_CURRENT_USER_DEP] = (
        lambda: SimpleNamespace(
            id=harness.principal["id"],
            is_superuser=False,
            settings_permissions={"settings.effective.read"},
        )
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.post(
            "/api/v1/settings/github/token-probe",
            json={
                "repo": "acme/widgets",
                "mode": "publish",
                "connectionId": "personal-github",
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["connectionId"] == "personal-github"
        assert seen["connection"].id == "personal-github"
        assert TOKEN_A not in response.text

        missing = await client.post(
            "/api/v1/settings/github/token-probe",
            json={"repo": "acme/widgets", "mode": "publish", "connectionId": "nope"},
        )
        assert missing.status_code == 404


@pytest.mark.parametrize("use_owner", [False, True], ids=["assigned-repository", "github-owner"])
async def test_pat_connection_test_reads_only_its_assigned_repositories(
    harness, monkeypatch, use_owner
):
    """MoonLadderStudios/MoonMind#4008: the PAT can see other repositories,
    but Test connection reads only the ones saved on this connection."""

    from api_service.api.routers import settings as settings_router
    from api_service.db import base as db_base

    client = harness.client
    await client.post(
        "/api/v1/repository-connections/pat",
        json={
            **_create_body("Personal GitHub", "personal-github", "req-1", TOKEN_A),
            **({"githubOwner": "Acme"} if use_owner else {}),
        },
    )

    async def _observe(connection, repository):
        return {"id": "101", "fullName": "Acme/Widgets"}

    monkeypatch.setattr(router_module, "observe_github_repository", _observe)
    if not use_owner:
        assigned = await client.post(
            "/api/v1/repository-connections/personal-github/assignments",
            json={"requestId": "req-assign", "repository": "acme/widgets"},
        )
        assert assigned.status_code == 200, assigned.text

    monkeypatch.setattr(db_base, "async_session_maker", harness.maker)
    monkeypatch.setenv("GITHUB_TOKEN", "global-token-must-not-be-used")
    from api_service.services.secrets import SecretsService

    secret_reads: list[str] = []
    read_secret = SecretsService.get_secret_with_revision

    async def _resolve(_cls, session, slug: str):
        secret_reads.append(slug)
        return await read_secret(session, slug)

    monkeypatch.setattr(
        SecretsService, "get_secret_with_revision", classmethod(_resolve)
    )
    requests: list[httpx.Request] = []

    def _github(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/repos/acme/widgets":
            return httpx.Response(200, json={"default_branch": "main"})
        return httpx.Response(200, json={"name": "main"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        "moonmind.workflows.adapters.github_service.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(_github)),
    )
    app = FastAPI()
    app.include_router(settings_router.router, prefix="/api/v1")
    app.dependency_overrides[settings_router.SETTINGS_CURRENT_USER_DEP] = (
        lambda: SimpleNamespace(
            id=harness.principal["id"],
            is_superuser=False,
            settings_permissions={"settings.effective.read"},
        )
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as settings_client:
        refused = await settings_client.post(
            "/api/v1/settings/github/token-probe",
            json={"connectionId": "personal-github", "repo": "other/unassigned"},
        )
        assert refused.status_code == 200, refused.text
        body = refused.json()
        assert body["observations"]["read"] == "not_checked"
        assert body["diagnostics"][0]["operation"] == "repository_assignment"
        assert requests == []
        assert secret_reads == []

        tested = await settings_client.post(
            "/api/v1/settings/github/token-probe",
            json={"connectionId": "personal-github", "repo": "acme/widgets"},
        )
    assert tested.status_code == 200, tested.text
    assert tested.json()["observations"]["read"] == "verified"
    assert requests and {request.method for request in requests} == {"GET"}
    assert {request.headers["Authorization"] for request in requests} == {
        f"Bearer {TOKEN_A}"
    }
    assert len(secret_reads) == 1
    _assert_no_secret_material(tested.text)
    # Refusing a test never changes the saved assignments.
    current = await client.get("/api/v1/repository-connections/personal-github")
    expected = [] if use_owner else ["Acme/Widgets"]
    assert [item["repository"] for item in current.json()["assignments"]] == expected


@pytest.mark.parametrize("display_name", [" ", "\t\n"])
async def test_blank_display_names_rejected_without_mutating_connections(
    harness, display_name
):
    client = harness.client
    rejected = await client.post(
        "/api/v1/repository-connections/pat",
        json=_create_body(display_name, "personal-github", "req-empty", TOKEN_A),
    )
    assert rejected.status_code == 422
    assert await _count(harness.maker, RepositoryConnectionRecord) == 0
    assert await _count(harness.maker, ManagedSecret) == 0
    created = await client.post(
        "/api/v1/repository-connections/pat",
        json=_create_body(" Personal GitHub ", "personal-github", "req-1", TOKEN_A),
    )
    assert created.status_code == 201
    assert created.json()["displayName"] == "Personal GitHub"
    rejected = await client.patch(
        "/api/v1/repository-connections/personal-github",
        json={
            "requestId": "req-empty-update",
            "expectedPolicyRevision": 1,
            "displayName": display_name,
        },
    )
    assert rejected.status_code == 422
    current = await client.get("/api/v1/repository-connections/personal-github")
    assert current.json()["displayName"] == "Personal GitHub"
    assert current.json()["policyRevision"] == 1


async def test_update_receipt_checks_exact_request_identity_and_admission(harness):
    client = harness.client
    for connection_id in ("personal-github", "other-github"):
        created = await client.post(
            "/api/v1/repository-connections/pat",
            json=_create_body(
                connection_id, connection_id, f"create-{connection_id}", TOKEN_A
            ),
        )
        assert created.status_code == 201
    updated = await client.patch(
        "/api/v1/repository-connections/personal-github",
        json={
            "requestId": "committed-update",
            "expectedPolicyRevision": 1,
            "displayName": "Concurrent edit",
        },
    )
    assert updated.status_code == 200
    prefix = "/api/v1/repository-connections/personal-github/requests"
    missing = await client.get(f"{prefix}/uncommitted-update")
    assert missing.status_code == 200
    assert missing.json() == {"committed": False}
    committed = await client.get(f"{prefix}/committed-update")
    assert committed.status_code == 200
    assert committed.json() == {"committed": True}
    # Another action's receipt cannot confirm this update.
    created = await client.get(f"{prefix}/create-personal-github")
    assert created.json() == {"committed": False}
    wrong_connection = await client.get(
        "/api/v1/repository-connections/other-github/requests/committed-update"
    )
    assert wrong_connection.status_code == 409
    harness.principal["id"] = "principal:stranger"
    denied = await client.get(f"{prefix}/committed-update")
    assert denied.status_code in (403, 404)


@pytest.mark.parametrize("revoke_during_issuance", [False, True])
@pytest.mark.parametrize("permitted_repository", ["acme/widgets", "ACME/Widgets"])
async def test_app_repository_assignment_uses_its_bound_read_credential(
    harness, monkeypatch, revoke_during_issuance, permitted_repository
):
    from datetime import datetime, timedelta, timezone

    from api_service.services.repository_connections import RepositoryConnectionService
    from moonmind.auth import github_app_wiring
    from moonmind.workflows.executions.repository_contract import RepositoryConnection

    connection = RepositoryConnection.model_validate(
        {
            "schemaVersion": "moonmind.repository-connection.v1",
            "id": "app-connection",
            "provider": "git",
            "hostingService": "github",
            "displayName": "App connection",
            "endpointRef": "https://github.com",
            "allowedOperations": ["read"],
            "clientPolicy": {
                "pinnedVersion": "system",
                "toolBundleRef": "git:system",
                "executableSha256": "system",
            },
            "credential": {
                "source": "github_app",
                "appRef": "github-app:123",
                "installationRef": "456",
                "keyRef": "db://app-key",
                "account": "acme",
                "permittedRepositories": [permitted_repository],
            },
            "ownership": {"ownerRef": "principal:operator", "scopeType": "system"},
        }
    )
    async with harness.maker() as session:
        await RepositoryConnectionService(session).create_connection(
            connection,
            actor_ref="principal:operator",
            request_id="create-app",
            principal_ref="principal:operator",
            principal_scope=("system", None),
        )

    async def read_key(ref):
        if revoke_during_issuance:
            async with harness.maker() as session:
                await RepositoryConnectionService(session).disable_connection(
                    "app-connection",
                    actor_ref="principal:operator",
                    request_id="disable-app",
                    principal_ref="principal:operator",
                    principal_scope=("system", None),
                )
        return b"app-key-fixture"

    monkeypatch.setattr(github_app_wiring, "default_resolve_secret_ref", read_key)
    monkeypatch.setattr(
        github_app_wiring,
        "default_make_jwt_for",
        lambda app_id: lambda key: "app-jwt-fixture",
    )
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path in {
            "/app/installations/456",
            f"/repos/{permitted_repository}/installation",
        }:
            return httpx.Response(
                200,
                json={
                    "id": 456,
                    "app_id": 123,
                    "account": {"id": 10, "login": "acme"},
                    "repository_selection": "selected",
                    "suspended_at": None,
                },
            )
        if request.url.path == "/app/installations/456/access_tokens":
            import json

            assert json.loads(request.content) == {
                "repositories": ["widgets"],
                "permissions": {"contents": "read", "metadata": "read"},
            }
            return httpx.Response(
                201,
                json={
                    "token": "app-installation-fixture",
                    "expires_at": (
                        datetime.now(timezone.utc) + timedelta(minutes=55)
                    ).isoformat(),
                    "permissions": {"contents": "read", "metadata": "read"},
                    "repositories": [
                        {"id": 7, "full_name": "acme/widgets", "name": "widgets"}
                    ],
                },
            )
        assert str(request.url) == "https://api.github.com/repos/acme/widgets"
        assert request.headers["Authorization"] == "Bearer app-installation-fixture"
        return httpx.Response(200, json={"id": 7, "full_name": "acme/widgets"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler)),
    )
    assigned = await harness.client.post(
        "/api/v1/repository-connections/app-connection/assignments",
        json={"requestId": "assign-app", "repository": "acme/widgets"},
    )
    if revoke_during_issuance:
        assert assigned.status_code in (403, 422)
        assert not any(
            request.headers.get("Authorization") == "Bearer app-installation-fixture"
            for request in requests
        )
        assert await _count(harness.maker, RepositoryConnectionAssignment) == 0
        return
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["assignments"][0]["providerRepoId"] == "7"
    assert assigned.json()["assignments"][0]["operations"] == ["read"]
    assert len(requests) == 4
    assert "app-installation-fixture" not in assigned.text
    requests.clear()
    denied = await harness.client.post(
        "/api/v1/repository-connections/app-connection/assignments",
        json={"requestId": "assign-outside", "repository": "acme/outside"},
    )
    assert denied.status_code == 422
    assert requests == []
    current = await harness.client.get("/api/v1/repository-connections/app-connection")
    assert len(current.json()["assignments"]) == 1


# -- GitLab token connections ------------------------------------------------

GITLAB = "https://gitlab.example.com"
TOKEN_GITLAB = "glpat-" + "G" * 20
GITLAB_PROJECT_PATH = b"/api/v4/projects/group%2Fsubgroup%2Fproject"


def _gitlab_body(**overrides) -> dict:
    body = {
        "requestId": "req-gitlab",
        "connectionId": "work-gitlab",
        "displayName": "Work GitLab",
        "token": TOKEN_GITLAB,
        "hostingService": "generic_git",
        "endpointRef": GITLAB,
        "allowedOperations": ["read", "review_request"],
    }
    body.update(overrides)
    return body


def _gitlab_instance(harness, monkeypatch, handler) -> None:
    """Route GitLab clients to ``handler`` and secret reads to the harness DB."""

    monkeypatch.setattr(
        "moonmind.auth.resolvers.db_resolver.async_session_maker", harness.maker
    )
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )


async def test_gitlab_pat_connection_records_its_instance_and_refuses_unsafe_endpoints(
    harness,
):
    client = harness.client
    for endpoint in (
        None,
        "http://gitlab.example.com",
        "https://10.0.0.5",
        "https://localhost",
        "https://user:secret@gitlab.example.com",
        "https://gitlab.example.com?x=1",
        "https://gitlab example.com",
    ):
        refused = await client.post(
            "/api/v1/repository-connections/pat",
            json=_gitlab_body(endpointRef=endpoint),
        )
        assert refused.status_code == 422, (endpoint, refused.text)
    # A GitHub token connection keeps its fixed GitHub endpoint.
    github_endpoint = await client.post(
        "/api/v1/repository-connections/pat",
        json={
            **_create_body("Personal GitHub", "personal-github", "req-1", TOKEN_A),
            "endpointRef": GITLAB,
        },
    )
    assert github_endpoint.status_code == 422
    gitlab_owner = await client.post(
        "/api/v1/repository-connections/pat",
        json=_gitlab_body(githubOwner="g3-qrtr"),
    )
    assert gitlab_owner.status_code == 422
    assert await _count(harness.maker, RepositoryConnectionRecord) == 0
    assert await _count(harness.maker, ManagedSecret) == 0

    created = await client.post(
        "/api/v1/repository-connections/pat",
        json=_gitlab_body(endpointRef=f"{GITLAB}/"),
    )
    assert created.status_code == 201, created.text
    assert TOKEN_GITLAB not in created.text
    body = created.json()
    assert body["hostingService"] == "generic_git"
    assert body["endpoint"] == GITLAB
    assert body["credentialKind"] == "personal_access_token"
    assert body["allowedOperations"] == ["read", "review_request"]
    async with harness.maker() as session:
        record = (
            await session.execute(
                select(RepositoryConnectionRecord).where(
                    RepositoryConnectionRecord.connection_id == "work-gitlab"
                )
            )
        ).scalar_one()
        assert record.provider == "git"
        assert record.credential_config["source"] == "secret_ref"
        secret = (
            await session.execute(
                select(ManagedSecret).where(
                    ManagedSecret.slug
                    == record.credential_config["credentialRef"]["key"]
                )
            )
        ).scalar_one()
        assert secret.ciphertext == TOKEN_GITLAB

    github = await client.post(
        "/api/v1/repository-connections/pat",
        json=_create_body("Personal GitHub", "personal-github", "req-1", TOKEN_A),
    )
    assert github.status_code == 201, github.text
    assert github.json()["hostingService"] == "github"
    assert github.json()["endpoint"] == "https://github.com"


async def test_gitlab_assignment_verifies_a_subgroup_project_with_its_own_token(
    harness, monkeypatch
):
    client = harness.client
    created = await client.post(
        "/api/v1/repository-connections/pat", json=_gitlab_body()
    )
    assert created.status_code == 201, created.text
    requests: list[httpx.Request] = []

    def _gitlab(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["PRIVATE-TOKEN"] == TOKEN_GITLAB
        if request.url.raw_path == GITLAB_PROJECT_PATH:
            return httpx.Response(
                200, json={"id": 314, "path_with_namespace": "group/subgroup/project"}
            )
        return httpx.Response(404, json={"message": "404 Project Not Found"})

    _gitlab_instance(harness, monkeypatch, _gitlab)
    assigned = await client.post(
        "/api/v1/repository-connections/work-gitlab/assignments",
        json={
            "requestId": "req-assign",
            "repository": "group/subgroup/project",
            "operations": ["read", "review_request"],
        },
    )
    assert assigned.status_code == 200, assigned.text
    _assert_no_secret_material(assigned.text)
    assert TOKEN_GITLAB not in assigned.text
    assert assigned.json()["assignments"] == [
        {
            "repository": "group/subgroup/project",
            "providerRepoId": "314",
            "operations": ["read", "review_request"],
            "revision": 1,
            "verified": True,
        }
    ]
    assert [(r.method, str(r.url.host)) for r in requests] == [
        ("GET", "gitlab.example.com")
    ]

    hidden = await client.post(
        "/api/v1/repository-connections/work-gitlab/assignments",
        json={"requestId": "req-hidden", "repository": "group/hidden"},
    )
    assert hidden.status_code == 422
    assert "group/hidden" in hidden.json()["detail"]
    assert await _count(harness.maker, RepositoryConnectionAssignment) == 1

    # GitHub connections still take only the owner/name form.
    await client.post(
        "/api/v1/repository-connections/pat",
        json=_create_body("Personal GitHub", "personal-github", "req-1", TOKEN_A),
    )
    nested = await client.post(
        "/api/v1/repository-connections/personal-github/assignments",
        json={"requestId": "req-nested", "repository": "group/subgroup/project"},
    )
    assert nested.status_code == 422
    assert nested.json()["detail"] == "Use the owner/name form."


@pytest.mark.parametrize(
    ("status_code", "headers", "expected"),
    [
        (302, {"location": "https://gitlab-other.example.com/api/v4/projects/1"}, 422),
        (401, {}, 422),
        (503, {}, 503),
    ],
)
async def test_gitlab_assignment_failures_store_nothing_and_stay_on_the_instance(
    harness, monkeypatch, status_code, headers, expected
):
    client = harness.client
    await client.post("/api/v1/repository-connections/pat", json=_gitlab_body())
    hosts: list[str] = []

    def _gitlab(request: httpx.Request) -> httpx.Response:
        hosts.append(str(request.url.host))
        return httpx.Response(status_code, headers=headers, json={"message": "x"})

    _gitlab_instance(harness, monkeypatch, _gitlab)
    failed = await client.post(
        "/api/v1/repository-connections/work-gitlab/assignments",
        json={"requestId": "req-assign", "repository": "group/subgroup/project"},
    )
    assert failed.status_code == expected, failed.text
    assert TOKEN_GITLAB not in failed.text
    assert hosts and set(hosts) == {"gitlab.example.com"}
    assert await _count(harness.maker, RepositoryConnectionAssignment) == 0


async def test_gitlab_project_is_never_a_routed_github_repository(harness, monkeypatch):
    from api_service.services.repository_connections import RepositoryConnectionService

    client = harness.client
    await client.post(
        "/api/v1/repository-connections/pat",
        json=_create_body("Personal GitHub", "personal-github", "req-1", TOKEN_A),
    )
    await client.post("/api/v1/repository-connections/pat", json=_gitlab_body())

    async def _observe(connection, repository):
        return {"id": "101", "fullName": "acme/widgets"}

    monkeypatch.setattr(router_module, "observe_github_repository", _observe)
    _gitlab_instance(
        harness,
        monkeypatch,
        lambda request: httpx.Response(
            200, json={"id": 7, "path_with_namespace": "acme/widgets"}
        ),
    )
    for connection_id in ("personal-github", "work-gitlab"):
        assigned = await client.post(
            f"/api/v1/repository-connections/{connection_id}/assignments",
            json={"requestId": f"req-{connection_id}", "repository": "acme/widgets"},
        )
        assert assigned.status_code == 200, assigned.text

    async with harness.maker() as session:
        candidates = await RepositoryConnectionService(session).launch_candidates(
            "acme/widgets",
            principal_ref="principal:operator",
            principal_scope=("system", None),
        )
    assert [candidate.connection.id for candidate in candidates] == ["personal-github"]


async def test_omitted_git_connection_follows_the_repository_assignment(
    harness, monkeypatch
):
    """Create has no connection selector, so the assignment picks the connection."""

    from api_service.api.routers.executions import _route_omitted_git_connection

    client = harness.client
    for connection_id, request_id, token in (
        ("personal-github", "req-1", TOKEN_A),
        ("work-github", "req-2", TOKEN_B),
    ):
        await client.post(
            "/api/v1/repository-connections/pat",
            json=_create_body(connection_id, connection_id, request_id, token),
        )

    async def _observe(connection, repository):
        return {"id": "101", "fullName": "acme/widgets"}

    monkeypatch.setattr(router_module, "observe_github_repository", _observe)
    assigned = await client.post(
        "/api/v1/repository-connections/work-github/assignments",
        json={"requestId": "req-assign", "repository": "acme/widgets"},
    )
    assert assigned.status_code == 200, assigned.text

    async def _routed(value):
        async with harness.maker() as session:
            return await _route_omitted_git_connection(
                session, principal="principal:operator", value=value
            )

    target = {
        "provider": "git",
        "repository": {"name": "acme/widgets"},
        "branch": {"name": "feature"},
    }
    assert (await _routed(target))["connectionRef"] == "work-github"
    # An authored connection, an unassigned repository, and a bare name are
    # left for the existing default and routed admission.
    authored = {**target, "connectionRef": "personal-github"}
    assert await _routed(authored) == authored
    unassigned = {**target, "repository": {"name": "acme/gadgets"}}
    assert await _routed(unassigned) == unassigned
    assert await _routed("acme/widgets") == "acme/widgets"

    owner = await client.patch(
        "/api/v1/repository-connections/personal-github",
        json={"requestId": "assign-owner", "expectedPolicyRevision": 1, "githubOwner": "Acme"},
    )
    assert owner.status_code == 200, owner.text
    assert (await _routed(unassigned))["connectionRef"] == "personal-github"
    assert (await _routed(target))["connectionRef"] == "work-github"

    # Two connections assigned the same repository leave nothing to choose.
    again = await client.post(
        "/api/v1/repository-connections/personal-github/assignments",
        json={"requestId": "req-assign-2", "repository": "acme/widgets"},
    )
    assert again.status_code == 200, again.text
    assert await _routed(target) == target


async def test_assignments_inherit_connection_permissions_and_later_changes(
    harness, monkeypatch
):
    client = harness.client
    operations = [
        "read",
        "write",
        "branch_write",
        "review_request",
        "issues",
        "projects",
    ]
    created = await client.post(
        "/api/v1/repository-connections/pat",
        json={
            **_create_body(
                "Personal GitHub", "personal-github", "inherit-create", TOKEN_A
            ),
            "allowedOperations": operations,
        },
    )
    assert created.status_code == 201, created.text

    async def observe(connection, repository):
        return {"id": repository, "fullName": repository}

    monkeypatch.setattr(router_module, "observe_github_repository", observe)
    for index, legacy in enumerate(({}, {"operations": ["read"]})):
        assigned = await client.post(
            "/api/v1/repository-connections/personal-github/assignments",
            json={
                "requestId": f"inherit-assign-{index}",
                "repository": f"acme/repo{index}",
                **legacy,
            },
        )
        assert assigned.status_code == 200, assigned.text
        assert all(
            item["operations"] == operations for item in assigned.json()["assignments"]
        )

    revision = assigned.json()["policyRevision"]
    for index, current in enumerate((["read"], operations)):
        edited = await client.patch(
            "/api/v1/repository-connections/personal-github",
            json={
                "requestId": f"inherit-edit-{index}",
                "expectedPolicyRevision": revision,
                "allowedOperations": current,
            },
        )
        assert edited.status_code == 200, edited.text
        revision = edited.json()["policyRevision"]
        assert len(edited.json()["assignments"]) == 2
        assert all(
            item["operations"] == current and item["revision"] == 1
            for item in edited.json()["assignments"]
        )
