"""Every listed file is saved, or the capture says which part is missing.

The two users of the file harvest run here through the real HTTP client: the
capture of a finished run and the bridge's ``harvest_session``.
Source issue: MoonLadderStudios/MoonMind#5733.
"""

from __future__ import annotations

import json
from math import ceil
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.db.models import Base
from moonmind.omnigent import bridge_artifacts
from moonmind.omnigent.bridge_artifacts import (
    LocalOmnigentArtifactGateway,
    _build_capture_bundle,
)
from moonmind.omnigent.bridge_config import parse_bridge_config
from moonmind.omnigent.bridge_proxy import (
    OmnigentBridgeError,
    OmnigentBridgeSessionProxy,
)
from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from tests.helpers.omnigent_files import KINDS, SESSION, FileServer

pytestmark = pytest.mark.asyncio

GROUPS = {
    "changedFiles": "changed_files",
    "workspaceFiles": "workspace_files",
    "sessionFiles": "session_files",
}


@pytest_asyncio.fixture()
async def store(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/bridge.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield OmnigentBridgeSessionStore(
        sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    )
    await engine.dispose()


def _request() -> AgentExecutionRequest:
    return AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="corr-1",
        idempotencyKey="idem-1",
    )


async def _proxy(store, server: FileServer, root: Path) -> OmnigentBridgeSessionProxy:
    await store.get_or_create(
        request=_request(),
        endpoint_ref="default",
        agent_id="agent-1",
        agent_name="codex",
        target_metadata={},
        workflow_id="mm:w1",
        agent_run_id="ar-1",
    )
    await store.attach_session("idem-1", SESSION)
    await store.record_session_created("idem-1", session_id=SESSION)
    return OmnigentBridgeSessionProxy(
        run_store=store,
        client=server.client(),
        artifact_gateway=LocalOmnigentArtifactGateway(root=root),
        default_agent_name="codex",
        config=parse_bridge_config(
            {"sessionDefaults": {"deleteProviderSessionAfterHarvest": True}}
        ),
    )


async def _capture_run(server: FileServer, root: Path, **policy: Any):
    return await _build_capture_bundle(
        client=server.client(),
        artifact_gateway=LocalOmnigentArtifactGateway(root=root),
        request=_request(),
        session_id=SESSION,
        agent_id="agent-1",
        initial_snapshot=None,
        final_snapshot={"id": SESSION, "status": "idle", "items": []},
        first_message_request=None,
        first_message_response=None,
        first_message_posted=True,
        first_message_response_identifiers=None,
        raw_events=[],
        normalized_events=[],
        terminal_status="completed",
        diagnostics={},
        harvest_resources=True,
        capture_policy=policy or None,
    )


@pytest.fixture(params=["finished_run", "bridge_harvest"])
def harvest(request, store, tmp_path):
    """Return a function that harvests a server's files as one of the two users."""

    async def run(server: FileServer) -> tuple[dict[str, Any], dict[str, Any]]:
        root = tmp_path / "saved"
        if request.param == "finished_run":
            bundle = await _capture_run(server, root)
            ref, projection = bundle.capture_manifest_ref, bundle.resource_projection
        else:
            result = await (await _proxy(store, server, root)).harvest_session(SESSION)
            ref, projection = result["captureManifestRef"], result["resources"]
            missing = result["moonmind"]["diagnostics"]
            assert (result["status"] == "incomplete") is any(
                row["requiredForDeletion"] for row in missing
            )
        return json.loads(await _read(root, ref)), projection

    return run


async def _read(root: Path, ref: str) -> str:
    return await LocalOmnigentArtifactGateway(root=root).read_text(ref)


def _saved(manifest: dict[str, Any], kind: str) -> list[str]:
    key = "path" if kind == "workspaceFiles" else "fileId"
    return [item[key] for item in manifest[kind] if item.get("artifactRef")]


def _files(count: int) -> list[str]:
    return [f"file-{i}" for i in range(count)]


def _notices(projection: dict[str, Any], kind: str) -> list[str]:
    """Return what the resource panel says about the listing as a whole."""

    group = next(g for g in projection["groups"] if g["groupKey"] == GROUPS[kind])
    return [
        row["unavailableReason"]
        for row in group["resources"]
        if row["label"].endswith("incomplete")
    ]


@pytest.mark.parametrize("page_size", [1000, 20, 7])
@pytest.mark.parametrize("count", [0, 20, 21, 30, 100, 101])
async def test_every_file_up_to_the_cap_is_saved_once(
    harvest, tmp_path, count, page_size
) -> None:
    server = FileServer(count, page_size=page_size)

    manifest, projection = await harvest(server)

    expected = _files(min(count, 100))
    for kind in KINDS:
        assert _saved(manifest, kind) == expected
        assert len(server.listed[kind]) == max(1, ceil(len(expected) / page_size))
        assert {query["limit"] for query in server.listed[kind]} == {"100"}
        assert bool(_notices(projection, kind)) is (count > 100)
    over_cap = {kind: "listing_truncated" for kind in KINDS} if count > 100 else {}
    assert manifest.get("incompleteListings", {}) == over_cap
    assert projection["completeness"] == ("degraded" if over_cap else "complete")
    for item in manifest["workspaceFiles"]:
        saved = await _read(tmp_path / "saved", item["artifactRef"])
        assert saved.endswith(f"/filesystem/{item['path']}")


@pytest.mark.parametrize("page_size", [1000, 20])
async def test_directories_do_not_hide_files(harvest, page_size) -> None:
    server = FileServer(20, directories=15, page_size=page_size)

    manifest, projection = await harvest(server)

    assert _saved(manifest, "workspaceFiles") == _files(20)
    skipped = [i["path"] for i in manifest["workspaceFiles"] if i.get("skipped")]
    assert skipped == [f"dir-{i}" for i in range(15)]
    assert len(server.listed["workspaceFiles"]) == ceil(35 / page_size)
    assert projection["completeness"] == "complete"


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    ("fault", "requests", "saved", "reason"),
    [
        ("cursor_ignored", 2, 20, "listing_cursor_invalid"),
        ("empty_page", 2, 20, "listing_cursor_invalid"),
        ("no_cursor", 1, 20, "listing_cursor_invalid"),
        ("error", 2, 20, "listing_read_failed"),
        ("not_a_listing", 2, 20, "unrecognized_listing"),
    ],
)
async def test_interrupted_listing_keeps_its_files_and_says_why(
    harvest, kind, fault, requests, saved, reason
) -> None:
    server = FileServer(50, page_size=20, fault=fault, faulty=kind)

    manifest, projection = await harvest(server)

    assert _saved(manifest, kind) == _files(saved)
    assert len(server.listed[kind]) == requests
    assert manifest["incompleteListings"] == {kind: reason}
    # The listing was read, so it is not reported as unavailable.
    assert f"{kind}Unavailable" not in manifest
    assert projection["completeness"] == "degraded"
    [notice] = _notices(projection, kind)
    assert projection["unavailableReasons"][f"{kind}Incomplete"] == notice
    assert ("HTTP 503" in notice) is (fault == "error")
    [other] = set(KINDS) - {kind}
    assert _saved(manifest, other) == _files(50)
    assert not _notices(projection, other)


async def test_time_limit_keeps_the_pages_already_read(harvest, monkeypatch) -> None:
    monkeypatch.setattr(bridge_artifacts, "_OMNIGENT_HARVEST_TIMEOUT_SECONDS", 1)
    server = FileServer(50, page_size=20, fault="hang", faulty="sessionFiles")

    manifest, projection = await harvest(server)

    assert len(server.listed["sessionFiles"]) == 2
    assert manifest["incompleteListings"] == {
        "sessionFiles": "listing_deadline_exceeded"
    }
    # No time is left for their contents, which is a separate fact.
    assert [item["fileId"] for item in manifest["sessionFiles"]] == _files(20)
    assert all("deadline" in item["unavailable"] for item in manifest["sessionFiles"])
    assert projection["completeness"] == "degraded"


@pytest.mark.parametrize(("count", "complete"), [(30, True), (101, False)])
async def test_response_without_paging_fields_is_read_once(
    harvest, count, complete
) -> None:
    server = FileServer(count, fault="unpaginated")

    manifest, _projection = await harvest(server)

    assert _saved(manifest, "workspaceFiles") == _files(min(count, 100))
    assert len(server.listed["workspaceFiles"]) == 1
    reasons = manifest.get("incompleteListings", {})
    assert reasons.get("workspaceFiles") == (None if complete else "listing_truncated")


async def test_saved_index_keeps_each_page_as_the_server_sent_it(
    harvest, tmp_path
) -> None:
    server = FileServer(50, page_size=20, fault="error")

    manifest, _projection = await harvest(server)

    root = tmp_path / "saved"
    partial = json.loads(await _read(root, manifest["workspaceFilesIndexRef"]))
    whole = json.loads(await _read(root, manifest["sessionFilesIndexRef"]))
    first = server.page("workspaceFiles", {"limit": "100"})
    assert partial["pages"] == [{"after": None, "response": first}]
    assert partial["incomplete"] == "listing_read_failed"
    assert "HTTP 503" in partial["error"]
    assert [page["after"] for page in whole["pages"]] == [None, "file-19", "file-39"]
    assert [len(page["response"]["data"]) for page in whole["pages"]] == [20, 20, 10]
    assert (whole["incomplete"], whole["error"]) == (None, None)


async def test_full_group_still_shows_what_it_is_missing(harvest) -> None:
    _manifest, projection = await harvest(FileServer(101))

    for kind in KINDS:
        group = next(g for g in projection["groups"] if g["groupKey"] == GROUPS[kind])
        notice, *files = group["resources"]
        # The panel shows only the first rows of a group.
        assert notice["status"] == "unavailable"
        assert "100" in notice["unavailableReason"]
        assert [row["status"] for row in files] == ["available"] * 100


async def test_changed_files_over_the_cap_are_reported(harvest) -> None:
    server = FileServer(0)
    server.changed = [{"path": f"src/{i}.py"} for i in range(101)]

    manifest, projection = await harvest(server)

    assert len(manifest["changedFiles"]) == 100
    assert manifest["incompleteListings"] == {"changedFiles": "listing_truncated"}
    assert projection["completeness"] == "degraded"
    assert _notices(projection, "changedFiles")


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("fault", [None, "error", "cursor_ignored"])
async def test_only_required_evidence_fails_on_an_incomplete_listing(
    tmp_path, fault, kind, strict
) -> None:
    server = FileServer(50, page_size=20, fault=fault, faulty=kind)

    bundle = await _capture_run(server, tmp_path, requireFullEvidence=strict)

    fails = strict and fault is not None
    assert bundle.resource_harvest_failure_class == ("system_error" if fails else None)
    assert bundle.optional_harvest_failed is (fault is not None)
    assert bundle.resource_projection["completeness"] == (
        "required_missing" if fails else "degraded" if fault else "complete"
    )


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    ("count", "fault", "reason"),
    [
        (101, None, "listing_truncated"),
        (50, "error", "listing_read_failed"),
        (50, "cursor_ignored", "listing_cursor_invalid"),
        (50, "empty_page", "listing_cursor_invalid"),
    ],
)
async def test_incomplete_listing_never_permits_a_deletion(
    store, tmp_path, count, fault, reason, kind
) -> None:
    server = FileServer(count, page_size=20, fault=fault, faulty=kind)
    proxy = await _proxy(store, server, tmp_path / "saved")

    harvested = await proxy.harvest_session(SESSION)
    with pytest.raises(OmnigentBridgeError) as refused:
        await proxy.delete_session(SESSION)

    codes = {row["code"] for row in harvested["moonmind"]["diagnostics"]}
    assert f"{kind}_{reason}" in codes
    assert refused.value.code == "omnigent_bridge_harvest_required"
    assert server.exists


async def test_listing_read_over_several_pages_permits_a_deletion(
    store, tmp_path
) -> None:
    server = FileServer(100, page_size=7)
    proxy = await _proxy(store, server, tmp_path / "saved")

    assert (await proxy.harvest_session(SESSION))["status"] == "completed"
    await proxy.delete_session(SESSION)

    assert not server.exists
