"""Preserve provider work when stream or snapshot observation fails."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from moonmind.omnigent.bridge_artifacts import LocalOmnigentArtifactGateway
from moonmind.omnigent.execute import run_omnigent_execution
from moonmind.omnigent.transport import OmnigentTransportPool
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from tests.helpers.omnigent_children import child_created


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stream_error_type", [httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError]
)
@pytest.mark.parametrize(
    "pooled,resources_available,stall",
    [
        (False, True, None),
        (True, True, None),
        (False, False, None),
        (False, True, "snapshot"),
        (False, True, "list"),
        (False, True, "file"),
        (False, True, "diff"),
    ],
    ids=[
        "owned",
        "pooled",
        "capture-unavailable",
        "snapshot-deadline",
        "list-deadline",
        "file-deadline",
        "partial-diff-deadline",
    ],
)
async def test_stream_failure_captures_work_without_repeating_provider_effects(
    monkeypatch, tmp_path, pooled, resources_available, stall, stream_error_type
) -> None:
    posted = asyncio.Event()
    observation_interrupted = asyncio.Event()
    recoverable_read = stream_error_type in (httpx.ReadError, httpx.RemoteProtocolError)
    expected_failure = (
        "snapshot timed out after observation interruption"
        if recoverable_read
        else "stream disconnected after accepted work"
    )
    requests: list[tuple[str, str]] = []
    clients: list[httpx.AsyncClient] = []
    session_path = "/v1/sessions/session-1"
    resources_path = f"{session_path}/resources"
    workspace_path = f"{resources_path}/environments/default"
    saved_content = b"saved work from the accepted turn\n"
    saved_patch = b"diff --git a/work.txt b/work.txt\n+saved work\n"
    stalled = asyncio.Event()
    read_cancelled = asyncio.Event()
    manifest_published = asyncio.Event()
    stall_path = {
        "snapshot": "/v1/sessions/child-1",
        "list": f"{workspace_path}/changes",
        "file": f"{workspace_path}/filesystem/blocked.txt",
        "diff": f"{workspace_path}/diff/blocked.txt",
    }.get(stall)

    class InterruptedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            # Observation is reserved before dispatch, so wait until the
            # provider confirms that this execution's one message was accepted.
            await posted.wait()
            if stall == "snapshot":
                yield (
                    b"data: "
                    + json.dumps(child_created("child-1", "session-1")).encode()
                    + b"\n\n:"
                    + b"x" * (64 * 1024)
                    + b"\n\n"
                )
            observation_interrupted.set()
            raise stream_error_type("stream disconnected after accepted work")

    async def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        requests.append((request.method, path))
        assert request.url.host == "omnigent.test"
        assert request.headers["Authorization"] == "Bearer test-capture-token"
        if request.method == "POST" and path == "/v1/sessions":
            return httpx.Response(200, json={"id": "session-1"})
        if request.method == "POST" and path == f"{session_path}/events":
            assert json.loads(request.content)["type"] == "message"
            posted.set()
            return httpx.Response(200, json={"pending_id": "pending-1"})
        if request.method != "GET":
            raise AssertionError(f"unexpected provider effect: {request.method} {path}")
        if path == stall_path:
            stalled.set()
            try:
                await asyncio.Event().wait()
            finally:
                read_cancelled.set()
        if path == session_path:
            if recoverable_read and observation_interrupted.is_set():
                # A broken read now leaves the marked-turn observer active.
                # Fail its snapshot read without replaying the accepted turn;
                # the existing failure-capture and harvest budgets still apply.
                raise httpx.ReadTimeout(expected_failure, request=request)
            return httpx.Response(200, json={"status": "idle", "items": []})
        if path == f"{session_path}/stream":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=InterruptedStream(),
            )
        if path == f"{session_path}/child_sessions":
            return httpx.Response(200, json={"data": [], "has_more": False})
        if path.startswith(resources_path) and not resources_available:
            return httpx.Response(503, json={"error": "resources unavailable"})
        if path == f"{workspace_path}/changes":
            items = [{"path": "work.txt"}]
            if stall in {"file", "diff"}:
                items.append({"path": "blocked.txt"})
            return httpx.Response(200, json={"items": items})
        if path == f"{workspace_path}/filesystem":
            return httpx.Response(
                200, json={"items": [{"path": "work.txt", "type": "file"}]}
            )
        if path in {
            f"{workspace_path}/filesystem/work.txt",
            f"{workspace_path}/filesystem/blocked.txt",
        }:
            return httpx.Response(200, content=saved_content)
        if path == f"{workspace_path}/diff/work.txt":
            return httpx.Response(200, content=saved_patch)
        if path == f"{resources_path}/files":
            return httpx.Response(
                200, json={"items": [{"id": "file-1", "filename": "session.log"}]}
            )
        if path == f"{resources_path}/files/file-1/content":
            return httpx.Response(200, content=b"session evidence\n")
        raise AssertionError(f"unexpected provider read: {path}")

    original_client = httpx.AsyncClient

    def create_client(**kwargs):
        client = original_client(transport=httpx.MockTransport(handle), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setenv("OMNIGENT_API_TOKEN", "test-capture-token")
    monkeypatch.setattr("moonmind.omnigent.transport.httpx.AsyncClient", create_client)
    monkeypatch.setattr(
        "moonmind.omnigent.execute._TERMINAL_RECONCILIATION_INTERVAL_SECONDS", 0.01
    )
    if stall:
        # Artifact I/O and scheduling must not spend this scenario's budget
        # before it reaches the chosen blocked read. Its real timeout cancels
        # that read, then the shared clock expires to prevent later requests.
        monkeypatch.setattr(
            "moonmind.omnigent.bridge_artifacts.time",
            SimpleNamespace(monotonic=lambda: 1.0 if read_cancelled.is_set() else 0.0),
        )
        monkeypatch.setattr(
            "moonmind.omnigent.bridge_artifacts._OMNIGENT_HARVEST_TIMEOUT_SECONDS",
            0.05,
        )
    pool = OmnigentTransportPool() if pooled else None

    class Gateway(LocalOmnigentArtifactGateway):
        async def write_json(self, **kwargs):
            if stall and kwargs["name"] == "output.omnigent.capture_manifest.json":
                # Publication outlasts the remote-read budget and must finish.
                await asyncio.sleep(0.1)
            ref = await super().write_json(**kwargs)
            if kwargs["name"] == "output.omnigent.capture_manifest.json":
                manifest_published.set()
            return ref

    gateway = Gateway(root=tmp_path)
    try:
        result = await asyncio.wait_for(
            run_omnigent_execution(
                AgentExecutionRequest(
                    agentKind="external",
                    agentId="omnigent",
                    correlationId="capture-corr",
                    idempotencyKey="capture-idem",
                    parameters={
                        "omnigent": {
                            "agent": {"agentId": "agent-1"},
                            "session": {"allowEmptyWorkspace": True},
                            "prompt": {"text": "Do the task"},
                        }
                    },
                ),
                artifact_gateway=gateway,
                transport_pool=pool,
            ),
            # The blocked read still uses a real 0.05s timeout. Publication I/O
            # and runner scheduling use the separate harness watchdog.
            timeout=5,
        )

        assert result.failure_class == "integration_error"
        assert result.provider_error_code == "omnigent_http_error"
        assert result.retry_recommendation is None
        assert expected_failure in result.summary
        diagnostics = json.loads(await gateway.read_text(result.diagnostics_ref))
        assert expected_failure in diagnostics["diagnostics"]["message"]
        manifest = json.loads(
            await gateway.read_text(result.metadata["captureManifestRef"])
        )
        assert manifest["terminalStatus"] == "failed"
        assert manifest["omnigentSessionId"] == "session-1"
        patch_missing = not resources_available or stall in {"snapshot", "list", "file"}
        assert manifest["patchUnavailable"] is patch_missing, manifest
        if resources_available and not stall:
            assert manifest["evidenceCompleteness"]["status"] == "complete"
            assert (
                await gateway.read_bytes(manifest["changedFiles"][0]["artifactRef"])
                == saved_content
            )
            assert (
                await gateway.read_bytes(manifest["workspaceFiles"][0]["artifactRef"])
                == saved_content
            )
            assert (
                await gateway.read_bytes(manifest["workspaceDiffs"][0]["artifactRef"])
                == saved_patch
            )
            assert (
                await gateway.read_bytes(manifest["sessionFiles"][0]["artifactRef"])
                == b"session evidence\n"
            )
        elif not resources_available:
            assert manifest["evidenceCompleteness"]["status"] == "degraded"
            for key in (
                "changedFilesUnavailable",
                "workspaceFilesUnavailable",
                "sessionFilesUnavailable",
            ):
                assert "503" in manifest[key]
                assert "closed" not in manifest[key]
        else:
            assert stalled.is_set() and read_cancelled.is_set()
            assert manifest_published.is_set()
            assert manifest["evidenceCompleteness"]["status"] == "degraded"
            assert "deadline" in json.dumps(manifest).lower()
            assert (
                await gateway.read_text(result.metadata["rawSseStreamRef"]) is not None
            )
            assert (
                await gateway.read_text(result.metadata["normalizedEventStreamRef"])
                is not None
            )
            if stall == "snapshot":
                child = manifest["childSessionEvidence"][0]
                assert child["childSessionId"] == "child-1"
                assert "deadline" in child["unavailable"].lower()
                assert "child-1" in await gateway.read_text(
                    result.metadata["rawSseStreamRef"]
                )
                # The normalized journal feeds Chat, so it omits the child's id.
                normalized = await gateway.read_text(
                    result.metadata["normalizedEventStreamRef"]
                )
                assert "session.created" in normalized
                assert "child-1" not in normalized
            if stall in {"file", "diff"}:
                assert (
                    await gateway.read_bytes(manifest["changedFiles"][0]["artifactRef"])
                    == saved_content
                )
            if stall == "file":
                assert "deadline" in manifest["changedFiles"][1]["unavailable"].lower()
            if stall == "diff":
                assert (
                    await gateway.read_bytes(
                        manifest["workspaceDiffs"][0]["artifactRef"]
                    )
                    == saved_patch
                )
                assert "deadline" in manifest["workspaceDiffsUnavailable"].lower()
            stalled_index = requests.index(("GET", stall_path))
            assert requests[stalled_index + 1 :] == []
        external_state = json.loads(
            await gateway.read_text(result.metadata["externalStateRef"])
        )
        if recoverable_read:
            interruption = external_state["observationDiagnostics"][0]
            assert interruption["code"] == "omnigent_stream_read_interrupted"
            assert interruption["transportError"] == stream_error_type.__name__
            assert "stream disconnected after accepted work" in interruption["message"]
        else:
            assert "observationDiagnostics" not in external_state
        assert external_state["firstMessage"]["posted"] is True
        assert external_state["patchEvidence"]["patchUnavailable"] is patch_missing
        if stall == "diff":
            assert external_state["patchEvidence"]["diffRefs"] == [
                {
                    "path": "work.txt",
                    "artifactRef": manifest["workspaceDiffs"][0]["artifactRef"],
                }
            ]
        assert [item for item in requests if item[0] != "GET"] == [
            ("POST", "/v1/sessions"),
            ("POST", f"{session_path}/events"),
        ]
        assert requests.count(("GET", f"{session_path}/stream")) == 1
        if pooled:
            assert len(clients) == 1
            assert not clients[0].is_closed
        else:
            assert all(client.is_closed for client in clients)
    finally:
        if pool is not None:
            await pool.aclose()
