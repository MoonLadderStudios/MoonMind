"""Review submission tests exercise the actual database and local artifact store."""

import hashlib
import json
import struct
from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api_service.db.models import (
    Base,
    OmnigentBridgeSession,
    OmnigentHostBindingRecordV2,
    OmnigentHostLeaseRecordV2,
    TemporalArtifactRetentionClass,
    TemporalExecutionCanonicalRecord,
    TemporalWorkflowType,
)
from api_service.services import review_sets as service
from moonmind.security.mcp_tool_capabilities import (
    REVIEW_TOOLS_PURPOSE,
    mint_mcp_tool_capability,
    verify_mcp_tool_capability,
)
from moonmind.workflows.review_sets import (
    ReviewSetInput,
    ReviewSubmissionError,
    prepare_review_set,
)
from moonmind.workflows.temporal.artifacts import (
    ArtifactAccessContext,
    ArtifactTransactionOwnership,
    ExecutionRef,
    LocalTemporalArtifactStore,
    TemporalArtifactAuthorizationError,
    TemporalArtifactRepository,
    TemporalArtifactService,
)


def _input(**updates):
    return ReviewSetInput.model_validate(
        {
            "submissionId": "review_test_001",
            "title": "Concepts",
            "kind": "3d",
            "items": [{"path": "model.glb", "label": "First model"}],
            **updates,
        }
    )


def _caller(**updates):
    return verify_mcp_tool_capability(
        mint_mcp_tool_capability(
            secret="test",
            purpose=REVIEW_TOOLS_PURPOSE,
            workflow_id="wf-a",
            agent_run_id="step-a",
            step_id="step-a",
            session_id="lease-a",
            runtime_id="codex-native",
            source_kind="omnigent",
            lifetime_seconds=60,
            **updates,
        ),
        secret="test",
    )


@pytest_asyncio.fixture
async def environment(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/reviews.db")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    store = LocalTemporalArtifactStore(tmp_path / "artifacts")
    monkeypatch.setattr(
        service,
        "get_temporal_artifact_service",
        lambda session, *, transaction_ownership=ArtifactTransactionOwnership.STANDALONE: (
            TemporalArtifactService(
                TemporalArtifactRepository(session),
                store=store,
                transaction_ownership=transaction_ownership,
            )
        ),
    )
    async with maker() as session:
        for wf, requested in (("wf-a", True), ("wf-b", False)):
            session.add(
                TemporalExecutionCanonicalRecord(
                    workflow_id=wf,
                    run_id="run-a",
                    namespace="moonmind",
                    workflow_type=TemporalWorkflowType.USER_WORKFLOW,
                    entry="run",
                    state="executing",
                    parameters={"reviewOutput": requested},
                )
            )
        session.add(
            OmnigentHostBindingRecordV2(
                binding_id="host-binding",
                host_class_ref="class",
                launch_policy_ref="policy",
                harness_id="codex-native",
                harness_implementation_ref="implementation",
            )
        )
        await session.flush()
        session.add(
            OmnigentHostLeaseRecordV2(
                lease_id="lease-a",
                binding_id="host-binding",
                host_class_ref="class",
                status="ready",
            )
        )
        session.add(
            OmnigentBridgeSession(
                bridge_session_id="binding-a",
                provider="codex",
                compatibility_profile="default",
                moonmind_workflow_id="wf-a",
                moonmind_run_id="run-a",
                moonmind_agent_run_id="run-a",
                step_execution_id="step-a",
                omnigent_session_id="native-a",
                host_lease_ref="lease-a",
                idempotency_key="idem-a",
                omnigent_endpoint_ref="endpoint",
                host_type="proxy",
                status="active",
            )
        )
        await session.commit()
    try:
        yield maker
    finally:
        await engine.dispose()


def _install_review_transport(monkeypatch, *, data, response_headers, status=200):
    """Only substitute the pinned server's HTTP wire, not proxy/client/read."""
    from api_service.api.routers import omnigent_bridge, omnigent_bridge_composition
    from moonmind.omnigent.bridge_config import OmnigentBridgeConfig
    from moonmind.workflows.adapters.omnigent_client import OmnigentHttpClient

    requests = []
    stream_chunks = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for offset in range(0, len(data), 64 * 1024):
                chunk = data[offset : offset + 64 * 1024]
                stream_chunks.append(len(chunk))
                yield chunk

    async def upstream(request):
        requests.append(request)
        assert request.method == "GET"
        assert (
            request.url.path
            == "/v1/sessions/native-a/resources/environments/default/filesystem/model.glb"
        )
        assert dict(request.url.params) == {"download": "true", "scope": "workspace"}
        assert request.headers["Authorization"] == "Bearer synthetic-test-authority"
        return httpx.Response(status, headers=response_headers, stream=Stream())

    monkeypatch.setattr(omnigent_bridge, "get_bridge_config", OmnigentBridgeConfig)
    monkeypatch.setattr(
        omnigent_bridge_composition,
        "resolved_server_url",
        lambda: "https://omnigent.test",
    )
    monkeypatch.setattr(
        omnigent_bridge_composition,
        "resolved_api_token",
        lambda: "synthetic-test-authority",
    )
    monkeypatch.setattr(
        omnigent_bridge_composition,
        "OmnigentHttpClient",
        partial(OmnigentHttpClient, transport=httpx.MockTransport(upstream)),
    )
    return requests, stream_chunks


@pytest.mark.asyncio
async def test_review_submit_preserves_large_original_and_exact_idempotency(
    environment,
    monkeypatch,
):
    size = 25 * 1024 * 1024
    document = b'{"asset":{"version":"2.0"}}'
    document += b" " * (-len(document) % 4)
    binary_size = size - 28 - len(document)
    glb = (
        b"glTF"
        + struct.pack("<II", 2, size)
        + struct.pack("<I4s", len(document), b"JSON")
        + document
        + struct.pack("<I4s", binary_size, b"BIN\0")
        + bytes(binary_size)
    )
    requests, chunks = _install_review_transport(
        monkeypatch,
        data=glb,
        response_headers={
            "X-Omnigent-File-Scope": "workspace",
            "Content-Disposition": "attachment; filename=model.glb",
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(glb)),
        },
    )
    async with environment() as session:
        result = await service.submit_review_set(session, _caller(), _input())
        assert result["reused"] is False
        assert len(requests) == 1
        assert sum(chunks) == len(glb)
        retry = await service.submit_review_set(session, _caller(), _input())
        assert retry == {"reviewSetRef": result["reviewSetRef"], "reused": True}
        assert len(requests) == 1
        with pytest.raises(ReviewSubmissionError, match="already used"):
            await service.submit_review_set(session, _caller(), _input(title="changed"))
    async with environment() as session:
        artifacts = service.get_temporal_artifact_service(session)
        access = ArtifactAccessContext.for_execution("wf-a")
        sets = await artifacts.list_for_execution(
            namespace="moonmind",
            workflow_id="wf-a",
            run_id="run-a",
            access=access,
            link_type="review.set",
        )
        assert len(sets) == 1
        assert sets[0].retention_class == TemporalArtifactRetentionClass.LONG
        # Run the real registered activity in SDK activity context. A caller
        # supplied workflow argument must not change the admitted execution.
        from dataclasses import replace

        from temporalio.testing import ActivityEnvironment

        from moonmind.workflows.temporal.artifacts import TemporalArtifactActivities

        activity = ActivityEnvironment()
        activity.info = replace(
            activity.info,
            workflow_namespace="moonmind",
            workflow_id="wf-a",
            workflow_run_id="run-a",
        )
        verify = TemporalArtifactActivities(artifacts).artifact_review_set_refs
        assert await activity.run(verify, {"workflow_id": "wf-b"}) == [
            result["reviewSetRef"]
        ]
        activity.info = replace(activity.info, workflow_id="wf-b")
        assert await activity.run(verify, {"workflow_id": "wf-a"}) == []
        _, body = await artifacts.read(
            artifact_id=result["reviewSetRef"], access=access
        )
        record = json.loads(body)
        assert record["items"][0]["label"] == "First model"
        ref = record["items"][0]["original"]["artifactRef"]
        assert (
            record["items"][0]["original"]["sha256"] == hashlib.sha256(glb).hexdigest()
        )
        row, original = await artifacts.read(artifact_id=ref, access=access)
        assert original == glb
        assert row.retention_class == TemporalArtifactRetentionClass.STANDARD
        with pytest.raises(TemporalArtifactAuthorizationError):
            await artifacts.read(
                artifact_id=ref, access=ArtifactAccessContext.for_execution("wf-b")
            )
        with pytest.raises(
            TemporalArtifactAuthorizationError, match="scoped submission"
        ):
            await artifacts.create(
                principal="workflow:wf-a",
                link=ExecutionRef("moonmind", "wf-a", "run-a", "review.set"),
                metadata_json={"reviewSubmissionId": "fake"},
            )


@pytest.mark.asyncio
async def test_invalid_second_item_leaves_no_set(environment):
    document = b'{"asset":{"version":"2.0"}}'
    document += b" " * (-len(document) % 4)
    glb = (
        b"glTF"
        + struct.pack("<III4s", 2, len(document) + 20, len(document), b"JSON")
        + document
    )
    reader = AsyncMock(side_effect=[glb, FileNotFoundError()])
    request = _input(
        items=[
            {"path": "one.glb", "label": "one"},
            {"path": "missing.glb", "label": "two"},
        ]
    )
    async with environment() as session:
        with pytest.raises(ReviewSubmissionError, match="missing.glb"):
            await service.submit_review_set(
                session, _caller(), request, read_workspace=reader
            )
    async with environment() as session:
        artifacts = service.get_temporal_artifact_service(session)
        for kind in ("review.set", "review.item"):
            assert (
                await artifacts.list_for_execution(
                    namespace="moonmind",
                    workflow_id="wf-a",
                    run_id="run-a",
                    access=ArtifactAccessContext.for_execution("wf-a"),
                    link_type=kind,
                )
                == []
            )


@pytest.mark.asyncio
async def test_unrequested_or_stale_lease_rejected_before_workspace_read(environment):
    from dataclasses import replace

    reader = AsyncMock()
    async with environment() as session:
        for caller in (
            replace(_caller(), workflow_id="wf-b"),
            replace(_caller(), session_id="stale"),
        ):
            with pytest.raises(service.ReviewSubmissionDenied):
                await service.submit_review_set(
                    session, caller, _input(), read_workspace=reader
                )
        reader.assert_not_awaited()


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "../else",
        ".git/config",
        "nested/../../x",
        "foo%2fbar",
        "C:\\test",
        ".env",
    ],
)
def test_reject_unsafe_paths(path):
    with pytest.raises(ValidationError):
        _input(items=[{"path": path, "label": "Invalid"}])


@pytest.mark.asyncio
async def test_preserve_unviewable_original_with_preview_and_order():
    req = _input(
        kind="images",
        items=[
            {"path": "source.psd", "previewPath": "option.png", "label": "Original"},
            {"path": "other.png", "label": "Next"},
        ],
    )
    png = b"\x89PNG\r\n\x1a\n" + b"bytes"
    reader = AsyncMock(side_effect=[b"PSD source", png, png])
    prepared = await prepare_review_set(req, reader)
    assert [item.label for item in prepared] == ["Original", "Next"]
    assert prepared[0].original.body == b"PSD source"
    assert prepared[0].original.content_type == "application/octet-stream"
    assert prepared[0].preview.body == png


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers,limit,expected_chunks",
    [
        ({"Content-Disposition": "attachment"}, 32, 0),
        (
            {"X-Omnigent-File-Scope": "reach", "Content-Disposition": "attachment"},
            32,
            0,
        ),
        (
            {"X-Omnigent-File-Scope": "workspace", "Content-Type": "application/json"},
            32,
            0,
        ),
        (
            {
                "X-Omnigent-File-Scope": "workspace",
                "Content-Disposition": "attachment",
                "Content-Length": "33",
            },
            32,
            0,
        ),
        (
            {"X-Omnigent-File-Scope": "workspace", "Content-Disposition": "attachment"},
            32,
            1,
        ),
    ],
)
async def test_default_workspace_reader_rejects_unacknowledged_and_oversized_streams(
    monkeypatch,
    headers,
    limit,
    expected_chunks,
):
    requests, chunks = _install_review_transport(
        monkeypatch, data=b"x" * 100, response_headers=headers
    )
    expected = (
        "size limit"
        if headers.get("X-Omnigent-File-Scope") == "workspace"
        and headers.get("Content-Disposition") == "attachment"
        else "workspace-confined download"
    )
    with pytest.raises(ReviewSubmissionError, match=f"model.glb:.*{expected}"):
        await service._workspace_reader("native-a", "model.glb", limit)
    assert len(requests) == 1
    assert len(chunks) == expected_chunks


@pytest.mark.asyncio
async def test_review_rejects_glb_external_resources():
    document = b'{"asset":{"version":"2.0"},"images":[{"uri":"https://outside.test/image.png"}]}'
    document += b" " * (-len(document) % 4)
    glb = (
        b"glTF"
        + struct.pack("<III4s", 2, len(document) + 20, len(document), b"JSON")
        + document
    )
    with pytest.raises(ReviewSubmissionError, match="unsupported"):
        await prepare_review_set(_input(), AsyncMock(return_value=glb))


@pytest.mark.asyncio
async def test_default_workspace_reader_names_missing_file(monkeypatch):
    requests, _ = _install_review_transport(
        monkeypatch,
        data=b"not found",
        response_headers={},
        status=404,
    )
    with pytest.raises(ReviewSubmissionError, match="model.glb: file not found"):
        await service._workspace_reader("native-a", "model.glb", 32)
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_review_submission_identity_and_previous_set_are_run_scoped(environment):
    from dataclasses import replace

    request = _input(kind="documents", items=[{"path": "note.txt", "label": "note"}])
    reader = AsyncMock(return_value=b"review note")
    async with environment() as session:
        first = await service.submit_review_set(
            session, _caller(), request, read_workspace=reader
        )
        same_run_followup = request.model_copy(
            update={
                "submission_id": "followup_001",
                "previous_set_ref": first["reviewSetRef"],
            }
        )
        second = await service.submit_review_set(
            session, _caller(), same_run_followup, read_workspace=reader
        )
        assert second["reviewSetRef"] != first["reviewSetRef"]

        # A later Temporal run of the very same workflow has its own lease
        # and native session; its identical submission id must not reuse the
        # earlier artifact or admit an earlier-round reference implicitly.
        execution = await session.get(TemporalExecutionCanonicalRecord, "wf-a")
        execution.run_id = "run-b"
        previous_binding = await session.get(OmnigentBridgeSession, "binding-a")
        previous_binding.status = "completed"
        session.add(
            OmnigentHostLeaseRecordV2(
                lease_id="lease-b",
                binding_id="host-binding",
                host_class_ref="class",
                status="ready",
            )
        )
        session.add(
            OmnigentBridgeSession(
                bridge_session_id="binding-b",
                provider="codex",
                compatibility_profile="default",
                moonmind_workflow_id="wf-a",
                moonmind_run_id="run-b",
                moonmind_agent_run_id="run-b",
                step_execution_id="step-b",
                omnigent_session_id="native-b",
                host_lease_ref="lease-b",
                idempotency_key="idem-b",
                omnigent_endpoint_ref="endpoint",
                host_type="proxy",
                status="active",
            )
        )
        await session.commit()
        next_caller = replace(
            _caller(), agent_run_id="step-b", step_id="step-b", session_id="lease-b"
        )
        with pytest.raises(ReviewSubmissionError, match="previousSetRef"):
            await service.submit_review_set(
                session, next_caller, same_run_followup, read_workspace=reader
            )
        with pytest.raises(service.ReviewSubmissionDenied):
            await service.submit_review_set(
                session, _caller(), request, read_workspace=reader
            )
        new_run = await service.submit_review_set(
            session, next_caller, request, read_workspace=reader
        )
        assert new_run["reused"] is False
        assert new_run["reviewSetRef"] not in {
            first["reviewSetRef"],
            second["reviewSetRef"],
        }


# Synthetic tiny images generated locally; actual GIF/AVIF container bytes,
# not just their magic prefixes.
_REVIEW_GIF_B64 = "R0lGODlhAgACAPAAAP8AAAAAACH5BAAAAAAALAAAAAACAAIAAAIChFEAOw=="
_REVIEW_AVIF_B64 = (
    "AAAAIGZ0eXBhdmlmAAAAAGF2aWZtaWYxbWlhZk1BMUIAAAD5bWV0YQAAAAAAAAAvaGRscgAA"
    "AAAAAAAAcGljdAAAAAAAAAAAAAAAAFBpY3R1cmVIYW5kbGVyAAAAAA5waXRtAAAAAAABAAAA"
    "Hmlsb2MAAAAARAAAAQABAAAAAQAAASEAAAAiAAAAKGlpbmYAAAAAAAEAAAAaaW5mZQIAAAAA"
    "AQAAYXYwMUNvbG9yAAAAAGppcHJwAAAAS2lwY28AAAAUaXNwZQAAAAAAAAAQAAAAEAAAABBw"
    "aXhpAAAAAAMICAgAAAAMYXYxQ4EADAAAAAATY29scm5jbHgAAgACAAIAAAAAF2lwbWEAAAAA"
    "AAAAAQABBAECgwQAAAAqbWRhdAoKAAAAAZ/5tfMAgDIUEADAAAACgAAAAKmObLaqsca2hUA="
)


@pytest.mark.asyncio
async def test_review_gif_avif_originals_and_viewable_copies_persist(
    environment, monkeypatch
):
    import base64

    from moonmind.config.settings import DEFAULT_ATTACHMENT_CONTENT_TYPES, settings

    monkeypatch.setattr(
        settings.workflow,
        "agent_job_attachment_allowed_content_types",
        list(DEFAULT_ATTACHMENT_CONTENT_TYPES),
    )
    gif = base64.b64decode(_REVIEW_GIF_B64)
    avif = base64.b64decode(_REVIEW_AVIF_B64)
    request = _input(
        kind="images",
        items=[
            {"path": "one.gif", "label": "GIF"},
            {"path": "two.avif", "label": "AVIF"},
            {"path": "original.psd", "previewPath": "copy.gif", "label": "GIF copy"},
            {"path": "other.psd", "previewPath": "copy.avif", "label": "AVIF copy"},
        ],
    )
    originals = [gif, avif, b"first layered original", b"second layered original"]
    reader = AsyncMock(side_effect=[gif, avif, originals[2], gif, originals[3], avif])
    async with environment() as session:
        result = await service.submit_review_set(
            session, _caller(), request, read_workspace=reader
        )
    async with environment() as session:
        artifacts = service.get_temporal_artifact_service(session)
        access = ArtifactAccessContext.for_execution("wf-a")
        _, body = await artifacts.read(
            artifact_id=result["reviewSetRef"], access=access
        )
        items = json.loads(body)["items"]
        assert [item["label"] for item in items] == [
            "GIF",
            "AVIF",
            "GIF copy",
            "AVIF copy",
        ]
        for item, expected, mime in zip(
            items,
            originals,
            [
                "image/gif",
                "image/avif",
                "application/octet-stream",
                "application/octet-stream",
            ],
            strict=True,
        ):
            row, raw = await artifacts.read(
                artifact_id=item["original"]["artifactRef"], access=access
            )
            assert raw == expected
            assert row.content_type == mime
        for item, expected, mime in [
            (items[2], gif, "image/gif"),
            (items[3], avif, "image/avif"),
        ]:
            row, raw = await artifacts.read(
                artifact_id=item["preview"]["artifactRef"], access=access
            )
            assert raw == expected
            assert row.content_type == mime


@pytest.mark.parametrize(
    "name,invalid",
    [
        ("wrong.gif", b"not a gif"),
        ("wrong.avif", b"not avif"),
        ("wrong.svg", b"<svg/>"),
        ("wrong.png", b"plain text"),
    ],
)
@pytest.mark.asyncio
async def test_review_wrong_signature_and_unsupported_images_rejected(
    environment, name, invalid
):
    request = _input(kind="images", items=[{"path": name, "label": "wrong"}])
    async with environment() as session:
        with pytest.raises(ReviewSubmissionError, match=f"{name}: unsupported"):
            await service.submit_review_set(
                session,
                _caller(),
                request,
                read_workspace=AsyncMock(return_value=invalid),
            )
    async with environment() as session:
        artifacts = service.get_temporal_artifact_service(session)
        for link_type in ("review.set", "review.item"):
            assert (
                await artifacts.list_for_execution(
                    namespace="moonmind",
                    workflow_id="wf-a",
                    run_id="run-a",
                    access=ArtifactAccessContext.for_execution("wf-a"),
                    link_type=link_type,
                )
                == []
            )


@pytest.mark.asyncio
async def test_review_image_write_does_not_broaden_inbound_or_generic_authority(
    environment, monkeypatch
):
    import base64

    from moonmind.config.settings import DEFAULT_ATTACHMENT_CONTENT_TYPES, settings
    from moonmind.workflows.temporal.artifacts import TemporalArtifactValidationError

    monkeypatch.setattr(
        settings.workflow,
        "agent_job_attachment_allowed_content_types",
        list(DEFAULT_ATTACHMENT_CONTENT_TYPES),
    )
    gif = base64.b64decode(_REVIEW_GIF_B64)
    async with environment() as session:
        artifacts = service.get_temporal_artifact_service(
            session, transaction_ownership=ArtifactTransactionOwnership.CALLER
        )
        for link_type, metadata in [
            ("input.attachment", {"name": "inbound.gif", "attachmentKind": "input"}),
            ("output.artifact", {"name": "generic.gif"}),
        ]:
            row, _ = await artifacts.create(
                principal="workflow:wf-a",
                content_type="image/gif",
                link=ExecutionRef("moonmind", "wf-a", "run-a", link_type),
                metadata_json=metadata,
            )
            with pytest.raises(
                TemporalArtifactAuthorizationError, match="scoped review"
            ):
                await artifacts.write_review_image_complete(
                    artifact_id=row.artifact_id,
                    principal="workflow:wf-a",
                    payload=gif,
                    content_type="image/gif",
                )
            with pytest.raises(
                TemporalArtifactValidationError,
                match="unsupported attachment content type image/gif",
            ):
                await artifacts.write_payload_complete(
                    artifact_id=row.artifact_id,
                    principal="workflow:wf-a",
                    payload=gif,
                    content_type="image/gif",
                )
        row, _ = await artifacts.create(
            principal="workflow:wf-a",
            content_type="image/avif",
            link=ExecutionRef("moonmind", "wf-a", "run-a", "review.item"),
            metadata_json={"name": "claimed.avif"},
            trusted_review_submission=True,
        )
        with pytest.raises(
            TemporalArtifactValidationError, match="review image type or signature"
        ):
            await artifacts.write_review_image_complete(
                artifact_id=row.artifact_id,
                principal="workflow:wf-a",
                payload=gif,
                content_type="image/avif",
            )
        await session.rollback()
