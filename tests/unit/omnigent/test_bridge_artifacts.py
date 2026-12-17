"""Unit tests for Omnigent bridge artifact publishing and resource harvesting."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from moonmind.omnigent import bridge_artifacts
from moonmind.omnigent.bridge_artifacts import (
    LocalOmnigentArtifactGateway,
    OmnigentArtifactError,
    OmnigentCaptureBundle,
    TemporalOmnigentArtifactGateway,
    _build_capture_bundle_impl,
    _associate_resource_events,
    _capture_resource_projection,
    _reconcile_changed_file_evidence,
    _redacted_endpoint_url,
    build_omnigent_terminal_refs,
)
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from moonmind.workflows.adapters.omnigent_client import (
    OmnigentHttpClient,
    OmnigentResourceTooLargeError,
)
from moonmind.workflows.temporal.artifacts import TemporalArtifactValidationError
from tests.helpers.omnigent_children import (
    PARENT,
    ChildSessionProvider,
    child_created,
    child_updated,
    delegated_item,
)
from tests.helpers.omnigent_journal import SavedJournal
from tests.helpers.omnigent_session_reads import (
    UNKNOWN_USAGE,
    USAGE,
    SessionReadProvider,
    read_session,
)
from tests.helpers.omnigent_transcript import (
    TranscriptProvider,
    capture_finished_session,
)


def _request() -> AgentExecutionRequest:
    return AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        executionProfileRef="profile:test",
        correlationId="corr-1",
        idempotencyKey="idem-1",
    )


def _step_request() -> AgentExecutionRequest:
    payload = _request().model_dump(by_alias=True, mode="json")
    payload.update(
        {
            "stepExecution": {
                "schemaVersion": "v1",
                "workflowId": "workflow-1",
                "runId": "run-1",
                "logicalStepId": "step-a",
                "executionOrdinal": 1,
                "stepExecutionId": "workflow-1:run-1:step-a:execution:1",
                "runtimeContextPolicy": "fresh_agent_run",
            },
        }
    )
    return AgentExecutionRequest.model_validate(payload)


@pytest.mark.asyncio
async def test_repeated_local_artifact_names_preserve_each_attempt(tmp_path):
    gateway = LocalOmnigentArtifactGateway(root=tmp_path)
    refs = [
        await gateway.write_json(
            request=_request(),
            name="generic-host-cleanup.json",
            payload={"admissionEpoch": epoch},
            link_type="evidence.cleanup",
        )
        for epoch in (1, 2, 1)
    ]
    # Existing persisted refs retain their original read path.
    legacy = tmp_path / "corr-1" / "historical.json"
    legacy.write_text('{"admissionEpoch": 0}')
    assert json.loads(
        await gateway.read_bytes("artifact://omnigent/corr-1/historical.json")
    ) == {"admissionEpoch": 0}
    assert refs[0] != refs[1]
    assert refs[0] == refs[2]
    assert json.loads(await gateway.read_bytes(refs[0])) == {"admissionEpoch": 1}
    assert json.loads(await gateway.read_bytes(refs[1])) == {"admissionEpoch": 2}


def test_provider_endpoint_provenance_is_accepted_but_credentials_are_redacted() -> (
    None
):
    assert (
        _redacted_endpoint_url(
            "https://provider-user:provider-password@omnigent.example:8443/v1/?token=secret#session"
        )
        == "https://omnigent.example:8443/v1"
    )
    assert _redacted_endpoint_url("provider-native-session-id") == "redacted"


def test_durable_artifact_gateway_accepts_only_temporal_artifact_ids() -> None:
    assert TemporalOmnigentArtifactGateway._artifact_id("artifact:art_123") == "art_123"
    assert TemporalOmnigentArtifactGateway._artifact_id("art_456") == "art_456"

    with pytest.raises(OmnigentArtifactError, match="Unsupported durable artifact ref"):
        TemporalOmnigentArtifactGateway._artifact_id(
            "artifact://omnigent/local-only/evidence.json"
        )


def test_durable_artifact_gateway_links_generic_evidence_to_step_execution() -> None:
    link = TemporalOmnigentArtifactGateway._execution_link(
        _step_request(),
        name="host-attestation.json",
        link_type="evidence.host",
    )

    assert link is not None
    assert link.workflow_id == "workflow-1"
    assert link.run_id == "run-1"
    assert link.link_type == "evidence.host"
    assert link.created_by_activity_type == "integration.omnigent.execute"


class FakeHarvestClient:
    async def list_changed_files(self, _session_id: str, **_: Any) -> dict[str, Any]:
        return {"items": [{"path": "src/app.py"}]}

    async def list_workspace_files(self, _session_id: str, **_: Any) -> dict[str, Any]:
        return {
            "items": [
                {"path": "README.md", "type": "file"},
                {"path": "src", "type": "directory"},
            ]
        }

    async def get_workspace_file(self, _session_id: str, path: str, **_: Any) -> bytes:
        return {
            "README.md": b"# Fake repo\n",
            "src/app.py": b"print('fake')\n",
        }[path]

    async def get_workspace_diff(self, _session_id: str, path: str, **_: Any) -> bytes:
        return f"diff --git a/{path} b/{path}\n".encode("utf-8")

    async def list_session_files(self, _session_id: str, **_: Any) -> dict[str, Any]:
        return {"items": [{"id": "file-1", "filename": "session.txt"}]}

    async def get_session_file_content(
        self, _session_id: str, _file_id: str, **_: Any
    ) -> bytes:
        return b"session file evidence\n"

    async def get_session(self, session_id: str) -> dict[str, Any]:
        return {"id": session_id, "status": "completed"}


class OversizedHarvestClient(FakeHarvestClient):
    async def _refuse(self, *_: Any, max_bytes: int, **_kwargs: Any) -> bytes:
        raise OmnigentResourceTooLargeError(max_bytes)

    get_workspace_file = get_workspace_diff = get_session_file_content = _refuse


class RecordingGateway(LocalOmnigentArtifactGateway):
    """Remembers the name and link type behind every ref it returns."""

    def __init__(self, *, root: Path) -> None:
        super().__init__(root=root)
        self.saved: dict[str, tuple[str, str]] = {}

    async def write_bytes(self, *, name: str, link_type: str, **kwargs: Any) -> str:
        ref = await super().write_bytes(name=name, link_type=link_type, **kwargs)
        self.saved[ref] = (name, link_type)
        return ref


async def _harvest(
    client: Any, root: Path, *, raw_events: list[dict[str, Any]] | None = None
) -> tuple[dict[str, Any], RecordingGateway]:
    """Capture a finished session's resources and return the saved manifest."""

    gateway = RecordingGateway(root=root)
    bundle = await _build_capture_bundle_impl(
        client=client,
        artifact_gateway=gateway,
        request=_request(),
        session_id="session-1",
        agent_id="agent-1",
        initial_snapshot=None,
        final_snapshot={"id": "session-1", "status": "completed"},
        first_message_request=None,
        first_message_response=None,
        first_message_posted=True,
        first_message_response_identifiers=None,
        journal=SavedJournal(raw_events or []),
        terminal_status="completed",
        diagnostics={},
        harvest_resources=True,
    )
    return json.loads(await gateway.read_text(bundle.capture_manifest_ref)), gateway


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_contract", ["download", "capped-json"])
async def test_resource_harvester_preserves_download_or_records_preview_unavailable(
    tmp_path, provider_contract
):
    body = b"complete report line\n" * 2500
    preview = b"".join(body.splitlines(keepends=True)[:2000])
    assert len(preview) < len(body) < 10 * 1024 * 1024

    def handler(request):
        path = request.url.path
        if path.endswith(("/changes", "/filesystem")):
            return httpx.Response(200, json={"data": [{"path": "report.txt"}]})
        if path.endswith("/filesystem/report.txt"):
            assert request.url.params["download"] == "true"
            if provider_contract == "download":
                return httpx.Response(
                    200,
                    content=body,
                    headers={
                        "Content-Disposition": 'attachment; filename="report.txt"',
                        "Content-Type": "text/plain; charset=utf-8",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "object": "session.environment.filesystem.file_content",
                    "path": "report.txt",
                    "content": preview.decode(),
                    "encoding": "utf-8",
                    "bytes": len(preview),
                    "truncated": True,
                },
            )
        if path.endswith("/diff/report.txt"):
            return httpx.Response(
                200,
                json={
                    "object": "session.environment.filesystem.file_diff",
                    "path": "report.txt",
                    "before": "old\n",
                    "after": preview.decode(),
                },
            )
        assert path.endswith("/resources/files")
        return httpx.Response(200, json={"data": []})

    client = OmnigentHttpClient(
        base_url="https://omnigent.test", transport=httpx.MockTransport(handler)
    )
    manifest, gateway = await _harvest(client, tmp_path)
    for group in ("changedFiles", "workspaceFiles"):
        item = manifest[group][0]
        if provider_contract == "download":
            assert await gateway.read_bytes(item["artifactRef"]) == body
        else:
            assert "truncated" in item["unavailable"]
            assert "artifactRef" not in item
    assert manifest["patchUnavailable"] is True
    assert "comparison" in manifest["workspaceDiffsUnavailable"]
    assert not manifest.get("workspaceDiffs")
    assert not list(tmp_path.rglob("*.diff"))


def test_resource_reconciliation_accepts_explicit_null_lists() -> None:
    manifest = {"workspaceDiffs": None, "changedFiles": None, "sessionFiles": None}

    _reconcile_changed_file_evidence(manifest)
    _associate_resource_events(manifest, {})


def test_local_artifact_refs_do_not_advertise_unresolvable_ui_actions() -> None:
    projection = _capture_resource_projection(
        {
            "changedFiles": [
                {
                    "path": "src/app.py",
                    "artifactRef": "artifact://omnigent/corr/src/app.py",
                }
            ]
        }
    )

    resource = projection["groups"][0]["resources"][0]
    assert resource["status"] == "available"
    assert resource["previewAvailable"] is False
    assert resource["downloadAvailable"] is False


def test_required_evidence_failure_is_reflected_in_bridge_terminal_refs() -> None:
    refs = build_omnigent_terminal_refs(
        OmnigentCaptureBundle(
            output_refs=["artifact://omnigent/corr/output"],
            diagnostics_ref="artifact://omnigent/corr/diagnostics",
            resource_harvest_failure_class="system_error",
        ),
        terminal_status="completed",
        final_snapshot={"summary": "done"},
    )

    assert refs["failureClass"] == "system_error"
    assert refs["failureCode"] == "omnigent_required_resource_evidence_missing"
    assert "evidence" in refs["summary"].lower()


@pytest.mark.asyncio
async def test_read_bytes_roundtrips_written_artifact(tmp_path) -> None:
    gateway = LocalOmnigentArtifactGateway(root=tmp_path)
    ref = await gateway.write_bytes(
        request=_request(),
        name="output.bin",
        payload=b"captured-evidence",
        link_type="input.attachment",
    )

    assert await gateway.read_bytes(ref) == b"captured-evidence"


@pytest.mark.asyncio
async def test_capture_policy_disables_stream_and_evidence_artifacts(tmp_path) -> None:
    gateway = LocalOmnigentArtifactGateway(root=tmp_path)

    bundle = await _build_capture_bundle_impl(
        client=FakeHarvestClient(),
        artifact_gateway=gateway,
        request=_request(),
        session_id="session-1",
        agent_id="agent-1",
        initial_snapshot={"id": "session-1"},
        final_snapshot={"id": "session-1", "status": "completed"},
        first_message_request={"parts": [{"text": "read the repository"}]},
        first_message_response={"id": "message-1"},
        first_message_posted=True,
        first_message_response_identifiers={"messageId": "message-1"},
        journal=SavedJournal(
            [{"type": "session.completed"}], [{"type": "session.completed"}]
        ),
        terminal_status="completed",
        diagnostics={},
        harvest_resources=True,
        capture_policy={"stream": False, "evidence": False},
    )

    assert "rawSseStreamRef" not in bundle.metadata_refs
    assert "normalizedEventStreamRef" not in bundle.metadata_refs
    assert "finalSnapshotRef" not in bundle.metadata_refs
    captured_names = {path.name for path in tmp_path.rglob("*") if path.is_file()}
    assert "runtime.omnigent.sse.raw.jsonl" not in captured_names
    assert "runtime.omnigent.snapshot.initial.json" not in captured_names
    assert "output.omnigent.snapshot.final.json" not in captured_names


@pytest.mark.asyncio
async def test_capture_redacts_credentials_from_provider_snapshots(tmp_path) -> None:
    gateway = LocalOmnigentArtifactGateway(root=tmp_path)
    fake_token = "ghp_" + "a" * 36
    credential_url = (
        f"https://x-access-token:{fake_token}@github.com/example/repository.git"
    )
    snapshot = {
        "id": "session-1",
        "status": "completed",
        "items": [
            {
                "type": "function_call_output",
                "data": {"output": f"origin\t{credential_url} (fetch)"},
            }
        ],
    }

    bundle = await _build_capture_bundle_impl(
        client=None,
        artifact_gateway=gateway,
        request=_request(),
        session_id="session-1",
        agent_id="agent-1",
        initial_snapshot=snapshot,
        final_snapshot=snapshot,
        first_message_request=None,
        first_message_response=None,
        first_message_posted=True,
        first_message_response_identifiers=None,
        journal=None,
        terminal_status="completed",
        diagnostics={},
        harvest_resources=False,
    )

    initial = await gateway.read_text(bundle.metadata_refs["initialSnapshotRef"])
    final = await gateway.read_text(bundle.metadata_refs["finalSnapshotRef"])
    expected = {
        **snapshot,
        "items": [
            {
                "type": "function_call_output",
                "data": {
                    "output": "origin\thttps://[REDACTED_USERINFO]@github.com/example/repository.git (fetch)"
                },
            }
        ],
    }
    for captured in (initial, final):
        assert fake_token not in captured
        assert "x-access-token" not in captured
        assert credential_url not in captured
        assert json.loads(captured) == expected


async def _capture_transcript(
    root: Path,
    provider: TranscriptProvider,
    *,
    answer: Callable[[httpx.Request], Awaitable[httpx.Response]] | None = None,
    final_snapshot: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Capture a finished turn and return its saved snapshot and manifest."""

    bundle = await capture_finished_session(
        provider,
        root,
        transport=httpx.MockTransport(answer) if answer else None,
        final_snapshot=final_snapshot,
    )
    # Losing old messages never turns a finished step into a failed one.
    assert bundle.resource_harvest_failure_class is None
    gateway = LocalOmnigentArtifactGateway(root=root)
    saved = [
        json.loads(await gateway.read_text(bundle.metadata_refs[key]))
        for key in ("finalSnapshotRef", "captureManifestRef")
    ]
    return saved[0], saved[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 99, 100, 101, 2500])
async def test_every_capture_saves_the_whole_transcript(tmp_path, count) -> None:
    provider = TranscriptProvider("session-1", count)

    saved, manifest = await _capture_transcript(tmp_path, provider)

    assert [item["id"] for item in saved["items"]] == [
        f"item-{index}" for index in range(count)
    ]
    assert saved["moonmindTranscriptGap"] is None
    assert manifest["evidenceCompleteness"]["status"] == "complete"
    assert "transcriptUnavailable" not in manifest
    # A snapshot below its own limit already holds everything.
    assert bool(provider.item_reads) == (count >= 100)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "gap", "saved_items"),
    [
        ("error", "transcript_unavailable", 1000),
        ("not_a_listing", "transcript_unavailable", 1000),
        ("no_cursor", "transcript_truncated", 2000),
        ("too_many_pages", "transcript_truncated", 2000),
        ("hang", "transcript_unavailable", 1000),
    ],
)
async def test_unfinished_transcript_read_keeps_the_newest_items_and_says_so(
    monkeypatch, tmp_path, failure, gap, saved_items
) -> None:
    provider = TranscriptProvider("session-1", 2500)

    async def answer(request: httpx.Request) -> httpx.Response:
        status, body = provider.answer(str(request.url))
        if provider.item_reads == 2:
            if failure == "error":
                status, body = 503, {"error": {"code": "down", "message": "Down."}}
            elif failure == "not_a_listing":
                body = {"data": "unexpected"}
            elif failure == "no_cursor":
                body["last_id"] = None
            elif failure == "hang":
                await asyncio.sleep(60)
        return httpx.Response(status, json=body)

    if failure == "too_many_pages":
        monkeypatch.setattr(bridge_artifacts, "_MAX_OMNIGENT_TRANSCRIPT_PAGES", 2)
    if failure == "hang":
        monkeypatch.setattr(bridge_artifacts, "_OMNIGENT_HARVEST_TIMEOUT_SECONDS", 0.5)

    saved, manifest = await _capture_transcript(tmp_path, provider, answer=answer)

    assert [item["id"] for item in saved["items"]] == [
        f"item-{index}" for index in range(2500 - saved_items, 2500)
    ]
    assert saved["moonmindTranscriptGap"] == gap
    assert manifest["transcriptUnavailable"] == gap
    assert manifest["evidenceCompleteness"]["status"] == "degraded"
    assert gap in json.dumps(manifest["evidenceCompleteness"]["unavailableReasons"])


@pytest.mark.asyncio
async def test_shorter_listing_never_replaces_the_snapshot(tmp_path) -> None:
    """A listing that stops early cannot vouch for what it left out."""

    provider = TranscriptProvider("session-1", 250)
    snapshot = provider.snapshot()
    provider.items = provider.items[-40:]

    saved, manifest = await _capture_transcript(
        tmp_path, provider, final_snapshot=snapshot
    )

    assert saved["items"] == snapshot["items"]
    assert saved["moonmindTranscriptGap"] == "transcript_unavailable"
    assert manifest["evidenceCompleteness"]["status"] == "degraded"


@pytest.mark.asyncio
async def test_diagnostic_capture_does_not_claim_a_transcript(tmp_path) -> None:
    provider = TranscriptProvider("session-1", 250)
    diagnostic = {"status": "failed", "summary": "The turn failed"}

    saved, manifest = await _capture_transcript(
        tmp_path, provider, final_snapshot=diagnostic
    )

    assert saved == diagnostic
    assert manifest["evidenceCompleteness"]["status"] == "complete"
    assert provider.item_reads == 0


def _usage_fields(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {name: snapshot[name] for name in USAGE}


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [3, 250])
async def test_capture_reads_the_usage_that_observation_skipped(
    tmp_path, count
) -> None:
    provider = SessionReadProvider("session-1", count)
    judged = {
        **read_session(provider.snapshot(), {"include_usage": False}),
        "status": "failed",
        "host_online": False,
    }

    saved, _manifest = await _capture_transcript(
        tmp_path, provider, final_snapshot=judged
    )

    assert _usage_fields(saved) == USAGE
    assert saved["usage_included"] is True
    # The outcome stays the one the turn was judged by.
    assert saved["status"] == "failed"
    assert saved["host_online"] is False
    assert len(saved["items"]) == count
    assert len(provider.session_reads) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("honors_options", [True, False])
async def test_capture_does_not_ask_again_for_usage_it_already_has(
    tmp_path, honors_options
) -> None:
    """Servers from before the read options always include usage."""

    provider = SessionReadProvider("session-1", 3, honors_options=honors_options)
    _status, judged = provider.answer("/v1/sessions/session-1")
    provider.session_reads.clear()

    saved, _manifest = await _capture_transcript(
        tmp_path, provider, final_snapshot=judged
    )

    assert _usage_fields(saved) == USAGE
    assert provider.session_reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["error", "not_a_session", "hang"])
async def test_failed_usage_read_leaves_usage_unknown_and_keeps_the_capture(
    monkeypatch, tmp_path, caplog, failure
) -> None:
    provider = SessionReadProvider("session-1", 250)
    judged = read_session(provider.snapshot(), {"include_usage": False})

    async def answer(request: httpx.Request) -> httpx.Response:
        status, body = provider.answer(str(request.url))
        if request.url.path.endswith("/session-1"):
            if failure == "error":
                status, body = 503, {"error": {"code": "down", "message": "Down."}}
            elif failure == "not_a_session":
                body = {"object": "list", "data": []}
            else:
                await asyncio.sleep(60)
        return httpx.Response(status, json=body)

    if failure == "hang":
        monkeypatch.setattr(bridge_artifacts, "_OMNIGENT_HARVEST_TIMEOUT_SECONDS", 0.5)

    saved, manifest = await _capture_transcript(
        tmp_path, provider, answer=answer, final_snapshot=judged
    )

    # Unknown is not zero.
    assert _usage_fields(saved) == UNKNOWN_USAGE
    assert saved["usage_included"] is False
    assert len(saved["items"]) == 250
    assert manifest["terminalStatus"] == "completed"
    assert manifest["evidenceCompleteness"]["status"] == "complete"
    assert "usage of session session-1 could not be read" in caplog.text


@pytest.mark.asyncio
async def test_usage_is_kept_when_the_store_refuses_the_whole_transcript(
    monkeypatch, tmp_path
) -> None:
    provider = SessionReadProvider("session-1", 250)
    judged = read_session(provider.snapshot(), {"include_usage": False})
    write_json = LocalOmnigentArtifactGateway.write_json

    async def refuse_large(self, *, payload: Any, **kwargs: Any) -> str:
        if len(payload.get("items") or ()) > 100:
            raise TemporalArtifactValidationError("artifact is too large")
        return await write_json(self, payload=payload, **kwargs)

    monkeypatch.setattr(LocalOmnigentArtifactGateway, "write_json", refuse_large)

    saved, _manifest = await _capture_transcript(
        tmp_path, provider, final_snapshot=judged
    )

    assert saved["moonmindTranscriptGap"] == "transcript_too_large"
    assert len(saved["items"]) == 100
    assert _usage_fields(saved) == USAGE


@pytest.mark.asyncio
async def test_paged_transcript_items_are_redacted(tmp_path) -> None:
    provider = TranscriptProvider("session-1", 150)
    fake_token = "ghs_" + "A" * 36
    output = next(
        item for item in provider.items if item["type"] == "function_call_output"
    )
    output["output"] = f"https://x-access-token:{fake_token}@github.com/o/r.git"

    saved, _manifest = await _capture_transcript(tmp_path, provider)

    assert fake_token not in json.dumps(saved)
    redacted = next(item for item in saved["items"] if item["id"] == output["id"])
    assert "[REDACTED" in redacted["output"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["read_text", "read_bytes"])
@pytest.mark.parametrize(
    "escaping_ref",
    [
        "artifact://omnigent/../../etc/passwd",
        "artifact://omnigent//etc/passwd",
    ],
)
async def test_read_rejects_refs_escaping_artifact_root(
    tmp_path, reader, escaping_ref
) -> None:
    gateway = LocalOmnigentArtifactGateway(root=tmp_path / "root")

    with pytest.raises(OmnigentArtifactError, match="escapes artifact root"):
        await getattr(gateway, reader)(escaping_ref)


@pytest.mark.asyncio
async def test_resource_harvester_does_not_persist_content_over_byte_limit(
    tmp_path,
) -> None:
    manifest, _gateway = await _harvest(OversizedHarvestClient(), tmp_path)

    for group in ("changedFiles", "workspaceFiles", "workspaceDiffs", "sessionFiles"):
        assert any(
            "harvest limit" in item.get("unavailable", "") for item in manifest[group]
        )
    assert not list(tmp_path.rglob("app.py"))
    assert not list(tmp_path.rglob("session.txt"))


@pytest.mark.asyncio
async def test_bridge_resource_harvester_writes_section_12_artifacts(tmp_path) -> None:
    manifest, gateway = await _harvest(
        FakeHarvestClient(),
        tmp_path,
        raw_events=[child_created("child-1", parent="session-1")],
    )
    refs = manifest["artifactRefs"]

    assert manifest["childSessions"] == 1
    assert manifest["patchUnavailable"] is False
    [changed] = manifest["changedFiles"]
    [workspace, directory] = manifest["workspaceFiles"]
    [diff] = manifest["workspaceDiffs"]
    [session_file] = manifest["sessionFiles"]
    assert directory == {"path": "src", "skipped": "directory"}
    assert changed["diffArtifactRef"] == diff["artifactRef"]
    assert session_file["fileId"] == "file-1"
    assert session_file["filename"] == "session.txt"

    for item, name, link_type, content_type, content in (
        (
            changed,
            "changed_files/src/app.py",
            "changed_file",
            "text/x-python",
            b"print('fake')\n",
        ),
        (
            workspace,
            "workspace_files/README.md",
            "workspace_file",
            "text/markdown",
            b"# Fake repo\n",
        ),
        (
            diff,
            "workspace_diffs/src/app.py.diff",
            "workspace_diff",
            "text/x-diff",
            b"diff --git a/src/app.py b/src/app.py\n",
        ),
        (
            session_file,
            "session_files/file-1/session.txt",
            "session_file",
            "text/plain",
            b"session file evidence\n",
        ),
    ):
        ref = item["artifactRef"]
        assert gateway.saved[ref] == (
            f"output.omnigent.{name}",
            f"output.omnigent.{link_type}",
        )
        assert await gateway.read_bytes(ref) == content
        assert item["contentType"] == content_type
        assert item["sizeBytes"] == len(content)
    assert changed["path"] == diff["path"] == "src/app.py"
    assert workspace["path"] == "README.md"

    metadata_ref = session_file["metadataRef"]
    assert gateway.saved[metadata_ref] == (
        "output.omnigent.session_files/file-1/metadata.json",
        "output.omnigent.session_file.metadata",
    )
    assert json.loads(await gateway.read_text(metadata_ref)) == {
        "id": "file-1",
        "filename": "session.txt",
    }

    for key, index in (
        ("changedFilesIndexRef", "output.omnigent.changed_files.index"),
        ("workspaceFilesIndexRef", "output.omnigent.workspace_files.index"),
        ("sessionFilesIndexRef", "output.omnigent.session_files.index"),
    ):
        assert gateway.saved[refs[key]] == (f"{index}.json", index)
    assert gateway.saved[refs["childSessionsRef"]] == (
        "runtime.omnigent.child_sessions.jsonl",
        "runtime.omnigent.child_sessions",
    )
    child_snapshot = json.loads(
        await gateway.read_text(refs["childSessionSnapshotRef:child-1"])
    )
    assert child_snapshot["id"] == "child-1"


# --- Child sessions ----------------------------------------------------------


async def _capture_children(
    provider: ChildSessionProvider, root: Path, *raw_events: dict[str, Any]
) -> tuple[dict[str, Any], LocalOmnigentArtifactGateway]:
    """Run the ordinary capture of a finished parent; return its manifest."""

    bundle = await capture_finished_session(
        provider, root, raw_events=list(raw_events), harvest_resources=True
    )
    gateway = LocalOmnigentArtifactGateway(root=root)
    return json.loads(await gateway.read_text(bundle.capture_manifest_ref)), gateway


def _saved_children(manifest: dict[str, Any]) -> list[str]:
    return [item["childSessionId"] for item in manifest["childSessionEvidence"]]


@pytest.mark.asyncio
async def test_creation_event_alone_saves_an_archived_child(tmp_path) -> None:
    """A child that was closed at once is named by nothing but its creation."""

    provider = ChildSessionProvider("conv_a")
    provider.archived = {"conv_a"}

    manifest, gateway = await _capture_children(
        provider, tmp_path, child_created("conv_a")
    )

    [child] = manifest["childSessionEvidence"]
    assert child["childSessionId"] == "conv_a"
    assert child["parentSessionId"] == PARENT
    assert child["observedIn"] == ["session.created"]
    assert json.loads(await gateway.read_text(child["snapshotRef"]))["id"] == "conv_a"
    assert manifest["childSessions"] == 1
    assert manifest["evidenceCompleteness"]["status"] == "complete"


@pytest.mark.asyncio
async def test_repeated_child_updates_save_one_child_once(tmp_path) -> None:
    provider = ChildSessionProvider("conv_a")

    manifest, gateway = await _capture_children(
        provider,
        tmp_path,
        child_created("conv_a"),
        child_updated("conv_a", busy=True, current_task_status="in_progress"),
        child_updated("conv_a", busy=False, current_task_status="completed"),
        child_updated("conv_a", busy=False, current_task_status="completed"),
    )

    assert _saved_children(manifest) == ["conv_a"]
    assert manifest["childSessionEvidence"][0]["observedIn"] == [
        "session.created",
        "session.child_session.updated",
        "child_listing",
    ]
    assert provider.fetched() == ["conv_a"]
    assert len(list(tmp_path.rglob("conv_a.json"))) == 1
    journal = (await gateway.read_text(manifest["childSessionsRef"])).splitlines()
    assert [json.loads(line)["childSessionId"] for line in journal] == ["conv_a"]


@pytest.mark.asyncio
async def test_listing_fills_in_children_the_stream_missed(tmp_path) -> None:
    """A reconnect can skip the announcement of one child and not of another."""

    provider = ChildSessionProvider("conv_seen", "conv_missed")

    manifest, _gateway = await _capture_children(
        provider, tmp_path, child_created("conv_seen")
    )

    assert _saved_children(manifest) == ["conv_seen", "conv_missed"]
    assert manifest["childSessionEvidence"][1]["observedIn"] == ["child_listing"]
    assert all(item["snapshotRef"] for item in manifest["childSessionEvidence"])
    assert provider.fetched() == ["conv_seen", "conv_missed"]
    assert manifest["childSessionsListed"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [True, False])
async def test_transcript_names_an_archived_child_the_stream_missed(
    tmp_path, nested
) -> None:
    """The listing hides it, so only the parent's transcript still names it."""

    provider = ChildSessionProvider("conv_a")
    provider.archived = {"conv_a"}
    provider.items = [delegated_item("conv_a", nested=nested)]

    manifest, _gateway = await _capture_children(provider, tmp_path)

    [child] = manifest["childSessionEvidence"]
    assert child["childSessionId"] == "conv_a"
    assert child["observedIn"] == ["transcript"]
    assert child["snapshotRef"]


@pytest.mark.asyncio
async def test_failed_child_lookup_keeps_announced_children_and_says_so(
    tmp_path,
) -> None:
    provider = ChildSessionProvider("conv_a", "conv_b")
    provider.listing_status = 503

    manifest, _gateway = await _capture_children(
        provider, tmp_path, child_created("conv_a")
    )

    assert _saved_children(manifest) == ["conv_a"]
    assert manifest["childSessionEvidence"][0]["snapshotRef"]
    assert "503" in manifest["childSessionsUnavailable"]
    assert manifest["childSessionsListed"] is False
    completeness = manifest["evidenceCompleteness"]
    assert completeness["status"] == "degraded"
    assert "childSessionsUnavailable" in completeness["unavailableReasons"]


@pytest.mark.asyncio
@pytest.mark.parametrize("listing_status", [503, 404])
async def test_no_known_children_is_not_reported_as_none_when_unchecked(
    tmp_path, listing_status
) -> None:
    provider = ChildSessionProvider("conv_a")
    provider.listing_status = listing_status

    manifest, _gateway = await _capture_children(provider, tmp_path)

    assert manifest["childSessions"] == 0
    assert manifest["childSessionsListed"] is False
    assert manifest["evidenceCompleteness"]["status"] == "degraded"
    # The listing is optional evidence: its loss never fails the run.
    assert "optionalResourceHarvest" not in manifest


@pytest.mark.asyncio
async def test_checked_session_without_children_is_complete(tmp_path) -> None:
    manifest, _gateway = await _capture_children(ChildSessionProvider(), tmp_path)

    assert manifest["childSessions"] == 0
    assert manifest["childSessionsListed"] is True
    assert manifest["evidenceCompleteness"]["status"] == "complete"


@pytest.mark.asyncio
async def test_creation_evidence_outlives_an_unreadable_child(tmp_path) -> None:
    provider = ChildSessionProvider("conv_gone")
    provider.archived = provider.unreadable = {"conv_gone"}

    manifest, gateway = await _capture_children(
        provider,
        tmp_path,
        child_created("conv_gone"),
        child_updated("conv_gone", tool="researcher", session_name="auth"),
    )

    [child] = manifest["childSessionEvidence"]
    assert child["childSessionId"] == "conv_gone"
    assert "404" in child["unavailable"]
    # Without labels, nothing shows that the name is not a vendor's thread id.
    assert child["summary"] == {"tool": "researcher"}
    assert manifest["evidenceCompleteness"]["status"] == "degraded"
    [line] = (await gateway.read_text(manifest["childSessionsRef"])).splitlines()
    assert json.loads(line)["observedIn"] == [
        "session.created",
        "session.child_session.updated",
    ]


@pytest.mark.asyncio
async def test_capture_never_opens_a_session_that_is_not_this_parents_child(
    tmp_path,
) -> None:
    provider = ChildSessionProvider("conv_a")
    provider.extra_rows = [
        {**provider.row("conv_a"), "id": "conv_x1", "parent_session_id": "conv_other"}
    ]

    manifest, _gateway = await _capture_children(
        provider,
        tmp_path,
        child_created("conv_a"),
        # Announced on another session's behalf.
        child_created("conv_x2", parent="conv_other"),
        child_updated("conv_x3", parent="conv_other"),
        # Ids that a child's own fields mention are not its identity.
        child_updated("conv_a", labels={"sessionId": "conv_x4"}, session_id="conv_x5"),
        # The session's own creation, and an unrelated notice with a child id.
        {"type": "session.created", "conversation_id": PARENT},
        {"type": "session.status", "child_session_id": "conv_x6"},
        # A malformed frame must not cost the capture.
        {**child_created("conv_x7"), "conversation_id": {"id": PARENT}},
    )

    assert _saved_children(manifest) == ["conv_a"]
    assert provider.fetched() == ["conv_a"]
    assert "conv_x1" not in json.dumps(manifest)
    assert manifest["incompleteListings"] == {"childSessions": "unidentified_entry"}


@pytest.mark.asyncio
async def test_child_reads_are_bounded_and_the_rest_is_marked(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(bridge_artifacts, "_MAX_OMNIGENT_HARVEST_ITEMS", 2)
    provider = ChildSessionProvider("conv_a", "conv_b", "conv_c")
    provider.archived = {"conv_a"}
    provider.more_children = True

    manifest, _gateway = await _capture_children(
        provider, tmp_path, child_created("conv_a")
    )

    assert _saved_children(manifest) == ["conv_a", "conv_b", "conv_c"]
    assert provider.fetched() == ["conv_a", "conv_b"]
    assert "At most 2" in manifest["childSessionEvidence"][2]["unavailable"]
    assert manifest["incompleteListings"] == {"childSessions": "listing_truncated"}
    assert manifest["childSessionsListed"] is False
    assert manifest["evidenceCompleteness"]["status"] == "degraded"


@pytest.mark.asyncio
async def test_stalled_child_listing_leaves_time_for_the_files(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(bridge_artifacts, "CHILD_LISTING_TIMEOUT_SECONDS", 0.05)

    class StalledListing(FakeHarvestClient):
        async def list_session_child_sessions(self, *_: Any, **__: Any) -> Any:
            await asyncio.Event().wait()

    manifest, _gateway = await asyncio.wait_for(
        _harvest(StalledListing(), tmp_path), timeout=10
    )

    assert "deadline" in manifest["childSessionsUnavailable"]
    assert manifest["changedFiles"][0]["artifactRef"]
    assert manifest["sessionFiles"][0]["artifactRef"]


@pytest.mark.asyncio
async def test_saved_child_summary_keeps_only_reviewed_fields(tmp_path) -> None:
    provider = ChildSessionProvider("conv_a", "conv_native")
    provider.archived = {"conv_native"}
    manifest, _gateway = await _capture_children(
        provider,
        tmp_path,
        child_updated(
            "conv_native",
            tool="Explore",
            session_name="vendor-thread-id",
            labels={"omnigent.wrapper": "codex-native-ui-subagent"},
        ),
    )

    named = {
        item["childSessionId"]: item["summary"]
        for item in manifest["childSessionEvidence"]
    }
    assert named["conv_a"] == {
        "tool": "researcher",
        "session_name": "conv_a-task",
        "created_at": 1_760_000_000,
        "updated_at": 1_760_000_100,
        "current_task_status": "completed",
        "busy": False,
        "pending_elicitations_count": 0,
    }
    # A mirrored native child's session name is its vendor's raw thread id.
    assert named["conv_native"]["tool"] == "Explore"
    assert "vendor-thread-id" not in json.dumps(manifest)
    text = json.dumps(manifest)
    assert "private words" not in text
    assert "runner-secret" not in text
