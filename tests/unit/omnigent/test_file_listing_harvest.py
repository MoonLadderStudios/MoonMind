"""Every listed file is saved, or the capture says which part is missing.

The two users of the file harvest run here through the real HTTP client: the
capture of a finished run and the bridge's ``harvest_session``.
Source issues: MoonLadderStudios/MoonMind#5733 and #5734.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from itertools import repeat
from math import ceil
from pathlib import Path
from typing import Any

import httpx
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
from moonmind.workflows.adapters import omnigent_client
from moonmind.workflows.adapters.omnigent_client import OmnigentHttpClient
from tests.helpers.omnigent_files import (
    CHUNK,
    KINDS,
    SESSION,
    WORKSPACE,
    FileServer,
    WireBody,
)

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


async def _capture_run(
    server: FileServer,
    root: Path,
    *,
    client: OmnigentHttpClient | None = None,
    gateway: LocalOmnigentArtifactGateway | None = None,
    terminal_status: str = "completed",
    snapshot: dict[str, Any] | None = None,
    **policy: Any,
):
    return await _build_capture_bundle(
        client=client or server.client(),
        artifact_gateway=gateway or LocalOmnigentArtifactGateway(root=root),
        request=_request(),
        session_id=server.session,
        agent_id="agent-1",
        initial_snapshot=None,
        final_snapshot={
            "id": server.session,
            "status": "idle",
            "items": [],
            **(snapshot or {}),
        },
        first_message_request=None,
        first_message_response=None,
        first_message_posted=True,
        first_message_response_identifiers=None,
        raw_events=[],
        normalized_events=[],
        terminal_status=terminal_status,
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
            proxy = await _proxy(store, server, root)
            await store.mark_terminal("idem-1", status="completed")
            result = await proxy.harvest_session(SESSION)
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


def _content(*parts: int) -> bytes:
    return b"".join(os.urandom(part) for part in parts)


async def _views(
    root: Path, manifest: dict[str, Any]
) -> dict[tuple[str, str], bytes | str]:
    """Return what each view holds for each listed resource: its bytes, or why not."""

    gateway = LocalOmnigentArtifactGateway(root=root)
    views: dict[tuple[str, str], bytes | str] = {}
    for kind in GROUPS:
        for item in manifest[kind]:
            name = item.get("path") or item["fileId"]
            assert ("artifactRef" in item) is not ("unavailable" in item)
            views[kind, name] = (
                await gateway.read_bytes(item["artifactRef"])
                if "artifactRef" in item
                else item["unavailable"]
            )
    return views


async def test_mixed_harvest_downloads_each_stable_file_once(harvest, tmp_path) -> None:
    server = FileServer(0)
    same = {f"same-{i}.bin": _content(100 + i) for i in range(20)}
    for path, content in same.items():
        server.add_file(path, content)
    server.add_file("rewritten.txt", b"first draft", b"final text!")
    server.add_file("src/new.py", b"print('new')\n", workspace=False)
    server.add_file("README.md", b"# Project\n", changed=False)
    server.changed.append({"path": "old.py", "status": "deleted", "bytes": None})
    # A link listed by its own size names another version than its target.
    server.add_file("link", b"target content", changed=False, size=6)
    server.changed.append(
        {"path": "link", "status": "modified", "bytes": 14, "modified_at": 1000}
    )
    server.add_file("listed-big.bin", b"never sent", size=11 * 1024 * 1024)
    over_limit = bytes(10 * 1024 * 1024 + 1)
    server.add_file("understated.bin", over_limit, workspace=False, size=10)
    server.add_session_file("session.log", b"log\n")
    server.add_session_file("core.dump", b"never sent", size=11 * 1024 * 1024)

    manifest, projection = await harvest(server)

    views = await _views(tmp_path / "saved", manifest)
    saved = {
        **{(kind, path): same[path] for kind in list(GROUPS)[:2] for path in same},
        ("changedFiles", "rewritten.txt"): b"first draft",
        ("workspaceFiles", "rewritten.txt"): b"final text!",
        ("changedFiles", "src/new.py"): b"print('new')\n",
        ("workspaceFiles", "README.md"): b"# Project\n",
        ("changedFiles", "link"): b"target content",
        ("workspaceFiles", "link"): b"target content",
        ("sessionFiles", "session.log"): b"log\n",
    }
    assert {
        key: view for key, view in views.items() if isinstance(view, bytes)
    } == saved
    reasons = {key: view for key, view in views.items() if isinstance(view, str)}
    listed = "10485760-byte harvest limit (listed as 11534336 bytes, not downloaded)"
    assert {key: listed in reason for key, reason in reasons.items()} == {
        ("changedFiles", "listed-big.bin"): True,
        ("workspaceFiles", "listed-big.bin"): True,
        ("sessionFiles", "core.dump"): True,
        ("changedFiles", "understated.bin"): False,
        ("changedFiles", "old.py"): False,
    }
    assert "10485760-byte harvest limit (download stopped)" in (
        reasons["changedFiles", "understated.bin"]
    )
    assert "HTTP 404" in reasons["changedFiles", "old.py"]
    assert server.reads == Counter(
        {
            **{f"{WORKSPACE}{path}": 1 for path in same},
            f"{WORKSPACE}rewritten.txt": 2,
            f"{WORKSPACE}src/new.py": 1,
            f"{WORKSPACE}README.md": 1,
            f"{WORKSPACE}old.py": 1,
            f"{WORKSPACE}link": 2,
            f"{WORKSPACE}understated.bin": 1,
            "files/session.log/content": 1,
        }
    )
    assert all(body.closed for body in server.bodies)
    # Each view keeps an artifact of its own, so each keeps its own permissions.
    refs = {
        kind: {item["path"]: item.get("artifactRef") for item in manifest[kind]}
        for kind in ("changedFiles", "workspaceFiles")
    }
    for path in same:
        assert refs["changedFiles"][path] != refs["workspaceFiles"][path]
    assert [
        item["path"] for item in manifest["workspaceFiles"] if item.get("reusedFrom")
    ] == list(same)
    for kind, group in GROUPS.items():
        rows = next(g for g in projection["groups"] if g["groupKey"] == group)
        shown = [(row["status"], row.get("artifactRef")) for row in rows["resources"]]
        assert shown == [
            ("available" if ref else "unavailable", ref)
            for ref in (item.get("artifactRef") for item in manifest[kind])
        ]


@pytest.mark.parametrize(
    ("terminal_status", "snapshot", "reads"),
    [
        ("completed", {}, 1),
        ("failed", {"status": "failed"}, 1),
        ("canceled", {}, 1),
        ("active", {}, 2),
        ("completed", {"status": "running"}, 2),
        ("failed", {"status": None}, 2),
        # A snapshot that MoonMind made up says nothing about the session.
        ("failed", {"id": None, "status": "failed"}, 2),
        ("completed", {"background_task_count": 1}, 2),
    ],
)
async def test_only_an_ended_session_shares_a_download(
    tmp_path, terminal_status, snapshot, reads
) -> None:
    server = FileServer(0)
    server.add_file("report.txt", b"report")

    bundle = await _capture_run(
        server, tmp_path, terminal_status=terminal_status, snapshot=snapshot
    )

    assert server.reads[f"{WORKSPACE}report.txt"] == reads
    manifest = json.loads(await _read(tmp_path, bundle.capture_manifest_ref))
    assert (await _views(tmp_path, manifest)) == {
        ("changedFiles", "report.txt"): b"report",
        ("workspaceFiles", "report.txt"): b"report",
    }


@pytest.mark.parametrize(
    ("view", "update"),
    [
        ("changed", {"modified_at": 999}),
        ("changed", {"modified_at": None}),
        ("changed", {"bytes": None}),
        ("workspace", {"bytes": "6"}),
        # Both listings agree, but not with what was downloaded.
        ("both", {"bytes": 7}),
        ("both", {"modified_at": None}),
    ],
)
async def test_file_without_a_matching_version_is_downloaded_again(
    harvest, view, update
) -> None:
    server = FileServer(0)
    server.add_file("report.txt", b"report")
    if view != "workspace":
        server.changed[0].update(update)
    if view != "changed":
        server.entries["workspaceFiles"][0].update(update)

    manifest, _projection = await harvest(server)

    assert server.reads[f"{WORKSPACE}report.txt"] == 2
    assert manifest["workspaceFiles"][0]["sizeBytes"] == 6
    assert "reusedFrom" not in manifest["workspaceFiles"][0]


async def test_paths_that_differ_only_by_a_leading_slash_are_separate(
    harvest, tmp_path
) -> None:
    server = FileServer(0)
    server.add_file("etc/hosts", b"in the workspace", changed=False)
    server.add_file("/etc/hosts", b"outside of it...", workspace=False)

    manifest, _projection = await harvest(server)

    assert await _views(tmp_path / "saved", manifest) == {
        ("changedFiles", "/etc/hosts"): b"outside of it...",
        ("workspaceFiles", "etc/hosts"): b"in the workspace",
    }


async def test_sessions_never_share_a_download(tmp_path) -> None:
    servers = {name: FileServer(0, session=name) for name in ("session-1", "session-2")}
    for name, server in servers.items():
        server.add_file("report.txt", f"report of {name}".encode())
    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(
            lambda request: servers[request.url.path.split("/")[3]].answer(request)
        ),
    )
    gateway = LocalOmnigentArtifactGateway(root=tmp_path)

    for name, server in servers.items():
        bundle = await _capture_run(server, tmp_path, client=client, gateway=gateway)
        manifest = json.loads(await _read(tmp_path, bundle.capture_manifest_ref))
        assert set((await _views(tmp_path, manifest)).values()) == {
            f"report of {name}".encode()
        }
        assert server.reads[f"{WORKSPACE}report.txt"] == 1


@pytest.mark.parametrize("fault", ["unreadable", "altered"])
async def test_saved_copy_that_cannot_be_verified_is_downloaded_again(
    tmp_path, fault
) -> None:
    class FaultyStore(LocalOmnigentArtifactGateway):
        async def read_bytes(self, artifact_ref: str) -> bytes:
            if fault == "unreadable":
                raise OSError("artifact store is down")
            return b"REPORT"

    server = FileServer(0)
    server.add_file("report.txt", b"report")

    bundle = await _capture_run(server, tmp_path, gateway=FaultyStore(root=tmp_path))

    assert server.reads[f"{WORKSPACE}report.txt"] == 2
    manifest = json.loads(await _read(tmp_path, bundle.capture_manifest_ref))
    assert set((await _views(tmp_path, manifest)).values()) == {b"report"}


async def test_one_harvest_has_a_total_download_limit(harvest, monkeypatch) -> None:
    monkeypatch.setattr(bridge_artifacts, "_MAX_OMNIGENT_HARVEST_BYTES", 10 * CHUNK)
    server = FileServer(0)
    server.add_file("small", b"fits", changed=False)
    for i in range(6):
        server.add_file(f"changed-{i}", _content(2 * CHUNK - 1))
    server.add_file("unlisted", _content(2 * CHUNK), changed=False)
    server.entries["workspaceFiles"][-1].update(bytes=None)
    server.add_session_file("session.log", _content(2 * CHUNK))

    manifest, projection = await harvest(server)

    limits = manifest["capturePolicy"]["limits"]
    assert limits["maxTotalBytes"] == 10 * CHUNK
    assert server.sent <= 10 * CHUNK + CHUNK
    assert _saved(manifest, "workspaceFiles") == [
        "small",
        *(f"changed-{i}" for i in range(5)),
    ]
    reason = "left of the 655360-byte total harvest limit"
    for kind, name in (
        ("changedFiles", "changed-5"),
        ("workspaceFiles", "changed-5"),
        ("workspaceFiles", "unlisted"),
        ("sessionFiles", "session.log"),
    ):
        [item] = [i for i in manifest[kind] if name in (i.get("path"), i.get("fileId"))]
        assert reason in item["unavailable"]
    assert projection["completeness"] == "degraded"


async def test_refused_downloads_count_toward_the_total(harvest, monkeypatch) -> None:
    monkeypatch.setattr(bridge_artifacts, "_MAX_OMNIGENT_CONTENT_BYTES", 2 * CHUNK)
    monkeypatch.setattr(bridge_artifacts, "_MAX_OMNIGENT_HARVEST_BYTES", 8 * CHUNK)
    server = FileServer(0)
    for i in range(50):
        server.add_file(f"understated-{i}", bytes(20 * CHUNK), workspace=False, size=1)

    manifest, _projection = await harvest(server)

    # Once nothing is left, each file costs at most the chunk that proves it.
    assert server.sent <= (8 + 50) * CHUNK
    reasons = [item["unavailable"] for item in manifest["changedFiles"]]
    assert "131072-byte harvest limit" in reasons[0]
    assert "0 bytes left of the 524288-byte total harvest limit" in reasons[-1]


@pytest.mark.parametrize("size", [3, 6])
async def test_retried_download_stays_within_the_total(
    tmp_path, monkeypatch, size
) -> None:
    monkeypatch.setattr(omnigent_client, "_CONNECT_OUTAGE_RETRY_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(bridge_artifacts, "_MAX_OMNIGENT_CONTENT_BYTES", 6 * CHUNK)
    monkeypatch.setattr(bridge_artifacts, "_MAX_OMNIGENT_HARVEST_BYTES", 10 * CHUNK)
    server = FileServer(0)
    server.add_file("first.bin", _content(2 * CHUNK), workspace=False)
    retried = _content(size * CHUNK)
    server.add_file("retried.bin", retried, workspace=False)

    def cut_off():
        yield from repeat(b"x" * CHUNK, 5)
        raise httpx.ReadError("connection lost")

    cut = WireBody(cut_off())

    async def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("retried.bin") and not cut.sent:
            attachment = {"Content-Disposition": "attachment"}
            return httpx.Response(200, stream=cut, headers=attachment)
        return await server.answer(request)

    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(answer),
        connect_outage_grace_seconds=30.0,
    )
    bundle = await _capture_run(server, tmp_path, client=client)

    # Two chunks for the first file, five before the cut, and three are left.
    manifest = json.loads(await _read(tmp_path, bundle.capture_manifest_ref))
    view = (await _views(tmp_path, manifest))["changedFiles", "retried.bin"]
    if size == 3:
        assert view == retried
    else:
        assert "bytes left of the 655360-byte total harvest limit" in view
    assert cut.sent == 5 * CHUNK
    assert cut.sent + server.sent <= 10 * CHUNK + CHUNK
    assert all(body.closed for body in [cut, *server.bodies])


async def test_preview_is_charged_for_all_that_it_downloads(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(bridge_artifacts, "_MAX_OMNIGENT_HARVEST_BYTES", 10 * CHUNK)
    server = FileServer(1)
    content = "\x01" * (2 * CHUNK)
    preview = {
        "object": "session.environment.filesystem.file_content",
        "path": "file-0",
        "encoding": "utf-8",
        "bytes": len(content),
        "truncated": False,
        "content": content,
    }
    body = WireBody.of(json.dumps(preview).encode())

    async def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/filesystem/file-0"):
            json_type = {"Content-Type": "application/json"}
            return httpx.Response(200, stream=body, headers=json_type)
        return await server.answer(request)

    client = OmnigentHttpClient(
        base_url="https://omnigent.test", transport=httpx.MockTransport(answer)
    )
    bundle = await _capture_run(server, tmp_path, client=client)

    manifest = json.loads(await _read(tmp_path, bundle.capture_manifest_ref))
    [item] = manifest["workspaceFiles"]
    assert "of the 655360-byte total harvest limit" in item["unavailable"]
    assert body.sent <= 10 * CHUNK + CHUNK
    assert body.closed


async def test_spent_total_still_tells_empty_and_deleted_files_apart(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(bridge_artifacts, "_MAX_OMNIGENT_HARVEST_BYTES", CHUNK)
    server = FileServer(0)
    server.add_file("big.bin", bytes(3 * CHUNK), workspace=False, size=1)
    server.add_file("empty.txt", b"", workspace=False)
    server.changed.append({"path": "old.py", "status": "deleted", "bytes": None})

    bundle = await _capture_run(server, tmp_path)

    manifest = json.loads(await _read(tmp_path, bundle.capture_manifest_ref))
    big, empty, old = manifest["changedFiles"]
    assert "total harvest limit" in big["unavailable"]
    assert empty["sizeBytes"] == 0
    assert old["changeStatus"] == "deleted"


@pytest.mark.parametrize("kind", [*KINDS, "changedFiles"])
async def test_listing_over_the_limit_is_reported_without_its_files(
    harvest, monkeypatch, kind
) -> None:
    monkeypatch.setattr(bridge_artifacts, "_MAX_OMNIGENT_CONTENT_BYTES", 4096)
    server = FileServer(2)
    server.changed = [{"path": "src/app.py"}]
    rows = server.changed if kind == "changedFiles" else server.entries[kind]
    rows[0]["name"] = "x" * 4096

    manifest, projection = await harvest(server)

    assert "4096-byte harvest limit" in manifest[f"{kind}Unavailable"]
    assert kind not in manifest
    for other in set(GROUPS) - {kind}:
        assert all(item.get("artifactRef") for item in manifest[other])
    assert projection["completeness"] == "degraded"


@pytest.mark.parametrize("limit", ["listed", "total"])
async def test_file_left_out_by_a_limit_is_missing_evidence(
    store, tmp_path, monkeypatch, limit
) -> None:
    server = FileServer(0)
    server.add_file("big.bin", bytes(4 * CHUNK), changed=False)
    name = "CONTENT" if limit == "listed" else "HARVEST"
    monkeypatch.setattr(bridge_artifacts, f"_MAX_OMNIGENT_{name}_BYTES", 2 * CHUNK)

    strict = await _capture_run(server, tmp_path / "strict", requireFullEvidence=True)
    proxy = await _proxy(store, server, tmp_path / "saved")
    harvested = await proxy.harvest_session(SESSION)
    with pytest.raises(OmnigentBridgeError):
        await proxy.delete_session(SESSION)

    assert strict.resource_harvest_failure_class == "system_error"
    assert "workspaceFiles_content_unavailable" in {
        row["code"] for row in harvested["moonmind"]["diagnostics"]
    }
    assert not server.reads
    assert server.exists


@pytest.mark.parametrize("kind", KINDS)
async def test_pages_of_one_listing_share_its_limit(harvest, monkeypatch, kind) -> None:
    monkeypatch.setattr(bridge_artifacts, "_MAX_OMNIGENT_CONTENT_BYTES", 1024)
    server = FileServer(50, page_size=10)

    manifest, _projection = await harvest(server)

    assert 10 <= len(_saved(manifest, kind)) < 50
    assert manifest["incompleteListings"][kind] == "listing_read_failed"
    assert "left of the 1024-byte total harvest limit" in manifest[f"{kind}Incomplete"]
