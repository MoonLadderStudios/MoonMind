"""Unit tests for MM-1030 Omnigent terminal execution normalization."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from moonmind.omnigent.bridge_artifacts import (
    LocalOmnigentArtifactGateway,
    OmnigentArtifactError,
    OmnigentCaptureBundle,
    build_omnigent_result,
    build_omnigent_terminal_refs,
)
from moonmind.omnigent.bridge_store import (
    FIRST_MESSAGE_ITEM_FRONTIER_KEY,
    JOURNAL_TAIL_KEY,
    SEALED_JOURNAL_CHUNKS_KEY,
    OmnigentDigestMismatchError,
)
from moonmind.omnigent.execute import (
    _ACTIVITY_HEARTBEAT_STATE,
    OmnigentContractError,
    OmnigentSessionStillRunningError,
    OmnigentTurnNotStartedError,
    _agent_items,
    _await_marked_turn_terminal,
    _build_capture_bundle,
    _build_omnigent_first_message,
    _durable_terminal_status_with_evidence,
    _enqueue_stream_events,
    _first_message_text,
    _JournaledTurnEvidence,
    _marked_turn_failure_snapshot,
    _marked_turn_item_state,
    _marked_turn_timeout_diagnostics,
    _marked_turn_timeout_message,
    _MarkedTurnStartWatchdog,
    _reconcile_inactive_marked_turn,
    _resolve_agent_id,
    _resolve_initial_context_message,
    _safe_heartbeat,
    _session_authority_observation,
    _snapshot_confirms_current_turn_terminal,
    _snapshot_contains_current_turn_progress,
    _snapshot_projects_inactive_turn,
    _stream_queue,
    normalize_omnigent_observation,
    run_omnigent_execution,
)
from moonmind.schemas.agent_runtime_models import (
    AgentExecutionRequest,
    AgentRuntimeStepExecutionLaunch,
    RuntimeCommandInvocation,
)
from tests.helpers.omnigent_children import child_created
from tests.helpers.omnigent_informational_frames import (
    PRIVATE_TEXT,
    informational_frames,
)
from tests.helpers.omnigent_journal import StagedBatches, restored_events


def _captured_path(root, name):
    paths = list(root.rglob(name))
    assert len(paths) == 1, paths
    return paths[0]


def _request() -> AgentExecutionRequest:
    return AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        executionProfileRef="profile:test",
        correlationId="corr-1",
        idempotencyKey="idem-1",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("selected_skill", [False, True])
@pytest.mark.parametrize(
    "harness", ["claude-native", "codex-native", "opencode-native", None]
)
async def test_shared_command_transport_preserves_context_and_recorded_retry(
    harness, selected_skill
):
    from types import SimpleNamespace

    request = _request()
    request.runtime_command = RuntimeCommandInvocation(
        kind="slash_command",
        source="leading_slash",
        sourcePath="instructions",
        command="review",
        rawCommand="/review --local",
        instructionBody="Check the requested changes.",
        targetRuntime="omnigent",
        detectionStatus="detected",
        hintStatus="opaque",
        recognitionMode="selected_harness",
        requiresRuntimeRecognition=True,
    )
    text = "/review --local\nCheck the requested changes.\n\nPrepared Skill and repository context."
    if selected_skill:
        request.resolved_skillset_ref = "art-resolved-fix-comments"
        request.parameters = {
            "metadata": {"moonmind": {"selectedSkill": "fix-comments"}},
            "omnigent": {
                "_moonmindProfileAuthorization": {
                    "providerProfileId": "selected-profile",
                    "hostLeaseRef": "lease-1",
                    "materializedInputPaths": {"review-context": "inputs/review.txt"},
                }
            },
        }

    class Gateway:
        saved = None

        async def write_json(self, *, payload, **_):
            self.saved = json.dumps(payload)
            return "artifact://prepared-command"

        async def read_text(self, ref):
            assert ref == "artifact://prepared-command"
            return self.saved

    gateway = Gateway()
    first_message = await _build_omnigent_first_message(
        request=request,
        prompt={"text": text},
        artifact_gateway=gateway,
    )
    if harness is None:
        with pytest.raises(OmnigentContractError, match="admitted Omnigent harness"):
            await _resolve_initial_context_message(
                request=request,
                first_message=first_message,
                artifact_gateway=gateway,
                run_store=None,
                durable_row=None,
                workspace="/repo",
            )
        assert gateway.saved is None
        return
    message, evidence = await _resolve_initial_context_message(
        request=request,
        first_message=first_message,
        artifact_gateway=gateway,
        run_store=None,
        durable_row=None,
        workspace="/repo",
        runtime_command_harness_id=harness,
    )
    rendered = _first_message_text(message)
    if harness == "claude-native":
        assert rendered.startswith("/review --local\n")
    else:
        assert rendered.startswith("Literal runtime command text:\n")
    assert rendered.count("/review --local") == 1
    assert rendered.count("Check the requested changes.") == 1
    assert rendered.count("Prepared Skill and repository context.") == 1
    if selected_skill:
        assert rendered.count("Selected skill: fix-comments") == 1
        assert rendered.count("review-context: inputs/review.txt") == 1
    assert rendered.count("MoonMind-Omnigent-Run:") == 1

    # A retry reloads the prepared artifact, even if selection/context changes.
    replayed, replay_evidence = await _resolve_initial_context_message(
        request=request,
        first_message={
            "data": {"content": [{"type": "input_text", "text": "changed"}]}
        },
        artifact_gateway=gateway,
        run_store=None,
        durable_row=SimpleNamespace(metadata_={"initialRetrieval": evidence}),
        workspace="/repo",
        runtime_command_harness_id="opencode-native",
    )
    assert replayed == message
    assert replay_evidence == evidence


@pytest.mark.asyncio
async def test_active_heartbeat_only_turn_keeps_its_stall_ambiguous(
    monkeypatch,
    tmp_path,
) -> None:
    marker = "MoonMind-Omnigent-Run:\n  correlationId: corr-1\n  idempotencyKey: idem-1"
    streamed = {"value": 0}
    base = _never_started_client(marker, stream_shape="heartbeats", streamed=streamed)
    interruptions = []
    provider_state = {"posted": False, "interrupted": False}

    class Client(base):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.http_client = kwargs["client"]

        async def post_event(self, session_id, payload):
            provider_state["posted"] = True
            return await super().post_event(session_id, payload)

        async def get_session(self, session_id, **_):
            assert not self.http_client.is_closed
            snapshot = _never_started_snapshot(marker)
            if provider_state["posted"]:
                snapshot["active_response_id"] = (
                    None if provider_state["interrupted"] else "stuck-response"
                )
                snapshot["status"] = (
                    "idle" if provider_state["interrupted"] else "running"
                )
                snapshot["items"].append(
                    {
                        "id": "preamble",
                        "type": "message",
                        "status": "completed",
                        "data": {
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "Starting the requested work.",
                                }
                            ],
                        },
                    }
                )
            return snapshot

        async def interrupt(self, session_id):
            assert not self.http_client.is_closed
            interruptions.append(session_id)
            provider_state["interrupted"] = True

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", Client)
    monkeypatch.setattr(
        "moonmind.omnigent.execute._TERMINAL_RECONCILIATION_INTERVAL_SECONDS", 0.0
    )
    monkeypatch.setattr(
        "moonmind.omnigent.execute._resolved_marked_turn_timeout_seconds",
        lambda _: 0.05,
    )
    request = _request().model_copy(
        update={
            "parameters": {
                "omnigent": {
                    "agent": {"agentName": "opencode-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "do the work"},
                }
            }
        }
    )
    store = _RecordingBridgeStore()
    # A semantic stall is recovery evidence, not terminal evidence: even the
    # same-session recovery owner never interrupts the turn on its own.
    with pytest.raises(OmnigentSessionStillRunningError) as failure:
        await asyncio.wait_for(
            run_omnigent_execution(
                request,
                artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
                run_store=store,
                allow_same_session_continuation=True,
            ),
            timeout=3,
        )
    assert interruptions == []
    assert "progress" in str(failure.value)
    assert not store.terminal_calls
    raw, events = await restored_events(
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
        durable_row=store.row,
        batches=store.batches,
    )
    assert raw and events
    assert events[-1]["metadata"]["reconciliation"]["turnProgressSignature"]
    assert events[-1]["metadata"]["reconciliation"]["turnLastProgressAt"] > 0


@pytest.mark.asyncio
async def test_semantic_stall_budget_does_not_interrupt_an_unfinished_tool():
    loop = asyncio.get_running_loop()
    watchdog = _MarkedTurnStartWatchdog(
        loop=loop, timeout_seconds=60, stall_timeout_seconds=120
    )
    snapshot = _never_started_snapshot("marker")
    snapshot["active_response_id"] = "build-response"
    snapshot["items"].append(
        {
            "id": "build",
            "type": "function_call",
            "data": {"call_id": "build", "name": "bash"},
        }
    )
    state = _marked_turn_item_state(snapshot, marker="marker")
    assert state["unfinishedToolCall"]
    observed = loop.time()
    watchdog.observe(snapshot, state, observation_started_at=observed)
    # Quiet tool execution is not proof that its provider stalled.
    watchdog.observe(snapshot, state, observation_started_at=observed + 60)
    with pytest.raises(
        OmnigentSessionStillRunningError, match="no observable progress"
    ):
        watchdog.observe(snapshot, state, observation_started_at=observed + 121)


@pytest.mark.asyncio
async def test_semantic_stall_clock_survives_journal_restore(tmp_path):
    import time

    gateway = LocalOmnigentArtifactGateway(root=tmp_path)
    loop = asyncio.get_running_loop()
    snapshot = _never_started_snapshot("marker")
    snapshot["active_response_id"] = "stuck-response"
    state = _marked_turn_item_state(snapshot, marker="marker")
    signature = hashlib.sha256(
        json.dumps(state["signature"], sort_keys=True).encode()
    ).hexdigest()
    progress = {
        "turnProgressSignature": signature,
        "turnLastProgressAt": time.time() - 60,
    }
    ref = await gateway.write_text(
        request=_request(),
        name="normalized.jsonl",
        payload=json.dumps({"metadata": {"reconciliation": progress}}) + "\n",
        link_type="runtime.omnigent.sse.normalized",
        content_type="application/x-ndjson",
    )
    _, events = await restored_events(
        artifact_gateway=gateway,
        durable_row=SimpleNamespace(normalized_events_ref=ref),
    )
    watchdog = _MarkedTurnStartWatchdog(
        loop=loop, timeout_seconds=60, stall_timeout_seconds=1
    )
    watchdog.restore_progress_events(events)
    with pytest.raises(
        OmnigentSessionStillRunningError, match="no observable progress"
    ):
        watchdog.observe(snapshot, state, observation_started_at=loop.time())


def test_progress_signature_changes_when_existing_tool_output_advances():
    snapshot = _never_started_snapshot("marker")
    snapshot["items"].append(
        {
            "id": "out-1",
            "type": "function_call_output",
            "data": {"call_id": "call-1", "output": "first"},
        }
    )
    before = _marked_turn_item_state(snapshot, marker="marker")["signature"]
    snapshot["items"][-1]["data"]["output"] = "first\nsecond"
    after = _marked_turn_item_state(snapshot, marker="marker")["signature"]
    assert before != after


def test_marked_turn_timeout_diagnostics_explain_active_tool_and_quota_evidence() -> (
    None
):
    snapshot = {
        "status": "running",
        "active_response_id": None,
        "last_task_error": None,
        "items": [
            {
                "id": "call-wait",
                "type": "function_call",
                "status": "completed",
                "data": {"call_id": "call-wait", "name": "bash"},
            }
        ],
    }
    diagnostics = _marked_turn_timeout_diagnostics(
        session_id="session-1",
        snapshot=snapshot,
        timeout_seconds=1800.0,
        event_count=9,
        turn_state={"progress": True, "unfinishedToolCall": True},
    )

    assert diagnostics == {
        "omnigentSessionId": "session-1",
        "markedTurnTimeoutSeconds": 1800.0,
        "eventsCaptured": 9,
        "sessionStatus": "running",
        "currentTurnProgress": True,
        "unfinishedToolCall": True,
        "lastItemType": "function_call",
        "lastItemStatus": "completed",
        "lastToolName": "bash",
        "providerRateLimitEvidence": "not_observed",
    }
    message = _marked_turn_timeout_message(diagnostics)
    assert "unfinishedToolCall=true" in message
    assert "lastToolName=bash" in message
    assert "providerRateLimitEvidence=not_observed" in message

    rate_limited = _marked_turn_timeout_diagnostics(
        session_id="session-2",
        snapshot={
            "status": "failed",
            "last_task_error": {
                "code": "429",
                "message": "provider request was rate limited",
            },
        },
        timeout_seconds=1800.0,
        event_count=3,
        turn_state=None,
    )
    assert rate_limited["providerRateLimitEvidence"] == "observed"


def test_coarse_bridge_completion_without_terminal_refs_is_not_authoritative() -> None:
    coarse_projection = SimpleNamespace(
        status="completed",
        first_message_posted_at=object(),
        terminal_refs={
            "captureManifestRef": "artifact:capture-only",
            "resourceProjectionRef": "artifact:resources-only",
            "evidenceCompleteness": "partial",
        },
    )
    published_terminal = SimpleNamespace(
        status="completed",
        first_message_posted_at=object(),
        terminal_refs={
            "outputRefs": [],
            "diagnosticsRef": "artifact:diagnostics",
            "metadataRefs": {"finalSnapshotRef": "artifact:final"},
            "resourceProjection": {},
            "failureClass": None,
            "failureCode": None,
            "summary": "published terminal evidence",
        },
    )

    assert _durable_terminal_status_with_evidence(coarse_projection) is None
    assert _durable_terminal_status_with_evidence(published_terminal) == "completed"


def test_timeout_diagnostics_report_earlier_unresolved_tool_name() -> None:
    marker = "MoonMind-Omnigent-Run: unresolved-tool"
    snapshot = {
        "status": "running",
        "last_task_error": None,
        "items": [
            {
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": marker}],
                },
            },
            {
                "type": "function_call",
                "data": {"call_id": "pending", "name": "bash"},
            },
            {
                "type": "function_call",
                "data": {"call_id": "finished", "name": "git"},
            },
            {
                "type": "function_call_output",
                "data": {"call_id": "finished", "output": "done"},
            },
        ],
    }
    turn_state = _marked_turn_item_state(snapshot, marker=marker)

    assert turn_state["unfinishedToolCall"] is True
    assert turn_state["unfinishedToolName"] == "bash"
    diagnostics = _marked_turn_timeout_diagnostics(
        session_id="session-unresolved-tool",
        snapshot=snapshot,
        timeout_seconds=8400.0,
        event_count=4,
        turn_state=turn_state,
    )
    assert diagnostics["lastItemType"] == "function_call_output"
    assert diagnostics["lastToolName"] == "bash"


@pytest.mark.parametrize(
    ("snapshot", "expected"),
    [
        (None, (None, None)),
        ({}, (None, None)),
        ({"capabilities": {}, "status": ""}, ({}, None)),
        (
            {
                "interventionCapabilities": {
                    "sendMessage": True,
                    "unknown": "not-a-bool",
                },
                "status": "idle",
            },
            ({"sendMessage": True, "unknown": False}, "idle"),
        ),
    ],
)
def test_session_authority_observation_preserves_absent_fields(
    snapshot: dict[str, Any] | None,
    expected: tuple[dict[str, bool] | None, str | None],
) -> None:
    assert _session_authority_observation(snapshot) == expected


@pytest.mark.parametrize("denied", [False, 0, None, "false"])
def test_session_authority_observation_retains_explicit_denies(denied):
    from moonmind.omnigent.effective_capabilities import adapt_provider_capabilities

    observed, _ = _session_authority_observation({
        "capabilities": {"sendMessage": denied, "sendFollowUp": True}
    })
    assert observed["sendMessage"] is False
    assert adapt_provider_capabilities(observed)["sendMessage"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prompt", "inline_instruction", "artifact_text", "expected_base"),
    [
        ({"text": "Explicit prompt"}, "Inline prompt", None, "Explicit prompt"),
        (
            {"instructionRef": "artifact://prompt"},
            "Inline prompt",
            "Artifact prompt",
            "Artifact prompt",
        ),
        ({}, "Inline prompt", None, "Inline prompt"),
    ],
)
async def test_first_message_includes_terminal_continuation_authority(
    prompt: dict[str, Any],
    inline_instruction: str,
    artifact_text: str | None,
    expected_base: str,
) -> None:
    authority_instruction = "Execution continuation authority: none."
    request = _request()
    request.instruction_ref = inline_instruction
    request.parameters = {
        "metadata": {
            "moonmind": {
                "terminalContinuationAuthorityInstruction": authority_instruction
            }
        }
    }

    class Gateway:
        async def read_text(self, ref: str) -> str:
            assert ref == "artifact://prompt"
            assert artifact_text is not None
            return artifact_text

    message = await _build_omnigent_first_message(
        request=request,
        prompt=prompt,
        artifact_gateway=Gateway(),
    )
    text = _first_message_text(message)

    assert expected_base in text
    assert text.count(authority_instruction) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_review_contract_reaches_actual_native_first_message(enabled):
    request = _request()
    request.parameters = {"reviewOutput": enabled}
    message = await _build_omnigent_first_message(
        request=request, prompt={"text": "Make concepts"}, artifact_gateway=None,
    )
    text = _first_message_text(message)
    assert "Make concepts" in text
    assert ("review.submit" in text) is enabled
    assert ("MOONMIND_REVIEW_TOOLS_BEARER_TOKEN_FILE" in text) is enabled


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", [1, 3])
@pytest.mark.parametrize(
    "prompt",
    [
        {"text": "Fix the Profile list gaps."},
        {"instructionRef": "artifact://prompt"},
        {},
    ],
)
async def test_first_message_carries_admitted_remediation_context(prompt, attempt):
    request = _request()
    request.instruction_ref = "Fix the Profile list gaps."
    request.parameters = {
        "metadata": {
            "moonmind": {
                "remediationCadence": {
                    "cadence": "attempt_scoped_remediation_verification",
                    "role": "moonspec-remediation",
                    "attempt": attempt,
                    "maxAttempts": 6,
                }
            }
        },
        "remediationLoopId": "repair-profile-list",
        "remediationWorkspaceHeadRef": f"artifact://candidate/C{attempt - 1}",
        "gateResultRef": f"artifact://verification/V{attempt - 1}",
        "remainingWorkRef": f"artifact://remaining/R{attempt - 1}",
    }

    class Gateway:
        async def read_text(self, ref):
            assert ref == "artifact://prompt"
            return "Fix the Profile list gaps."

    message = await _build_omnigent_first_message(
        request=request,
        prompt=prompt,
        artifact_gateway=Gateway(),
    )
    text = _first_message_text(message)
    marker = "MoonMind remediation attempt context (JSON):\n"
    assert marker in text
    context, _ = json.JSONDecoder().raw_decode(text.split(marker, 1)[1])
    assert context == {
        "role": "moonspec-remediation",
        "attempt": attempt,
        "maxAttempts": 6,
        "remediationLoopId": "repair-profile-list",
        "remediationWorkspaceHeadRef": f"artifact://candidate/C{attempt - 1}",
        "gateResultRef": f"artifact://verification/V{attempt - 1}",
        "remainingWorkRef": f"artifact://remaining/R{attempt - 1}",
    }
    replayed = await _build_omnigent_first_message(
        request=request,
        prompt={"text": text},
        artifact_gateway=Gateway(),
    )
    assert _first_message_text(replayed).count(marker) == 1


@pytest.mark.asyncio
async def test_profile_bound_first_message_activates_resolved_skill_snapshot() -> None:
    request = _request()
    request.resolved_skillset_ref = "art-resolved-fix-comments"
    request.instruction_ref = "Inline task instructions"
    request.parameters = {
        "metadata": {"moonmind": {"selectedSkill": "fix-comments"}},
        "omnigent": {
            "_moonmindProfileAuthorization": {
                "providerProfileId": "codex",
                "hostLeaseRef": "lease-1",
            }
        },
    }

    class Gateway:
        async def read_text(self, _ref: str) -> str:
            raise AssertionError("the explicit prompt should not read an artifact")

    message = await _build_omnigent_first_message(
        request=request,
        prompt={"text": "Execute the selected skill"},
        artifact_gateway=Gateway(),
    )
    text = _first_message_text(message)

    assert text.startswith("Active MoonMind skill snapshot:")
    assert "Selected skill: fix-comments" in text
    assert (
        "Read `/opt/moonmind-skills/fix-comments/SKILL.md` first" in text
    )
    assert "set `MOONMIND_ACTIVE_SKILLS_DIR`" in text
    assert text.endswith("Execute the selected skill")


def test_current_turn_progress_ignores_prior_terminal_work() -> None:
    marker = """MoonMind-Omnigent-Run:
  correlationId: workflow-1
  idempotencyKey: continuation-2"""
    prior_only = {
        "items": [
            {"type": "message", "data": {"role": "assistant", "content": []}},
            {"type": "function_call_output", "data": {}},
            {
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": marker}],
                },
            },
        ]
    }
    current_progress = {
        "items": [*prior_only["items"], {"type": "function_call", "data": {}}]
    }

    assert not _snapshot_contains_current_turn_progress(prior_only, marker=marker)
    assert _snapshot_contains_current_turn_progress(current_progress, marker=marker)


def test_marked_tool_progress_requires_terminal_assistant_evidence() -> None:
    marker = """MoonMind-Omnigent-Run:
  correlationId: workflow-1
  idempotencyKey: continuation-2"""
    items = [
        {
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": marker}],
            },
        },
        {"type": "function_call_output", "data": {}},
    ]

    assert not _snapshot_confirms_current_turn_terminal(
        {
            "status": "running",
            "active_response_id": "response-1",
            "items": items,
        },
        marker=marker,
    )
    assert not _snapshot_confirms_current_turn_terminal(
        {"status": "idle", "active_response_id": None, "items": items},
        marker=marker,
    )
    completed_items = [
        *items,
        {
            "type": "message",
            "data": {
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Done"}],
            },
        },
    ]
    assert _snapshot_confirms_current_turn_terminal(
        {"status": "running", "active_response_id": None, "items": completed_items},
        marker=marker,
    )
    assert not _snapshot_confirms_current_turn_terminal(
        {"status": "running", "items": items},
        marker=marker,
    )


@pytest.mark.parametrize(
    "harness",
    [
        "codex-native",
        "claude-native",
        "opencode-native",
        "custom",
        "codex-native-ui",
        None,
    ],
)
@pytest.mark.parametrize("has_output", [True, False])
def test_terminal_assistant_closes_stale_call_before_turn_diff(
    harness, has_output
) -> None:
    """Regression for the stalled implementation turn in workflow db2c38f9."""

    marker = """MoonMind-Omnigent-Run:
  correlationId: workflow-1
  idempotencyKey: implementation-1"""
    snapshot = {
        "status": "idle",
        "harness": harness,
        "active_response_id": None,
        "items": [
            {
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": marker}],
                },
            },
            {
                "type": "function_call",
                "data": {"name": "shell", "call_id": "npm-without-output"},
            },
            {
                "type": "message",
                "data": {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Completed."}],
                },
            },
            {
                "type": "function_call",
                "data": {"name": "turn_diff", "call_id": "turn-diff-1"},
            },
            {
                "type": "function_call_output",
                "data": {"call_id": "turn-diff-1", "output": "diff"},
            },
        ],
    }

    if not has_output:
        snapshot["items"].pop()
    state = _marked_turn_item_state(snapshot, marker=marker)
    assert state["terminalAssistantAfterWork"] is (harness == "codex-native")
    assert state["unfinishedToolCall"] is (harness != "codex-native" and not has_output)
    assert _snapshot_confirms_current_turn_terminal(snapshot, marker=marker) is (
        harness == "codex-native"
    )


@pytest.mark.asyncio
async def test_stream_queue_marks_pre_post_terminal_as_stale() -> None:
    release_current_event = asyncio.Event()

    class Client:
        async def stream_events(self, _session_id):
            yield {"type": "session.terminal", "status": "completed"}
            await release_current_event.wait()
            yield {"type": "session.terminal", "status": "completed"}

    queue = _stream_queue()
    message_posted = asyncio.Event()
    task = asyncio.create_task(
        _enqueue_stream_events(
            client=Client(),
            session_id="session-1",
            queue=queue,
            message_posted=message_posted,
        )
    )

    stale_event, stale_after_post, _size = await queue.get()
    message_posted.set()
    release_current_event.set()
    current_event, current_after_post, _size = await queue.get()
    assert await task is None

    assert stale_event["type"] == "session.terminal"
    assert stale_after_post is False
    assert current_event["type"] == "session.terminal"
    assert current_after_post is True


@pytest.mark.asyncio
async def test_snapshot_polling_waits_for_marked_turn_running_transition() -> None:
    marker = "MoonMind-Omnigent-Run: continuation-2"
    prior_terminal = {"status": "completed", "items": []}
    current_items = [
        {
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": marker}],
            },
        },
        {"type": "function_call_output", "data": {}},
    ]

    class Client:
        def __init__(self) -> None:
            self.snapshots = [
                prior_terminal,
                {"status": "running", "items": current_items},
                {
                    "status": "running",
                    "active_response_id": None,
                    "items": current_items,
                },
            ]
            self.calls = 0

        async def get_session(self, _session_id: str, **_: bool) -> dict[str, Any]:
            index = min(self.calls, len(self.snapshots) - 1)
            self.calls += 1
            return self.snapshots[index]

    status, snapshot = await _await_marked_turn_terminal(
        client=Client(),
        session_id="session-1",
        marker=marker,
        event_count=4,
        terminal_status="completed",
        interval_seconds=0.001,
        quiet_period_seconds=0.002,
        tool_only_quiet_period_seconds=0.002,
    )

    assert status == "completed"
    assert snapshot["items"] == current_items


@pytest.mark.asyncio
async def test_snapshot_polling_accepts_marked_progress_while_session_is_idle() -> None:
    marker = "MoonMind-Omnigent-Run: continuation-2"
    terminal = {
        "status": "idle",
        "items": [
            {
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": marker}],
                },
            },
            {
                "type": "message",
                "data": {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Done"}],
                },
            },
        ],
    }

    class Client:
        async def get_session(self, _session_id: str, **_: bool) -> dict[str, Any]:
            return terminal

    status, snapshot = await _await_marked_turn_terminal(
        client=Client(),
        session_id="session-1",
        marker=marker,
        event_count=4,
        terminal_status="completed",
        interval_seconds=0.001,
        quiet_period_seconds=0.002,
    )

    assert status == "completed"
    assert snapshot is terminal


@pytest.mark.asyncio
async def test_snapshot_polling_uses_pre_dispatch_item_ids_when_marker_is_evicted() -> None:
    """A capped stock snapshot must not erase current-turn terminal evidence."""

    marker = "MoonMind-Omnigent-Run: continuation-with-many-tools"
    baseline_item_ids = frozenset({"prior-1", "prior-2"})
    terminal = {
        "status": "idle",
        "active_response_id": None,
        "items": [
            {
                "id": "call-current",
                "type": "function_call",
                "data": {"call_id": "call-current"},
            },
            {
                "id": "output-current",
                "type": "function_call_output",
                "data": {"call_id": "call-current"},
            },
            {
                "id": "assistant-current",
                "type": "message",
                "data": {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Done"}],
                },
            },
        ],
    }

    class Client:
        async def get_session(self, _session_id: str, **_: bool) -> dict[str, Any]:
            return terminal

    assert not _snapshot_contains_current_turn_progress(terminal, marker=marker)
    assert _snapshot_contains_current_turn_progress(
        terminal,
        marker=marker,
        baseline_item_ids=baseline_item_ids,
    )
    assert not _snapshot_contains_current_turn_progress(
        {
            "status": "idle",
            "items": [{"id": "prior-1", "type": "function_call_output"}],
        },
        marker=marker,
        baseline_item_ids=baseline_item_ids,
    )
    status, snapshot = await _await_marked_turn_terminal(
        client=Client(),
        session_id="session-1",
        marker=marker,
        baseline_item_ids=baseline_item_ids,
        event_count=9,
        terminal_status="completed",
        interval_seconds=0.001,
        quiet_period_seconds=0.002,
    )

    assert status == "completed"
    assert snapshot is terminal


@pytest.mark.asyncio
async def test_snapshot_polling_preserves_marked_provider_failure() -> None:
    marker = "MoonMind-Omnigent-Run: failed-turn"
    failed = {
        "status": "failed",
        "items": [
            {
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": marker}],
                },
            },
            {"type": "function_call_output", "data": {}},
        ],
    }

    class Client:
        async def get_session(self, _session_id: str, **_: bool) -> dict[str, Any]:
            return failed

    status, snapshot = await _await_marked_turn_terminal(
        client=Client(),
        session_id="session-1",
        marker=marker,
        event_count=2,
        terminal_status="completed",
        interval_seconds=0.001,
    )

    assert status == "failed"
    assert snapshot is failed


@pytest.mark.asyncio
async def test_snapshot_polling_waits_for_quiet_after_stale_idle_tool_output() -> None:
    marker = "MoonMind-Omnigent-Run: continuation-2"
    marked_user = {
        "id": "item-user",
        "type": "message",
        "status": "completed",
        "data": {
            "role": "user",
            "content": [{"type": "input_text", "text": marker}],
        },
    }
    snapshots = [
        {
            "status": "idle",
            "items": [
                marked_user,
                {
                    "id": "assistant-preamble",
                    "type": "message",
                    "status": "completed",
                    "data": {
                        "role": "assistant",
                        "content": [
                            {"type": "output_text", "text": "I will inspect it."}
                        ],
                    },
                },
            ],
        },
        {
            "status": "idle",
            "items": [
                marked_user,
                {
                    "id": "assistant-preamble",
                    "type": "message",
                    "status": "completed",
                    "data": {
                        "role": "assistant",
                        "content": [
                            {"type": "output_text", "text": "I will inspect it."}
                        ],
                    },
                },
                {
                    "id": "call-1",
                    "type": "function_call",
                    "status": "completed",
                    "data": {"call_id": "call-1"},
                },
            ],
        },
        {
            "status": "idle",
            "items": [
                marked_user,
                {
                    "id": "assistant-preamble",
                    "type": "message",
                    "status": "completed",
                    "data": {
                        "role": "assistant",
                        "content": [
                            {"type": "output_text", "text": "I will inspect it."}
                        ],
                    },
                },
                {
                    "id": "call-1",
                    "type": "function_call",
                    "status": "completed",
                    "data": {"call_id": "call-1"},
                },
                {
                    "id": "output-1",
                    "type": "function_call_output",
                    "status": "completed",
                    "data": {"call_id": "call-1"},
                },
            ],
        },
        {
            "status": "idle",
            "items": [
                marked_user,
                {
                    "id": "assistant-preamble",
                    "type": "message",
                    "status": "completed",
                    "data": {
                        "role": "assistant",
                        "content": [
                            {"type": "output_text", "text": "I will inspect it."}
                        ],
                    },
                },
                {
                    "id": "call-1",
                    "type": "function_call",
                    "status": "completed",
                    "data": {"call_id": "call-1"},
                },
                {
                    "id": "output-1",
                    "type": "function_call_output",
                    "status": "completed",
                    "data": {"call_id": "call-1"},
                },
                {
                    "id": "call-2",
                    "type": "function_call",
                    "status": "completed",
                    "data": {"call_id": "call-2"},
                },
            ],
        },
        {
            "status": "idle",
            "items": [
                marked_user,
                {
                    "id": "assistant-preamble",
                    "type": "message",
                    "status": "completed",
                    "data": {
                        "role": "assistant",
                        "content": [
                            {"type": "output_text", "text": "I will inspect it."}
                        ],
                    },
                },
                {
                    "id": "call-1",
                    "type": "function_call",
                    "status": "completed",
                    "data": {"call_id": "call-1"},
                },
                {
                    "id": "output-1",
                    "type": "function_call_output",
                    "status": "completed",
                    "data": {"call_id": "call-1"},
                },
                {
                    "id": "call-2",
                    "type": "function_call",
                    "status": "completed",
                    "data": {"call_id": "call-2"},
                },
                {
                    "id": "output-2",
                    "type": "function_call_output",
                    "status": "completed",
                    "data": {"call_id": "call-2"},
                },
            ],
        },
    ]

    class Client:
        def __init__(self) -> None:
            self.calls = 0

        async def get_session(self, _session_id: str, **_: bool) -> dict[str, Any]:
            index = min(self.calls, len(snapshots) - 1)
            self.calls += 1
            return snapshots[index]

    client = Client()
    status, snapshot = await _await_marked_turn_terminal(
        client=client,
        session_id="session-1",
        marker=marker,
        event_count=4,
        terminal_status="completed",
        interval_seconds=0.001,
        quiet_period_seconds=0.02,
        tool_only_quiet_period_seconds=0.02,
    )

    assert status == "completed"
    assert snapshot["items"][-1]["id"] == "output-2"
    assert client.calls >= 6


def _marked_user_item(marker: str) -> dict[str, Any]:
    return {
        "id": "item-user",
        "type": "message",
        "status": "completed",
        "data": {
            "role": "user",
            "content": [{"type": "input_text", "text": marker}],
        },
    }


@pytest.mark.asyncio
async def test_snapshot_polling_fails_fast_when_accepted_turn_never_starts() -> None:
    """Replay mm:00166f20: idle session, marker visible, zero provider work.

    The stock native runner emitted ``response.completed`` for the message
    injection itself while the harness never began the turn. Waiting the full
    no-progress budget cannot produce work that does not exist.
    """

    marker = "MoonMind-Omnigent-Run: never-started"
    idle_without_work = {
        "status": "idle",
        "active_response_id": None,
        "items": [
            {"id": "terminal-created", "type": "resource_event", "data": {}},
            _marked_user_item(marker),
            {"id": "terminal-deleted", "type": "resource_event", "data": {}},
        ],
    }

    class Client:
        def __init__(self) -> None:
            self.calls = 0

        async def get_session(self, _session_id: str, **_: bool) -> dict[str, Any]:
            self.calls += 1
            return idle_without_work

    client = Client()
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(OmnigentTurnNotStartedError) as excinfo:
        await _await_marked_turn_terminal(
            client=client,
            session_id="session-1",
            marker=marker,
            event_count=10,
            terminal_status="completed",
            timeout_seconds=30.0,
            interval_seconds=0.001,
            turn_start_timeout_seconds=0.02,
        )

    assert loop.time() - started < 5.0
    assert client.calls >= 2
    assert excinfo.value.code == "OMNIGENT_CURRENT_TURN_NOT_STARTED"
    assert isinstance(excinfo.value, OmnigentSessionStillRunningError)
    assert "never started" in str(excinfo.value)
    assert "no provider work exists" in str(excinfo.value)


@pytest.mark.asyncio
async def test_snapshot_polling_rearms_after_transient_active_response() -> None:
    """A completed injection response cannot permanently prove agent work started."""

    marker = "MoonMind-Omnigent-Run: transient-active-never-started"
    transient_active = {
        "status": "running",
        "active_response_id": "injection-response",
        "items": [_marked_user_item(marker)],
    }
    running_without_work = {
        "status": "running",
        "active_response_id": None,
        "items": [_marked_user_item(marker)],
    }

    class Client:
        def __init__(self) -> None:
            self.calls = 0

        async def get_session(self, _session_id: str, **_: bool) -> dict[str, Any]:
            self.calls += 1
            if self.calls == 1:
                return transient_active
            return running_without_work

    client = Client()
    with pytest.raises(OmnigentTurnNotStartedError) as excinfo:
        await _await_marked_turn_terminal(
            client=client,
            session_id="session-1",
            marker=marker,
            event_count=3,
            terminal_status="completed",
            timeout_seconds=1.0,
            interval_seconds=0.001,
            turn_start_timeout_seconds=0.02,
        )

    assert client.calls >= 2
    assert excinfo.value.code == "OMNIGENT_CURRENT_TURN_NOT_STARTED"
    assert excinfo.value.snapshot == running_without_work


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "active_without_items",
    [
        {"status": "running", "active_response_id": "resp-1"},
        # Stale idle status with a live response id: the response id wins.
        {"status": "idle", "active_response_id": "resp-1"},
    ],
    ids=["running-status", "idle-status-with-active-response"],
)
async def test_snapshot_polling_start_watchdog_defers_to_active_projection(
    active_without_items: dict[str, Any],
) -> None:
    """An active projection without items is slow work, not a dropped turn."""

    marker = "MoonMind-Omnigent-Run: slow-start"
    running_without_items = {
        **active_without_items,
        "items": [_marked_user_item(marker)],
    }

    class Client:
        async def get_session(self, _session_id: str, **_: bool) -> dict[str, Any]:
            return running_without_items

    with pytest.raises(OmnigentSessionStillRunningError) as excinfo:
        await _await_marked_turn_terminal(
            client=Client(),
            session_id="session-1",
            marker=marker,
            event_count=4,
            terminal_status="completed",
            timeout_seconds=1.0,
            interval_seconds=0.001,
            turn_start_timeout_seconds=0.01,
        )

    assert not isinstance(excinfo.value, OmnigentTurnNotStartedError)
    assert excinfo.value.code == "OMNIGENT_CURRENT_TURN_TERMINAL_AMBIGUOUS"


@pytest.mark.asyncio
async def test_snapshot_polling_start_watchdog_requires_fresh_post_deadline_read() -> (
    None
):
    """A read that began before the deadline cannot prove the turn never started."""

    marker = "MoonMind-Omnigent-Run: slow-read-at-deadline"
    idle_without_work = {
        "status": "idle",
        "active_response_id": None,
        "items": [_marked_user_item(marker)],
    }
    completed = {
        "status": "idle",
        "active_response_id": None,
        "items": [
            _marked_user_item(marker),
            {
                "id": "assistant-final",
                "type": "message",
                "status": "completed",
                "data": {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Done"}],
                },
            },
        ],
    }

    class Client:
        def __init__(self) -> None:
            self.calls = 0

        async def get_session(self, _session_id: str, **_: bool) -> dict[str, Any]:
            self.calls += 1
            if self.calls == 1:
                # Started before the 0.02s deadline, completes after it while
                # the provider begins work behind the blocked read.
                await asyncio.sleep(0.05)
                return idle_without_work
            return completed

    status, snapshot = await _await_marked_turn_terminal(
        client=Client(),
        session_id="session-1",
        marker=marker,
        event_count=4,
        terminal_status="completed",
        interval_seconds=0.001,
        quiet_period_seconds=0.002,
        turn_start_timeout_seconds=0.02,
    )

    assert status == "completed"
    assert snapshot is completed


class _RecordingBridgeStore:
    """Permissive bridge-store double that records terminal finalization only."""

    def __init__(self) -> None:
        self.batches = []
        self.terminal_calls: list[dict[str, Any]] = []
        self.row = SimpleNamespace(
            bridge_session_id="bridge-never-started",
            omnigent_session_id=None,
            status="created",
            first_message_state="created",
            first_message_posted_at=None,
            first_message_pending_id=None,
            first_message_item_id=None,
            omnigent_endpoint_ref=None,
            terminal_refs={},
            metadata_={},
        )

    async def get_binding(self, *_args: object, **_kwargs: object) -> None:
        return None

    async def list_events(self, *_args: object, **_kwargs: object) -> list[dict]:
        return []

    async def stage_journal_batch(self, _, batch, **kwargs):
        self.batches.append(batch)
        self.row.metadata_.setdefault(JOURNAL_TAIL_KEY, batch.start)

    async def latest_stream_cursor(self, _):
        return 0

    async def journal_windows(self, session_id):
        return await StagedBatches(self.batches).journal_windows(session_id)

    async def read_journal_batches(self, session_id, **window):
        return await StagedBatches(self.batches).read_journal_batches(
            session_id, **window
        )

    async def attach_active_journal_refs(
        self,
        _bridge_session_id: str,
        *,
        raw_ref: str,
        normalized_ref: str,
        new_chunk: bool = False,
        batches=(),
    ) -> SimpleNamespace:
        del self.batches[: len(batches)]
        if not self.batches:
            self.row.metadata_.pop(JOURNAL_TAIL_KEY, None)
        current = getattr(self.row, "normalized_events_ref", None)
        if new_chunk and current:
            self.row.metadata_.setdefault(SEALED_JOURNAL_CHUNKS_KEY, []).append(
                {"raw": self.row.raw_events_ref, "normalized": current}
            )
        self.row.raw_events_ref = raw_ref
        self.row.normalized_events_ref = normalized_ref
        return self.row

    async def mark_terminal(
        self,
        idempotency_key: str,
        *,
        status: str,
        terminal_refs: dict[str, Any] | None = None,
    ) -> SimpleNamespace:
        self.terminal_calls.append(
            {
                "idempotencyKey": idempotency_key,
                "status": status,
                "terminalRefs": dict(terminal_refs or {}),
            }
        )
        return self.row

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        async def _record(*_args: object, **_kwargs: object) -> SimpleNamespace:
            return self.row

        return _record


def _never_started_snapshot(marker: str) -> dict[str, Any]:
    return {
        "status": "idle",
        "active_response_id": None,
        "items": [
            {"id": "prior-item", "type": "message"},
            {
                "id": "marked-user",
                "type": "message",
                "status": "completed",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": marker}],
                },
            },
        ],
    }


def _never_started_client(
    marker: str,
    *,
    stream_shape: str,
    streamed: dict[str, int],
    transient_active_before_close: bool = False,
    persistent_terminal_active: bool = False,
) -> type:
    """Provider double that accepts the marked message and never starts the turn.

    ``stream_shape`` selects the SSE behaviour after acceptance: ``heartbeats``
    emits only liveness frames, ``silent`` keeps the stream open without ever
    emitting, ``closes`` ends the stream cleanly after one heartbeat, and
    ``completed-then-heartbeats`` reproduces a terminal response id that remains
    projected as active without any ordered work.
    """

    idle_without_work = _never_started_snapshot(marker)
    transient_active = {
        **idle_without_work,
        "status": "running",
        "active_response_id": "injection-response",
    }

    class FakeClient:
        def __init__(self, **_: object) -> None:
            self.posted = asyncio.Event()
            self.post_dispatch_snapshot_count = 0

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "opencode-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            self.posted.set()
            return {"pending_id": "pending-1"}

        async def stream_events(self, session_id: str):
            await self.posted.wait()
            if stream_shape == "silent":
                await asyncio.Event().wait()
            elif stream_shape == "closes":
                streamed["value"] += 1
                yield {"type": "session.heartbeat", "status": "running"}
            elif stream_shape in {"completed-then-heartbeats", "completed-only"}:
                for event_type, status in (
                    ("response.in_progress", "in_progress"),
                    ("response.completed", "completed"),
                ):
                    streamed["value"] += 1
                    yield {
                        "type": event_type,
                        "response": {
                            "id": "injection-response",
                            "status": status,
                        },
                    }
                while True:
                    streamed["value"] += 1
                    yield (
                        {
                            "type": "response.completed",
                            "response": {"id": "injection-response"},
                        }
                        if stream_shape == "completed-only"
                        else {"type": "session.heartbeat", "status": "running"}
                    )
                    await asyncio.sleep(0.005)
            else:
                while True:
                    streamed["value"] += 1
                    yield {"type": "session.heartbeat", "status": "running"}
                    await asyncio.sleep(0.005)

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            if not self.posted.is_set():
                return {
                    "status": "idle",
                    "active_response_id": None,
                    "items": [{"id": "prior-item", "type": "message"}],
                }
            self.post_dispatch_snapshot_count += 1
            if persistent_terminal_active:
                return transient_active
            if transient_active_before_close and self.post_dispatch_snapshot_count == 1:
                return transient_active
            return idle_without_work

    return FakeClient


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "agent_name", ["opencode-native-ui", "codex-native-ui", "claude-native-ui"]
)
@pytest.mark.parametrize("crash_at", [None, "journal", "harvest"])
@pytest.mark.parametrize(
    ("quota_message", "reset_at"),
    [
        pytest.param(None, None, id="reauth"),
        pytest.param(
            "You've hit your session limit · resets 12:30pm (UTC)",
            "2026-12-02T12:30:00+00:00",
            id="quota",
        ),
        pytest.param(
            "You've hit your 5-hour limit · resets 11:10pm (UTC)",
            "2026-12-02T23:10:00+00:00",
            id="five_hour",
        ),
    ],
)
async def test_provider_rejection_after_injection_completion(
    monkeypatch, tmp_path, agent_name, crash_at, quota_message, reset_at
):
    """The injection response must not hide a later native failure behind polling."""
    replay = json.loads(
        (
            Path(__file__).parents[2]
            / "fixtures/omnigent/provider_rejection_after_injection.json"
        ).read_text()
    )
    if quota_message:
        replay["events"][2]["timestamp"] = "2026-12-02T09:05:30Z"
        replay["events"][2]["error"] = {
            "code": "native_turn_error",
            "message": quota_message,
        }
    marker = "MoonMind-Omnigent-Run:\n  correlationId: corr-1\n  idempotencyKey: idem-1"
    base = _never_started_client(marker, stream_shape="silent", streamed={"value": 0})
    retrying = False
    crashed = False
    posts = []

    class WorkerCrash(BaseException):
        pass

    class Store(_RecordingBridgeStore):
        async def attach_session(self, _, session_id):
            self.row.omnigent_session_id = session_id
            return self.row

        async def mark_posted(self, _, **kwargs):
            self.row.first_message_state = "posted"
            self.row.first_message_posted_at = "2026-09-06T00:00:00Z"
            return self.row

        async def append_events(self, _, events):
            nonlocal crashed
            if (
                crash_at == "journal"
                and not crashed
                and any(
                    event["type"] == "session.status"
                    and event["normalizedStatus"] == "failed"
                    for event in events
                )
            ):
                crashed = True
                raise WorkerCrash()

    store = Store()

    class Client(base):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            if retrying:
                self.posted.set()

        async def post_event(self, session_id, payload):
            posts.append(session_id)
            return await super().post_event(session_id, payload)

        async def list_agents(self):
            return {"items": [{"id": "agent-1", "name": agent_name}]}

        async def stream_events(self, session_id):
            assert not retrying, (
                "journaled terminal evidence must precede SSE reattachment"
            )
            await self.posted.wait()
            for event in replay["events"]:
                yield event
                await asyncio.sleep(0)
            await asyncio.Event().wait()

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", Client)

    # Keep the production watchdog budget: this test classifies native failure,
    # and journal I/O must not race an unrelated 50ms turn-start deadline.
    # The test-level timeout still bounds a regression that resumes polling.
    async def capture_with_crash(**kwargs):
        nonlocal crashed
        if crash_at == "harvest" and not crashed and kwargs["harvest_resources"]:
            crashed = True
            raise WorkerCrash()
        return await _build_capture_bundle(**kwargs)

    monkeypatch.setattr(
        "moonmind.omnigent.execute._build_capture_bundle", capture_with_crash
    )
    request = _request().model_copy(
        update={
            "parameters": {
                "omnigent": {
                    "agent": {"agentName": agent_name},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "assess issue"},
                }
            }
        }
    )
    gateway = LocalOmnigentArtifactGateway(root=tmp_path)
    if crash_at:
        with pytest.raises(WorkerCrash):
            await run_omnigent_execution(
                request, artifact_gateway=gateway, run_store=store
            )
        assert not store.terminal_calls
        raw, restored = await restored_events(
            artifact_gateway=gateway, durable_row=store.row, batches=store.batches
        )
        assert raw and any(e["normalizedStatus"] == "failed" for e in restored)
        retrying = True
    result = await run_omnigent_execution(
        request,
        artifact_gateway=gateway,
        run_store=store,
    )
    assert posts == ["session-1"]
    assert result.failure_class == "integration_error"
    if quota_message:
        assert result.retry_recommendation == "retry_after_cooldown"
        assert result.provider_error_code == "native_turn_error"
        assert result.provider_failure["providerErrorClass"] == "rate_limit"
        assert result.provider_failure["resetAt"] == reset_at
        assert result.retry_disposition == "wait"
        from moonmind.workflows.temporal.workflows.agent_run import MoonMindAgentRun

        assert MoonMindAgentRun._result_requires_provider_cooldown(result)
        assert quota_message in result.summary
    else:
        assert result.retry_recommendation == "reauthenticate"
        assert result.provider_error_code == "codex_reauth_required"
        assert "requires explicit opt in" in result.summary
    assert "never started" not in result.summary
    assert result.diagnostics_ref and result.output_refs
    assert store.terminal_calls[-1]["status"] == "failed"
    assert (quota_message or "requires explicit opt in") in store.terminal_calls[-1][
        "terminalRefs"
    ]["summary"]


@pytest.mark.parametrize(
    "scenario",
    ["replayed", "other-session", "newer-user", "active", "unknown", "blank"],
)
@pytest.mark.parametrize("source", ["live", "journal"])
def test_native_failure_requires_current_turn_authority(scenario, source):
    snapshot = _never_started_snapshot("current-marker")
    event = {
        "type": "session.status",
        "status": "failed",
        "conversation_id": "session-1",
        "error": {"code": "native_turn_error", "message": "provider rejected request"},
    }
    if scenario == "other-session":
        event["conversation_id"] = "another-session"
    elif scenario == "newer-user":
        snapshot["items"].append(
            {"type": "message", "data": {"role": "user", "content": []}}
        )
    elif scenario == "active":
        snapshot["active_response_id"] = "live-response"
    elif scenario == "unknown":
        event["status"] = "new-provider-status"
    elif scenario == "blank":
        event["error"]["message"] = " "
    if source == "journal":
        metadata = {} if scenario == "replayed" else {"postDispatchRawEventIndex": 0}
        failure = _journaled_failure(event, metadata, snapshot)
    else:
        failure = _marked_turn_failure_snapshot(
            event,
            snapshot,
            session_id="session-1",
            marker="current-marker",
            arrived_after_message_post=scenario != "replayed",
        )
    assert failure is None


def _journaled_failure(
    event: dict[str, Any], reconciliation: dict[str, Any], snapshot: dict[str, Any]
) -> dict[str, Any] | None:
    """What a retry makes of one failed frame in the saved journal."""
    evidence = _JournaledTurnEvidence(
        SimpleNamespace(
            restore_progress_events=lambda _events: None,
            observe_terminal_response_event=lambda _event: None,
        ),
        snapshot=snapshot,
        session_id="session-1",
        marker="current-marker",
    )
    evidence.observe_normalized(
        [
            {
                "normalizedStatus": "failed",
                "metadata": {"reconciliation": reconciliation},
            }
        ]
    )
    evidence.observe_raw(0, [event])
    return evidence.failure_snapshot


def _undelivered_snapshot(marker: str) -> dict[str, Any]:
    """The marked message is still queued: Codex never accepted it as an item."""
    return {
        "status": "idle",
        "active_response_id": None,
        "items": [{"id": "terminal-resource", "type": "resource_event"}],
        "pending_inputs": [{"content": [{"type": "input_text", "text": marker}]}],
    }


def _undelivered_failure_event() -> dict[str, Any]:
    replay = json.loads(
        (
            Path(__file__).parents[2]
            / "fixtures/omnigent/codex_startup_pending_undelivered.json"
        ).read_text()
    )
    return copy.deepcopy(replay["events"][-1])


def test_undelivered_response_failure_is_marked_turn_failure():
    failure = _marked_turn_failure_snapshot(
        _undelivered_failure_event(),
        _undelivered_snapshot("current-marker"),
        session_id="session-1",
        marker="current-marker",
        arrived_after_message_post=True,
    )

    assert failure is not None
    assert failure["status"] == "failed"
    assert failure["providerErrorCode"] == "agent_startup_pending"
    assert failure["last_task_error"]["code"] == "agent_startup_pending"
    assert "still starting" in failure["summary"]


@pytest.mark.parametrize(
    "scenario",
    ["replayed", "delivered", "not-pending", "active", "blank", "no-error"],
)
def test_undelivered_response_failure_requires_current_turn_authority(scenario):
    snapshot = _undelivered_snapshot("current-marker")
    event = _undelivered_failure_event()
    error = event["response"]["error"]
    if scenario == "delivered":
        del error["undelivered"]
    elif scenario == "not-pending":
        snapshot["pending_inputs"] = []
    elif scenario == "active":
        snapshot["active_response_id"] = "live-response"
    elif scenario == "blank":
        error["message"] = " "
    elif scenario == "no-error":
        event["response"]["error"] = None

    assert (
        _marked_turn_failure_snapshot(
            event,
            snapshot,
            session_id="session-1",
            marker="current-marker",
            arrived_after_message_post=scenario != "replayed",
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_undelivered_startup_failure_does_not_wait_for_turn_start_budget(
    monkeypatch, tmp_path
):
    """Omnigent's undelivered turn failure ends the attempt with its own cause.

    The production turn-start budget (300s) is kept, so only the live failure
    edge can finish this test inside its timeout.
    """
    replay = json.loads(
        (
            Path(__file__).parents[2]
            / "fixtures/omnigent/codex_startup_pending_undelivered.json"
        ).read_text()
    )
    marker = "MoonMind-Omnigent-Run:\n  correlationId: corr-1\n  idempotencyKey: idem-1"
    posts = []
    posted = asyncio.Event()

    class Client:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self):
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload):
            return {"id": "session-1"}

        async def post_event(self, session_id, payload):
            posts.append(session_id)
            posted.set()
            return {"pending_id": "pending-1", "queued": True}

        async def stream_events(self, session_id):
            await posted.wait()
            for event in replay["events"]:
                yield event
                await asyncio.sleep(0)
            await asyncio.Event().wait()

        async def get_session(self, session_id, **_):
            if not posted.is_set():
                return {"status": "idle", "active_response_id": None, "items": []}
            return _undelivered_snapshot(marker)

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", Client)
    store = _RecordingBridgeStore()
    request = _request().model_copy(
        update={
            "parameters": {
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "assess issue"},
                }
            }
        }
    )

    result = await run_omnigent_execution(
        request,
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
        run_store=store,
    )

    assert posts == ["session-1"]
    assert result.provider_error_code == "agent_startup_pending"
    assert "still starting" in result.summary
    assert "never started" not in result.summary
    assert result.diagnostics_ref and result.output_refs
    assert store.terminal_calls[-1]["status"] == "failed"


@pytest.mark.parametrize("index", [None, -1, True, "0", 99])
def test_journaled_failure_requires_valid_dispatch_provenance(index):
    """Old journal shapes cannot turn pre-dispatch replay into live evidence."""
    event = {
        "type": "session.status",
        "status": "failed",
        "conversation_id": "session-1",
        "error": {
            "message": "provider rejected credential",
            "code": "codex_reauth_required",
        },
    }
    snapshot = _never_started_snapshot("current-marker")
    assert _journaled_failure(event, {"postDispatchRawEventIndex": 0}, snapshot)
    assert (
        _journaled_failure(event, {"postDispatchRawEventIndex": index}, snapshot)
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "scenario",
        "stream_shape",
        "expected_source",
        "transient_active",
        "persistent_terminal_active",
    ),
    [
        ("heartbeats", "heartbeats", "session_heartbeat_snapshot", False, False),
        ("silent", "silent", "stream_idle_snapshot", False, False),
        ("closes", "closes", None, False, False),
        ("closes-after-transient-active", "closes", None, True, False),
        (
            "completed-response-stays-active",
            "completed-then-heartbeats",
            None,
            False,
            True,
        ),
        ("only-completion-frames", "completed-only", None, False, True),
    ],
)
async def test_run_omnigent_execution_finalizes_never_started_turn(
    monkeypatch,
    tmp_path,
    scenario: str,
    stream_shape: str,
    expected_source: str | None,
    transient_active: bool,
    persistent_terminal_active: bool,
) -> None:
    """Replay mm:00166f20 through the production boundary for every stream shape.

    The start budget is owned by the post-dispatch path, so it must fire whether
    the stream carries only heartbeats, stays open in silence, or closes before
    any terminal frame. The failure is finalized here rather than raised: the
    decisive idle snapshot is captured as evidence, the bridge row is marked
    terminal, and the typed result is returned so every execution shape
    releases its authorities through normal cleanup.
    """

    correlation_id = f"corr-never-started-{scenario}"
    idempotency_key = f"idem-never-started-{scenario}"
    marker = (
        "MoonMind-Omnigent-Run:\n"
        f"  correlationId: {correlation_id}\n"
        f"  idempotencyKey: {idempotency_key}"
    )
    streamed = {"value": 0}
    store = _RecordingBridgeStore()
    heartbeat_state: dict[str, Any] = {}

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(
        "moonmind.omnigent.execute.OmnigentHttpClient",
        _never_started_client(
            marker,
            stream_shape=stream_shape,
            streamed=streamed,
            transient_active_before_close=transient_active,
            persistent_terminal_active=persistent_terminal_active,
        ),
    )
    monkeypatch.setattr(
        "moonmind.omnigent.execute._TERMINAL_RECONCILIATION_INTERVAL_SECONDS", 0.0
    )
    # Allow the first journal/snapshot observation to complete under CI I/O
    # latency before the watchdog expires; the separate 10s bound stays strict.
    turn_start_timeout_seconds = 0.5
    monkeypatch.setattr(
        "moonmind.omnigent.execute._MARKED_TURN_START_TIMEOUT_SECONDS",
        turn_start_timeout_seconds,
    )

    loop = asyncio.get_running_loop()
    started = loop.time()
    token = _ACTIVITY_HEARTBEAT_STATE.set(heartbeat_state)
    try:
        result = await run_omnigent_execution(
            AgentExecutionRequest(
                agentKind="external",
                agentId="omnigent",
                correlationId=correlation_id,
                idempotencyKey=idempotency_key,
                parameters={
                    "omnigent": {
                        "agent": {"agentName": "opencode-native-ui"},
                        "session": {"allowEmptyWorkspace": True},
                        "prompt": {"text": "do the work"},
                    },
                },
            ),
            artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
            run_store=store,
        )
    finally:
        _ACTIVITY_HEARTBEAT_STATE.reset(token)

    assert loop.time() - started < 10.0, (
        "the never-started turn must fail inside the turn-start budget, not the "
        "no-progress or Activity budget"
    )
    if stream_shape == "heartbeats":
        assert streamed["value"] >= 1
    # Typed terminal result, returned rather than raised.
    assert result.failure_class == "integration_error"
    assert result.provider_error_code == "OMNIGENT_CURRENT_TURN_NOT_STARTED"
    assert result.retry_recommendation == "retry_step_execution"
    assert "never started" in result.summary
    assert result.metadata["normalizedStatus"] == "failed"
    assert result.metadata["omnigentSessionId"] == "session-1"
    # Evidence: the decisive idle snapshot is in the bundle and the bridge row
    # is finalized with terminal refs.
    assert result.diagnostics_ref
    assert result.output_refs
    persisted = [
        path.read_text(encoding="utf-8", errors="ignore")
        for path in tmp_path.rglob("*")
        if path.is_file()
    ]
    assert any("marked-user" in text for text in persisted), (
        "the decisive idle snapshot must be captured as terminal evidence"
    )
    assert any("OMNIGENT_CURRENT_TURN_NOT_STARTED" in text for text in persisted)
    assert [call["status"] for call in store.terminal_calls] == ["failed"]
    assert store.terminal_calls[0]["idempotencyKey"] == idempotency_key
    assert store.terminal_calls[0]["terminalRefs"]
    # Operator contract: the watchdog fields are heartbeated while waiting.
    assert heartbeat_state["turnEverActive"] is transient_active
    if persistent_terminal_active:
        assert heartbeat_state["turnTerminalResponseIds"] == ["injection-response"]
    assert heartbeat_state["turnStartTimeoutSeconds"] == turn_start_timeout_seconds
    assert heartbeat_state["turnStartWaitSeconds"] is not None
    if expected_source is not None:
        assert heartbeat_state["markedTurnObservationSource"] == expected_source


@pytest.mark.asyncio
async def test_start_watchdog_keeps_budget_visible_while_activity_defers_it() -> None:
    """Transient activity defers enforcement without hiding the start budget."""

    loop = asyncio.get_running_loop()
    watchdog = _MarkedTurnStartWatchdog(loop=loop, timeout_seconds=300.0)
    watchdog.observe(
        {"status": "running", "active_response_id": "injection-response"},
        {"boundarySource": "marker", "progress": False},
        observation_started_at=loop.time(),
    )

    active_fields = watchdog.heartbeat_fields()
    assert watchdog.armed is False
    assert active_fields["turnCurrentlyActive"] is True
    assert active_fields["turnStartWaitSeconds"] is not None
    assert active_fields["turnStartTimeoutSeconds"] == 300.0

    watchdog.observe(
        {"status": "running", "active_response_id": None},
        {"boundarySource": "marker", "progress": True},
        observation_started_at=loop.time(),
    )
    progressed_fields = watchdog.heartbeat_fields()
    assert progressed_fields["turnStartWaitSeconds"] is None
    assert progressed_fields["turnStartTimeoutSeconds"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event_type",
    [
        "response.completed",
        "response.failed",
        "response.error",
        "response.incomplete",
        "response.policy_denied",
        "response.cancelled",
    ],
)
async def test_start_watchdog_rejects_active_id_for_known_terminal_response(
    event_type: str,
) -> None:
    """An exact terminal response id is stale projection, not live-work authority."""

    loop = asyncio.get_running_loop()
    watchdog = _MarkedTurnStartWatchdog(
        loop=loop,
        timeout_seconds=0.01,
        started_at=loop.time() - 1.0,
    )
    watchdog.observe_terminal_response_event(
        {
            "type": event_type,
            "response": {"id": "injection-response", "status": "completed"},
        }
    )

    with pytest.raises(OmnigentTurnNotStartedError):
        watchdog.observe(
            {"status": "running", "active_response_id": "injection-response"},
            {"boundarySource": "marker", "progress": False},
            observation_started_at=loop.time(),
        )

    fields = watchdog.heartbeat_fields()
    assert fields["turnCurrentlyActive"] is False
    assert fields["turnActiveResponseKnownTerminal"] is True
    assert fields["turnTerminalResponseIds"] == ["injection-response"]


@pytest.mark.asyncio
async def test_start_watchdog_restores_terminal_ids_from_durable_journal(
    tmp_path,
) -> None:
    """Durable terminal events survive a crash before the next heartbeat."""

    gateway = LocalOmnigentArtifactGateway(root=tmp_path)
    request = _request()
    raw_ref = await gateway.write_text(
        request=request,
        name="runtime.omnigent.sse.raw.jsonl",
        payload=(
            '{"type":"response.failed",'
            '"response":{"id":"durable-terminal-response"}}\n'
        ),
        link_type="runtime.omnigent.sse.raw",
        content_type="application/x-ndjson",
    )
    normalized_ref = await gateway.write_text(
        request=request,
        name="runtime.omnigent.sse.normalized.jsonl",
        payload=(
            '{"eventType":"response.failed",'
            '"normalizedStatus":"failed","sequence":1}\n'
        ),
        link_type="runtime.omnigent.sse.normalized",
        content_type="application/x-ndjson",
    )

    class DurableRow:
        raw_events_ref = raw_ref
        normalized_events_ref = normalized_ref

    raw_events, _ = await restored_events(
        artifact_gateway=gateway,
        durable_row=DurableRow(),
    )
    loop = asyncio.get_running_loop()
    watchdog = _MarkedTurnStartWatchdog(
        loop=loop,
        timeout_seconds=0.01,
        started_at=loop.time() - 1.0,
    )
    for event in raw_events:
        watchdog.observe_terminal_response_event(event)

    with pytest.raises(OmnigentTurnNotStartedError):
        watchdog.observe(
            {
                "status": "running",
                "active_response_id": "durable-terminal-response",
            },
            {"boundarySource": "marker", "progress": False},
            observation_started_at=loop.time(),
        )

    assert watchdog.heartbeat_fields()["turnTerminalResponseIds"] == [
        "durable-terminal-response"
    ]


@pytest.mark.asyncio
async def test_start_watchdog_preserves_different_live_response_authority() -> None:
    """A terminal injection response cannot disarm a distinct live response."""

    loop = asyncio.get_running_loop()
    watchdog = _MarkedTurnStartWatchdog(
        loop=loop,
        timeout_seconds=0.01,
        started_at=loop.time() - 1.0,
    )
    watchdog.observe_terminal_response_event(
        {"type": "response.completed", "responseId": "injection-response"}
    )
    watchdog.observe(
        {"status": "running", "active_response_id": "harness-response"},
        {"boundarySource": "marker", "progress": False},
        observation_started_at=loop.time(),
    )

    assert watchdog.currently_active is True
    assert watchdog.active_response_known_terminal is False
    assert watchdog.armed is False


@pytest.mark.asyncio
async def test_start_watchdog_budget_is_anchored_at_dispatch_acceptance() -> None:
    """The budget runs from when the provider accepted the message, not from construction."""

    loop = asyncio.get_running_loop()
    accepted_at = loop.time() - 10.0
    watchdog = _MarkedTurnStartWatchdog(
        loop=loop, timeout_seconds=300.0, started_at=accepted_at
    )

    assert watchdog.started_at == accepted_at
    assert watchdog.deadline == pytest.approx(accepted_at + 300.0)
    assert watchdog.heartbeat_fields()["turnStartWaitSeconds"] >= 10.0

    unanchored = _MarkedTurnStartWatchdog(loop=loop, timeout_seconds=300.0)
    assert unanchored.started_at >= accepted_at + 10.0


@pytest.mark.asyncio
async def test_reconcile_inactive_marked_turn_observes_supplied_snapshot_first() -> (
    None
):
    """A reattach snapshot projecting live work disarms the budget before any early return."""

    marker = "MoonMind-Omnigent-Run: reattach-active"
    running_without_items = {
        "status": "running",
        "active_response_id": "resp-1",
        "items": [_marked_user_item(marker)],
    }

    class Client:
        async def get_session(self, _session_id: str, **_: bool) -> dict[str, Any]:
            raise AssertionError("the supplied snapshot must be observed, not re-read")

    loop = asyncio.get_running_loop()
    watchdog = _MarkedTurnStartWatchdog(loop=loop, timeout_seconds=0.0)

    reconciled = await _reconcile_inactive_marked_turn(
        client=Client(),
        session_id="session-1",
        marker=marker,
        baseline_item_ids=None,
        event_count=3,
        snapshot=running_without_items,
        snapshot_observed_at=loop.time() - 1.0,
        start_watchdog=watchdog,
    )

    assert reconciled is None, "an active turn with no items is not terminal"
    assert watchdog.ever_active is True
    assert watchdog.armed is False


@pytest.mark.asyncio
async def test_reconcile_inactive_marked_turn_fires_only_on_fresh_read() -> None:
    """An idle no-work snapshot read before the deadline cannot fire the budget."""

    marker = "MoonMind-Omnigent-Run: reattach-idle"
    idle_without_work = {
        "status": "idle",
        "active_response_id": None,
        "items": [_marked_user_item(marker)],
    }

    class Client:
        def __init__(self) -> None:
            self.calls = 0

        async def get_session(self, _session_id: str, **_: bool) -> dict[str, Any]:
            self.calls += 1
            return idle_without_work

    loop = asyncio.get_running_loop()
    watchdog = _MarkedTurnStartWatchdog(loop=loop, timeout_seconds=0.0)
    client = Client()

    stale = await _reconcile_inactive_marked_turn(
        client=client,
        session_id="session-1",
        marker=marker,
        baseline_item_ids=None,
        event_count=3,
        snapshot=idle_without_work,
        snapshot_observed_at=watchdog.deadline - 1.0,
        start_watchdog=watchdog,
    )
    assert stale is None
    assert watchdog.armed is True
    assert client.calls == 0

    with pytest.raises(OmnigentTurnNotStartedError) as excinfo:
        await _reconcile_inactive_marked_turn(
            client=client,
            session_id="session-1",
            marker=marker,
            baseline_item_ids=None,
            event_count=3,
            start_watchdog=watchdog,
        )
    assert client.calls == 1
    assert excinfo.value.snapshot == idle_without_work

@pytest.mark.asyncio
async def test_snapshot_polling_start_watchdog_requires_visible_boundary() -> None:
    """Without a marker or item frontier the turn boundary cannot be proven."""

    marker = "MoonMind-Omnigent-Run: evicted"
    idle_unmarked = {
        "status": "idle",
        "active_response_id": None,
        "items": [{"id": "prior-1", "type": "function_call_output", "data": {}}],
    }

    class Client:
        async def get_session(self, _session_id: str, **_: bool) -> dict[str, Any]:
            return idle_unmarked

    with pytest.raises(OmnigentSessionStillRunningError) as excinfo:
        await _await_marked_turn_terminal(
            client=Client(),
            session_id="session-1",
            marker=marker,
            event_count=4,
            terminal_status="completed",
            timeout_seconds=1.0,
            interval_seconds=0.001,
            turn_start_timeout_seconds=0.01,
        )

    assert not isinstance(excinfo.value, OmnigentTurnNotStartedError)


@pytest.mark.asyncio
async def test_snapshot_polling_start_watchdog_accepts_late_first_item() -> None:
    """Work that appears inside the start budget completes normally."""

    marker = "MoonMind-Omnigent-Run: late-start"
    idle_without_work = {
        "status": "idle",
        "active_response_id": None,
        "items": [_marked_user_item(marker)],
    }
    completed = {
        "status": "idle",
        "active_response_id": None,
        "items": [
            _marked_user_item(marker),
            {
                "id": "assistant-final",
                "type": "message",
                "status": "completed",
                "data": {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Done"}],
                },
            },
        ],
    }

    class Client:
        def __init__(self) -> None:
            self.calls = 0

        async def get_session(self, _session_id: str, **_: bool) -> dict[str, Any]:
            self.calls += 1
            return idle_without_work if self.calls <= 3 else completed

    status, snapshot = await _await_marked_turn_terminal(
        client=Client(),
        session_id="session-1",
        marker=marker,
        event_count=4,
        terminal_status="completed",
        interval_seconds=0.001,
        quiet_period_seconds=0.002,
        turn_start_timeout_seconds=5.0,
    )

    assert status == "completed"
    assert snapshot is completed


@pytest.mark.asyncio
async def test_snapshot_polling_does_not_count_slow_stale_read_as_quiet() -> None:
    """Provider read latency cannot hide tools produced during that read."""

    marker = "MoonMind-Omnigent-Run: slow-snapshot-race"
    marked_user = {
        "id": "item-user",
        "type": "message",
        "status": "completed",
        "data": {
            "role": "user",
            "content": [{"type": "input_text", "text": marker}],
        },
    }
    assistant_snapshot = {
        "status": "idle",
        "items": [
            marked_user,
            {
                "id": "assistant-preamble",
                "type": "message",
                "status": "completed",
                "data": {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Inspecting"}],
                },
            },
        ],
    }
    tool_snapshot = {
        "status": "idle",
        "items": [
            *assistant_snapshot["items"],
            {
                "id": "call-late",
                "type": "function_call",
                "status": "completed",
                "data": {"call_id": "call-late"},
            },
            {
                "id": "output-late",
                "type": "function_call_output",
                "status": "completed",
                "data": {"call_id": "call-late"},
            },
        ],
    }

    class Client:
        def __init__(self) -> None:
            self.calls = 0

        async def get_session(self, _session_id: str, **_: bool) -> dict[str, Any]:
            self.calls += 1
            if self.calls == 2:
                # This stale response arrives after the entire quiet period.
                await asyncio.sleep(0.03)
                return assistant_snapshot
            return assistant_snapshot if self.calls == 1 else tool_snapshot

    client = Client()
    status, snapshot = await _await_marked_turn_terminal(
        client=client,
        session_id="session-1",
        marker=marker,
        event_count=4,
        terminal_status="completed",
        interval_seconds=0.001,
        quiet_period_seconds=0.02,
        tool_only_quiet_period_seconds=0.02,
    )

    assert status == "completed"
    assert snapshot["items"][-1]["id"] == "output-late"
    assert client.calls >= 4


@pytest.mark.asyncio
async def test_initial_context_is_persisted_before_first_message_digest(
    tmp_path,
) -> None:
    """Retired native-RAG posture (MoonLadderStudios/MoonMind#4192).

    First-message preparation no longer runs retrieval injection: the
    authored message ships unchanged and evidence records the disabled
    state through the established path.
    """
    request = _request()
    request.parameters = {"metadata": {}}
    gateway = LocalOmnigentArtifactGateway(root=tmp_path)
    recorded: list[dict[str, Any]] = []

    class Store:
        async def record_initial_context(self, key, *, evidence):
            assert key == "idem-1"
            recorded.append(dict(evidence))

    message, evidence = await _resolve_initial_context_message(
        request=request,
        first_message={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "Do work"}],
            },
        },
        artifact_gateway=gateway,
        run_store=Store(),
        durable_row=None,
        workspace=str(tmp_path),
    )

    assert _first_message_text(message).startswith("Do work")
    assert "SYSTEM SAFETY NOTICE" not in _first_message_text(message)
    assert evidence["contextPackRef"] is None
    assert evidence["state"] == "disabled"
    assert evidence["truncated"] is False
    assert evidence["firstMessageConsumedContextRef"] is False
    assert evidence["preparedMessageRef"].startswith("artifact://omnigent/")
    prepared_payload = json.dumps(
        message, sort_keys=True, separators=(",", ":")
    ).encode()
    assert evidence["preparedMessageDigest"] == hashlib.sha256(
        prepared_payload
    ).hexdigest()
    assert message["metadata"]["moonmindIdempotencyKey"] == "idem-1"
    assert "MoonMind-Omnigent-Run:" in _first_message_text(message)
    assert recorded == [evidence]


@pytest.mark.asyncio
async def test_initial_context_pack_is_published_through_artifact_gateway(
    tmp_path,
) -> None:
    """Retired native-RAG posture: no context pack is published.

    MoonLadderStudios/MoonMind#4192 removed native retrieval injection, so
    first-message preparation never mints a context-pack artifact. The
    authored message ships unchanged with disabled retrieval evidence.
    """
    request = _request()
    request.parameters = {"metadata": {}}
    gateway = LocalOmnigentArtifactGateway(root=tmp_path / "published")

    message, evidence = await _resolve_initial_context_message(
        request=request,
        first_message={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "Do work"}],
            },
        },
        artifact_gateway=gateway,
        run_store=None,
        durable_row=None,
        workspace=str(tmp_path),
    )

    assert _first_message_text(message).startswith("Do work")
    assert evidence["contextPackRef"] is None
    assert evidence["state"] == "disabled"
    assert (
        request.parameters["metadata"].get("moonmind", {}).get(
            "retrievalDurabilityAuthority"
        )
        is None
    )


@pytest.mark.asyncio
async def test_required_context_artifact_publication_failure_fails_before_commit(
    tmp_path,
) -> None:
    """Retired native-RAG posture: required retrieval is unavailable.

    MoonLadderStudios/MoonMind#4192 removed native retrieval injection, so
    a required initial-context request fails before commit with the retired
    unavailable contract error instead of an artifact-publication error.
    """
    request = _request()
    request.parameters = {"metadata": {}, "rag": {"required": True}}

    with pytest.raises(
        OmnigentContractError,
        match="required initial context retrieval is unavailable",
    ):
        await _resolve_initial_context_message(
            request=request,
            first_message={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Do work"}],
                },
            },
            artifact_gateway=LocalOmnigentArtifactGateway(
                root=tmp_path / "published"
            ),
            run_store=None,
            durable_row=None,
            workspace=str(tmp_path),
        )


@pytest.mark.asyncio
async def test_initial_context_retry_reuses_exact_prepared_message(
    tmp_path,
) -> None:
    request = _request()
    gateway = LocalOmnigentArtifactGateway(root=tmp_path)
    prepared = {
        "type": "message",
        "data": {
            "role": "user",
            "content": [{"type": "input_text", "text": "persisted context message"}],
        },
    }
    prepared_ref = await gateway.write_json(
        request=request,
        name="input.omnigent.first_message.prepared.json",
        payload=prepared,
        link_type="input.omnigent.first_message.prepared",
    )

    class Row:
        metadata_ = {
            "initialRetrieval": {
                "state": "completed",
                "contextPackRef": "artifact://context/pack.json",
                "preparedMessageRef": prepared_ref,
            }
        }

    # Retired native-RAG posture: retries restore the persisted prepared
    # message without rerunning retrieval (no injection entrypoint remains).
    message, evidence = await _resolve_initial_context_message(
        request=request,
        first_message={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "new message"}],
            },
        },
        artifact_gateway=gateway,
        run_store=None,
        durable_row=Row(),
        workspace=str(tmp_path),
    )

    assert message == prepared
    assert evidence == Row.metadata_["initialRetrieval"]


@pytest.mark.asyncio
@pytest.mark.parametrize("artifact_payload", ["[]", "{not-json"])
async def test_initial_context_retry_rejects_corrupt_prepared_message(
    tmp_path, artifact_payload: str
) -> None:
    request = _request()
    gateway = LocalOmnigentArtifactGateway(root=tmp_path)
    prepared_ref = await gateway.write_text(
        request=request,
        name="input.omnigent.first_message.prepared.json",
        payload=artifact_payload,
        link_type="input.omnigent.first_message.prepared",
        content_type="application/json",
    )

    class Row:
        metadata_ = {"initialRetrieval": {"preparedMessageRef": prepared_ref}}

    with pytest.raises((OmnigentContractError, json.JSONDecodeError)):
        await _resolve_initial_context_message(
            request=request,
            first_message={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Do work"}],
                },
            },
            artifact_gateway=gateway,
            run_store=None,
            durable_row=Row(),
            workspace=str(tmp_path),
        )


@pytest.mark.asyncio
async def test_initial_context_retry_rejects_missing_prepared_message(tmp_path) -> None:
    class Row:
        metadata_ = {
            "initialRetrieval": {
                "preparedMessageRef": "artifact://omnigent/missing/prepared.json"
            }
        }

    with pytest.raises(OmnigentArtifactError):
        await _resolve_initial_context_message(
            request=_request(),
            first_message={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Do work"}],
                },
            },
            artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
            run_store=None,
            durable_row=Row(),
            workspace=str(tmp_path),
        )


@pytest.mark.asyncio
async def test_required_initial_context_fails_before_message_commit(
    tmp_path,
) -> None:
    request = _request()
    request.parameters = {"rag": {"required": True}, "metadata": {}}

    # Retired native-RAG posture (MoonLadderStudios/MoonMind#4192): no
    # injection entrypoint remains; a required request fails with disabled
    # retrieval evidence before the message commits.
    with pytest.raises(OmnigentContractError, match="required initial context"):
        await _resolve_initial_context_message(
            request=request,
            first_message={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Do work"}],
                },
            },
            artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
            run_store=None,
            durable_row=None,
            workspace=str(tmp_path),
        )


@pytest.mark.asyncio
async def test_restore_active_journals_preserves_committed_retry_prefix(tmp_path) -> None:
    gateway = LocalOmnigentArtifactGateway(root=tmp_path)
    request = _request()
    raw_ref = await gateway.write_text(
        request=request,
        name="runtime.omnigent.sse.raw.jsonl",
        payload='{"type":"response.delta","token":"[REDACTED]"}\n',
        link_type="runtime.omnigent.sse.raw",
        content_type="application/x-ndjson",
    )
    normalized_ref = await gateway.write_text(
        request=request,
        name="runtime.omnigent.sse.normalized.jsonl",
        payload='{"eventType":"response.delta","sequence":1}\n',
        link_type="runtime.omnigent.sse.normalized",
        content_type="application/x-ndjson",
    )

    completed_raw_ref = await gateway.write_text(
        request=request,
        name="runtime.omnigent.sse.raw.00000000.00000001.jsonl",
        payload='{"type":"response.created"}\n',
        link_type="runtime.omnigent.sse.raw",
        content_type="application/x-ndjson",
    )
    completed_normalized_ref = await gateway.write_text(
        request=request,
        name="runtime.omnigent.sse.normalized.00000000.00000001.jsonl",
        payload='{"eventType":"response.created","sequence":0}\n',
        link_type="runtime.omnigent.sse.normalized",
        content_type="application/x-ndjson",
    )

    class DurableRow:
        raw_events_ref = raw_ref
        normalized_events_ref = normalized_ref
        metadata_ = {
            SEALED_JOURNAL_CHUNKS_KEY: [
                {"raw": completed_raw_ref, "normalized": completed_normalized_ref}
            ]
        }

    store = StagedBatches()
    raw, normalized = await restored_events(
        artifact_gateway=gateway, durable_row=DurableRow(), store=store
    )

    assert raw == [
        {"type": "response.created"},
        {"type": "response.delta", "token": "[REDACTED]"},
    ]
    assert normalized == [
        {"eventType": "response.created", "sequence": 0},
        {"eventType": "response.delta", "sequence": 1},
    ]
    # Only the newest chunk can be missing from the index. Its events are
    # located in the chunk that holds their evidence.
    assert store.indexed == [
        {"eventType": "response.delta", "sequence": 1, "artifactRef": normalized_ref}
    ]


def _bundle(**overrides: Any) -> OmnigentCaptureBundle:
    payload = {
        "output_refs": ["artifact://omnigent/corr-1/output.omnigent.snapshot.final.json"],
        "diagnostics_ref": "artifact://omnigent/corr-1/diagnostics.omnigent.json",
        "capture_manifest_ref": "artifact://omnigent/corr-1/output.omnigent.capture_manifest.json",
        "metadata_refs": {
            "captureManifestRef": (
                "artifact://omnigent/corr-1/output.omnigent.capture_manifest.json"
            )
        },
    }
    payload.update(overrides)
    return OmnigentCaptureBundle(**payload)


def test_build_terminal_refs_persists_router_terminal_metadata() -> None:
    refs = build_omnigent_terminal_refs(
        _bundle(),
        terminal_status="failed",
        final_snapshot={"summary": "provider failed", "failureCode": "provider_error"},
    )

    assert refs["failureClass"] == "execution_error"
    assert refs["failureCode"] == "provider_error"
    assert refs["summary"] == "provider failed"


@pytest.mark.parametrize(
    "records,expected",
    [
        ({"pending_elicitations": [{"elicitation_id": "el_1"}]}, "awaiting_approval"),
        # An unconsumed message and background work wait for nobody.
        ({"pending_inputs": [{"pending_id": "p_1", "content": []}]}, "waiting"),
        ({"background_agents": [{"id": "agent-1", "type": "agent"}]}, "waiting"),
        ({}, "waiting"),
        (
            {
                "pending_inputs": [{"pending_id": "p_1", "content": []}],
                "pending_elicitations": [{"elicitation_id": "el_1"}],
            },
            "awaiting_approval",
        ),
    ],
    ids=["approval", "queued-input", "background-agents", "bare", "approval-and-input"],
)
def test_waiting_asks_an_operator_only_for_an_elicitation_record(
    records, expected
) -> None:
    assert normalize_omnigent_observation({"status": "waiting", **records}) == expected
    assert (
        normalize_omnigent_observation({"session": {"status": "waiting", **records}})
        == expected
    )


def test_waiting_session_is_not_an_inactive_turn() -> None:
    # Its background work can still continue the turn.
    assert not _snapshot_projects_inactive_turn(
        {"status": "waiting", "active_response_id": None}
    )


def test_normalize_unknown_status_raises_contract_error() -> None:
    with pytest.raises(OmnigentContractError, match="Unsupported Omnigent status"):
        normalize_omnigent_observation({"session": {"status": "mystery"}})


def test_normalize_nested_response_terminal_status() -> None:
    assert (
        normalize_omnigent_observation(
            {"type": "response.output_item.done", "response": {"status": "completed"}}
        )
        == "completed"
    )
    assert (
        normalize_omnigent_observation(
            {"data": {"response": {"status": "failed"}}}
        )
        == "failed"
    )


def test_build_omnigent_result_is_compact_terminal_success() -> None:
    result = build_omnigent_result(
        request=_request(),
        terminal_status="completed",
        session_id="sess-1",
        agent_id="agent-1",
        final_snapshot={
            "summary": "finished",
            "outputRefs": ["artifact://transcript", "artifact://snapshot"],
            "diagnosticsRef": "artifact://diagnostics",
            "captureManifestRef": "artifact://capture",
        },
        event_count=12,
        capture_bundle=_bundle(
            output_refs=["artifact://transcript", "artifact://snapshot"],
            diagnostics_ref="artifact://diagnostics",
            capture_manifest_ref="artifact://capture",
            metadata_refs={"captureManifestRef": "artifact://capture"},
        ),
    )

    assert result.failure_class is None


@pytest.mark.parametrize("current_answer", [True, False])
def test_report_result_projects_only_current_native_answer(current_answer) -> None:
    request = _request().model_copy(
        update={"parameters": {"reportOutput": {"enabled": True}}}
    )
    answer = {
        "type": "message",
        "data": {
            "role": "assistant",
            "content": [
                {
                    "type": "output_text",
                    "text": "Finding with evidence. password=synthetic-private-value",
                }
            ],
        },
    }
    user = {"type": "message", "data": {"role": "user", "content": []}}
    result = build_omnigent_result(
        request=request,
        terminal_status="completed",
        session_id="sess-1",
        agent_id="agent-1",
        final_snapshot={"items": [user, answer] if current_answer else [answer, user]},
        event_count=2,
        capture_bundle=_bundle(),
    )
    if current_answer:
        assert (
            result.metadata["lastAssistantText"]
            == "Finding with evidence. password=[REDACTED]"
        )
    else:
        assert "lastAssistantText" not in result.metadata


def test_build_omnigent_result_exposes_initial_context_pack_ref() -> None:
    request = _request()
    request.parameters = {
        "metadata": {
            "moonmind": {
                "latestContextPackRef": "artifact://context/input.context-pack.json"
            }
        }
    }

    result = build_omnigent_result(
        request=request,
        terminal_status="completed",
        session_id="session-1",
        agent_id="agent-1",
        final_snapshot={"summary": "done"},
        event_count=1,
        capture_bundle=_bundle(
            output_refs=["artifact://transcript"],
            diagnostics_ref="artifact://diagnostics",
        ),
    )

    assert result.metadata["initialContextPackRef"] == (
        "artifact://context/input.context-pack.json"
    )
    assert result.provider_error_code is None
    assert result.output_refs == ["artifact://transcript"]
    assert result.diagnostics_ref == "artifact://diagnostics"
    assert result.metadata["providerName"] == "omnigent"
    assert result.metadata["normalizedStatus"] == "completed"
    assert result.metadata["captureManifestRef"] == (
        "artifact://omnigent/corr-1/output.omnigent.capture_manifest.json"
    )


def test_build_omnigent_result_maps_snake_case_metadata() -> None:
    result = build_omnigent_result(
        request=_request(),
        terminal_status="completed",
        session_id="sess-1",
        agent_id="agent-1",
        final_snapshot={
            "summary": "finished",
            "host_type": "external",
            "capture_manifest_ref": "artifact://capture",
            "github_pr_url": "https://github.example/pr/1",
        },
        event_count=1,
        capture_bundle=_bundle(),
    )

    assert result.metadata["hostType"] == "external"
    assert result.metadata["captureManifestRef"].startswith("artifact://omnigent/")
    assert result.metadata["githubPrUrl"] == "https://github.example/pr/1"


def test_agent_items_ignores_unexpected_payload_shape() -> None:
    assert _agent_items({"items": "unexpected"}) == []


def test_resolve_agent_id_rejects_unknown_requested_name() -> None:
    with pytest.raises(OmnigentContractError, match="could not be resolved"):
        _resolve_agent_id(
            agents_payload={"items": [{"id": "agent-1", "name": "known"}]},
            requested_name="missing",
        )


def test_build_omnigent_result_is_terminal_failure_with_provider_error() -> None:
    result = build_omnigent_result(
        request=_request(),
        terminal_status="failed",
        session_id="sess-1",
        agent_id="agent-1",
        final_snapshot={"summary": "provider failed"},
        event_count=2,
        capture_bundle=_bundle(),
        provider_error_code="omnigent_failed",
    )

    assert result.failure_class == "execution_error"
    assert result.provider_error_code == "omnigent_failed"
    assert all(not ref.startswith("omnigent://") for ref in result.output_refs)
    assert not result.diagnostics_ref.startswith("omnigent://")
    assert result.metadata["normalizedStatus"] == "failed"


@pytest.mark.parametrize("terminal_status", ["completed", "canceled", "timed_out"])
def test_stale_native_quota_error_does_not_override_other_terminal_states(
    terminal_status,
):
    result = build_omnigent_result(
        request=_request(),
        terminal_status=terminal_status,
        session_id="sess-1",
        agent_id="agent-1",
        final_snapshot={
            "last_task_error": {
                "code": "native_turn_error",
                "message": "You've hit your session limit",
            }
        },
        event_count=1,
        capture_bundle=_bundle(),
    )
    assert result.provider_failure is None
    assert result.retry_recommendation is None


@pytest.mark.parametrize(
    "structured_error",
    [
        {"code": "401"},
        {"provider_error_code": "401"},
        {"providerErrorCode": "401"},
        {"provider_error_class": "auth"},
        {"providerErrorClass": "auth"},
    ],
)
def test_native_provider_structured_failure_precedes_text_fallback(structured_error):
    result = build_omnigent_result(
        request=_request(),
        terminal_status="failed",
        session_id="sess-1",
        agent_id="agent-1",
        final_snapshot={
            "last_task_error": {
                "code": "native_turn_error",
                "message": "You've hit your session limit",
                **structured_error,
            }
        },
        event_count=1,
        capture_bundle=_bundle(),
    )
    assert result.provider_failure["providerErrorClass"] == "auth"
    assert result.retry_recommendation == "reauthenticate"
    assert result.retry_disposition == "no_retry"


@pytest.mark.parametrize(
    ("reset_text", "structured_timing", "expected_reset"),
    [
        ("4pm (UTC)", {}, "2026-12-02T16:00:00+00:00"),
        ("12:05am (UTC)", {}, "2026-12-03T00:05:00+00:00"),
        ("4pm (UTC)", {"resetAt": "2026-12-04T12:00:00Z"}, "2026-12-04T12:00:00Z"),
        ("4pm (UTC)", {"retryAfterSeconds": 17}, None),
        ("12:70pm (UTC)", {}, None),
        ("4pm", {}, None),
    ],
)
def test_terminal_quota_reset_survives_recovery(
    reset_text, structured_timing, expected_reset
):
    message = f"You've hit your weekly limit · resets {reset_text}"
    snapshot = {
        "updated_at": 1796241600,  # Metadata edit at 20:00, after the 16:00 reset.
        "labels": {
            "omnigent.last_task_error_at": "1796202000",  # 09:00 UTC
            "omnigent.last_task_error_message": message,
        },
        "last_task_error": {
            "code": "native_turn_error",
            "message": message,
            **structured_timing,
        },
    }
    refs = build_omnigent_terminal_refs(
        _bundle(), terminal_status="failed", final_snapshot=snapshot
    )
    restored = build_omnigent_result(
        request=_request(),
        terminal_status="failed",
        session_id="sess-1",
        agent_id="agent-1",
        final_snapshot=refs,
        event_count=1,
        capture_bundle=_bundle(),
    )
    assert restored.provider_failure.get("resetAt") == expected_reset
    assert restored.provider_failure.get("retryAfterSeconds") == structured_timing.get(
        "retryAfterSeconds"
    )


@pytest.mark.parametrize(
    "labels",
    [
        {},
        {
            "omnigent.last_task_error_at": "1796202000",
            "omnigent.last_task_error_message": "other error",
        },
    ],
)
def test_quota_reset_requires_observation_time_for_the_same_error(labels):
    refs = build_omnigent_terminal_refs(
        _bundle(),
        terminal_status="failed",
        final_snapshot={
            "last_task_error": {
                "code": "native_turn_error",
                "message": "You've hit your weekly limit · resets 4pm (UTC)",
            },
            "labels": labels,
            "updated_at": 1796241600,
        },
    )
    assert refs["providerFailure"]["providerErrorClass"] == "rate_limit"
    assert "resetAt" not in refs["providerFailure"]


@pytest.mark.parametrize("source", ["last_task_error", "providerFailure"])
@pytest.mark.parametrize(
    ("disposition_key", "disposition"),
    [
        (None, None),
        ("retryDisposition", "unknown"),
        ("retry_disposition", "no_retry"),
        ("retryDisposition", "retry"),
        ("retry_disposition", "wait"),
    ],
)
def test_unclassified_native_failure_preserves_execution_retry(
    monkeypatch, source, disposition_key, disposition
):
    from moonmind.schemas.agent_runtime_models import AgentRunResult
    from moonmind.workflows.temporal.workflows import run as run_module

    monkeypatch.setattr(run_module.workflow, "patched", lambda _: True)
    error = {
        "providerErrorCode": "native_turn_error",
        "providerRequestId": "request-1",
        "rawErrorRef": "artifact://native-error",
    }
    if source == "last_task_error":
        error.update(code="native_turn_error", message="provider rejected request")
    if disposition_key:
        error[disposition_key] = disposition
    snapshot = {source: error}
    refs = build_omnigent_terminal_refs(
        _bundle(), terminal_status="failed", final_snapshot=snapshot
    )
    parent = run_module.MoonMindRunWorkflow()
    for final_snapshot in (snapshot, {"providerFailure": refs["providerFailure"]}):
        result = build_omnigent_result(
            request=_request(),
            terminal_status="failed",
            session_id="sess-1",
            agent_id="agent-1",
            final_snapshot=final_snapshot,
            event_count=1,
            capture_bundle=_bundle(),
        )
        returned = AgentRunResult.model_validate_json(
            result.model_dump_json(by_alias=True)
        )
        assert returned.failure_class == "execution_error"
        assert returned.provider_error_code == "native_turn_error"
        assert returned.provider_failure["providerRequestId"] == "request-1"
        assert returned.provider_failure["rawErrorRef"] == "artifact://native-error"
        assert returned.retry_disposition == (disposition or "retry")
        assert parent._activity_result_retryable(
            parent._map_agent_run_result(returned),
            failure_message="execution_error",
            tool_type="agent_runtime",
        ) == (disposition in {None, "retry", "wait"})


def test_transcript_quota_text_is_not_native_error_authority():
    result = build_omnigent_result(
        request=_request(),
        terminal_status="failed",
        session_id="sess-1",
        agent_id="agent-1",
        final_snapshot={"summary": "You've hit your session limit"},
        event_count=1,
        capture_bundle=_bundle(),
    )
    assert result.failure_class == "execution_error"
    assert result.provider_failure is None
    assert result.retry_recommendation is None


def test_build_omnigent_result_uses_valid_failure_class_for_timeout() -> None:
    result = build_omnigent_result(
        request=_request(),
        terminal_status="timed_out",
        session_id="sess-1",
        agent_id=None,
        final_snapshot={"summary": "timed out"},
        event_count=1,
        capture_bundle=_bundle(),
    )

    assert result.failure_class == "system_error"
    assert result.metadata["normalizedStatus"] == "timed_out"


@pytest.mark.asyncio
async def test_run_omnigent_execution_waits_for_terminal_result(
    monkeypatch,
    tmp_path,
) -> None:
    created_clients: list[object] = []
    heartbeats: list[dict[str, Any]] = []
    large_provider_state = "large-provider-state:" + ("x" * 12_000)

    class FakeClient:
        def __init__(self, **_: object) -> None:
            self.posted_events: list[dict[str, object]] = []
            self.stream_started = False
            created_clients.append(self)

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(
            self, payload: dict[str, object]
        ) -> dict[str, object]:
            assert payload["agent_id"] == "agent-1"
            assert payload["labels"]["moonmind.issue"] == "MM-1059"
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            assert session_id == "session-1"
            assert self.stream_started is True
            self.posted_events.append(payload)
            return {"pending_id": "pending-1"}

        async def stream_events(self, session_id: str):
            assert session_id == "session-1"
            self.stream_started = True
            yield {"session": {"status": "running"}}
            yield {"type": "response.completed"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            assert session_id == "session-1"
            return {
                "status": "completed",
                "summary": "done",
                "outputRefs": ["artifact://final"],
                "diagnosticsRef": "artifact://diagnostics",
                "transcript": large_provider_state,
            }

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv(
        "OMNIGENT_SERVER_URL",
        "https://operator@omnigent.test:443/api?debug=1",
    )
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)
    monkeypatch.setattr(
        "moonmind.omnigent.execute._safe_heartbeat",
        lambda details: heartbeats.append(details),
    )

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "title": "Execute Omnigent",
                "omnigent": {
                    "endpointRef": "endpoint:test",
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "Do the task"},
                },
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
    )

    assert result.summary == "done"
    assert result.output_refs
    assert all(ref.startswith("artifact://omnigent/") for ref in result.output_refs)
    assert result.diagnostics_ref.startswith("artifact://omnigent/")
    assert result.metadata["externalStateRef"].startswith("artifact://omnigent/")
    assert "workspaceRootRef" not in result.metadata
    assert result.metadata["checkpointKind"] == "external_state_ref"
    assert result.metadata["idempotencyKey"] == "idem-1"
    assert result.metadata["normalizedStatus"] == "completed"
    result_payload = result.model_dump(by_alias=True, mode="json")
    assert large_provider_state not in json.dumps(result_payload)
    external_state = json.loads(
        (_captured_path(tmp_path, "checkpoint.omnigent.external_state.json")).read_text(
            encoding="utf-8"
        )
    )
    assert external_state["sourceIssue"] == "MM-1077"
    assert external_state["endpoint"] == {
        "endpointRef": "endpoint:test",
        "serverUrl": "https://omnigent.test:443/api",
    }
    assert external_state["correlation"] == {
        "correlationId": "corr-1",
        "idempotencyKey": "idem-1",
        "omnigentSessionId": "session-1",
        "omnigentAgentId": "agent-1",
    }
    assert external_state["firstMessage"]["digest"]
    assert external_state["firstMessage"]["requestRef"].startswith(
        "artifact://omnigent/"
    )
    assert external_state["firstMessage"]["responseRef"].startswith(
        "artifact://omnigent/"
    )
    assert external_state["firstMessage"]["posted"] is True
    assert external_state["reattachState"]["initialSnapshotRef"].startswith(
        "artifact://omnigent/"
    )
    assert external_state["streamRefs"]["rawSseStreamRef"].startswith(
        "artifact://omnigent/"
    )
    assert external_state["snapshotRefs"]["finalSnapshotRef"].startswith(
        "artifact://omnigent/"
    )
    assert external_state["terminalResultRefs"]["diagnosticsRef"] == result.diagnostics_ref
    assert external_state["patchEvidence"]["patchUnavailable"] is True
    assert external_state["patchEvidence"]["diagnostics"][0]["code"] == (
        "omnigent_patch_unavailable"
    )
    assert large_provider_state not in json.dumps(external_state)
    assert created_clients
    assert heartbeats
    assert all("normalizedStatus" in heartbeat for heartbeat in heartbeats)
    assert all("eventsCaptured" in heartbeat for heartbeat in heartbeats)
    event_types = [
        heartbeat.get("eventType")
        for heartbeat in heartbeats
        if "eventType" in heartbeat
    ]
    assert event_types == ["", "response.completed"]


@pytest.mark.asyncio
async def test_run_omnigent_execution_accepts_native_idle_turn_edge(
    monkeypatch,
    tmp_path,
) -> None:
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    from api_service.db.models import Base, OmnigentBridgeSession
    from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore

    awaited: dict[str, object] = {}
    terminal_snapshot = {
        "status": "idle",
        "active_response_id": None,
        "summary": "done after native idle edge",
        "items": [
            {
                "id": "current-assistant",
                "type": "message",
                "data": {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Done"}],
                },
            }
        ],
    }

    class FakeClient:
        def __init__(self, **_: object) -> None:
            self.posted = asyncio.Event()

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            self.posted.set()
            return {}

        async def stream_events(self, session_id: str):
            await self.posted.wait()
            yield {"type": "session.status", "status": "idle"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            return (
                terminal_snapshot
                if self.posted.is_set()
                else {"status": "idle", "items": []}
            )

    async def capture_terminal_wait(**kwargs: object):
        awaited.update(kwargs)
        return "completed", terminal_snapshot

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)
    monkeypatch.setattr(
        "moonmind.omnigent.execute._await_marked_turn_terminal",
        capture_terminal_wait,
    )

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/bridge.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    store = OmnigentBridgeSessionStore(session_maker)

    try:
        result = await run_omnigent_execution(
            AgentExecutionRequest(
                agentKind="external",
                agentId="omnigent",
                correlationId="corr-idle-edge",
                idempotencyKey="idem-idle-edge",
                parameters={
                    "omnigent": {
                        "agent": {"agentName": "codex-native-ui"},
                        "session": {"allowEmptyWorkspace": True},
                        "prompt": {"text": "Do the task"},
                    },
                },
            ),
            artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
            run_store=store,
        )

        async with session_maker() as session:
            row = (
                await session.execute(
                    select(OmnigentBridgeSession).where(
                        OmnigentBridgeSession.idempotency_key == "idem-idle-edge"
                    )
                )
            ).scalar_one()
            bridge_session_id = row.bridge_session_id
        indexed_events = await store.list_events(bridge_session_id)
    finally:
        await engine.dispose()

    assert result.summary == "done after native idle edge"
    assert result.metadata["normalizedStatus"] == "completed"
    assert awaited["terminal_status"] == "completed"
    assert awaited["baseline_item_ids"] == frozenset()
    assert indexed_events[-1].event_type == "session.final_snapshot"
    assert indexed_events[-1].normalized_status == "completed"

    normalized_path = _captured_path(tmp_path, "runtime.omnigent.sse.normalized.jsonl")
    normalized_events = [
        json.loads(line)
        for line in normalized_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert normalized_events[-1]["type"] == "session.final_snapshot"
    assert normalized_events[-1]["normalizedStatus"] == "completed"


_ACTIVE_JOURNAL_WRITE = re.compile(r"runtime\.omnigent\.sse\.(?:raw|normalized)\.\d")


async def _durable_journal_harness(monkeypatch, tmp_path, database_url=None):
    """Real bridge store and durable artifact gateway on SQLite or PostgreSQL.

    Records the line count of every live journal write and the rows touched by
    every event-index UPDATE, so tests can bound per-event persistence work.
    """

    from sqlalchemy import event as sa_event
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    from api_service.db.models import Base
    from moonmind.omnigent.bridge_artifacts import TemporalOmnigentArtifactGateway
    from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore
    from moonmind.workflows.temporal.artifacts import (
        LocalTemporalArtifactStore,
        TemporalArtifactService,
    )

    operations = {
        "puts": 0,
        "put_bytes": 0,
        "gets": 0,
        "get_bytes": 0,
        "deletes": 0,
        "index_inserts": 0,
    }

    class CountingStore(LocalTemporalArtifactStore):
        def write_bytes(self, storage_key, payload, **kwargs):
            super().write_bytes(storage_key, payload, **kwargs)
            operations["puts"] += 1
            operations["put_bytes"] += len(payload)

        def read_bytes(self, storage_key):
            payload = super().read_bytes(storage_key)
            operations["gets"] += 1
            operations["get_bytes"] += len(payload)
            return payload

        def delete(self, storage_key):
            super().delete(storage_key)
            operations["deletes"] += 1

    blobs = CountingStore(tmp_path / "blobs")
    monkeypatch.setattr(
        TemporalArtifactService,
        "_build_store_from_settings",
        staticmethod(lambda: blobs),
    )
    engine = create_async_engine(
        database_url or f"sqlite+aiosqlite:///{tmp_path}/bridge.db",
        **({"pool_size": 1, "max_overflow": 0} if database_url else {}),
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    index_updates: list[int] = []

    def record_index_update(_conn, cursor, statement, *_args):
        sql = statement.lstrip().upper()
        if sql.startswith("INSERT INTO OMNIGENT_BRIDGE_SESSION_EVENTS"):
            operations["index_inserts"] += cursor.rowcount
        if sql.startswith("UPDATE OMNIGENT_BRIDGE_SESSION_EVENTS"):
            index_updates.append(cursor.rowcount)

    sa_event.listen(engine.sync_engine, "after_cursor_execute", record_index_update)
    sessions = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    class RecordingGateway(TemporalOmnigentArtifactGateway):
        active_writes: list[int] = []

        async def write_text(self, *, request, name, payload, link_type, **kwargs):
            if _ACTIVE_JOURNAL_WRITE.match(name):
                self.active_writes.append(payload.count("\n"))
            return await super().write_text(
                request=request,
                name=name,
                payload=payload,
                link_type=link_type,
                **kwargs,
            )

    gateway = RecordingGateway(sessions)
    gateway.active_writes = []
    return SimpleNamespace(
        engine=engine,
        sessions=sessions,
        store=OmnigentBridgeSessionStore(sessions),
        gateway=gateway,
        index_updates=index_updates,
        operations=operations,
    )


def _streamed_turn_client(attempt_streams: list[list[dict[str, Any]]]) -> type:
    """Provider double whose Nth stream attachment replays ``attempt_streams[N]``.

    The marked turn stays active until the stream's final ``idle`` frame, so a
    retry reattaches to the live stream instead of reconciling a snapshot.
    """

    state = {"posted": False, "attachments": 0}

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            return {"id": "session-1"}

        async def post_event(
            self, session_id: str, payload: dict[str, object]
        ) -> dict[str, object]:
            state["posted"] = True
            return {}

        async def stream_events(self, session_id: str):
            frames = attempt_streams[state["attachments"]]
            state["attachments"] += 1
            while not state["posted"]:
                await asyncio.sleep(0.001)
            for frame in frames:
                if isinstance(frame, BaseException):
                    raise frame
                yield frame

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            if not state["posted"]:
                return {"status": "idle", "items": []}
            return {
                "status": "running",
                "active_response_id": "response-1",
                "items": [
                    {
                        "id": "current-assistant",
                        "type": "message",
                        "data": {
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "Working"}],
                        },
                    }
                ],
            }

    return FakeClient


def _delta_frames(start: int, stop: int) -> list[dict[str, Any]]:
    return [
        {"type": "response.output_text.delta", "delta": f"token-{index}"}
        for index in range(start, stop)
    ]


async def _index_rows_without_evidence(harness, bridge_session_id: str) -> list:
    """Resolve every provider row through its actual staged or sealed bytes."""
    rows = await harness.store.list_events(bridge_session_id)
    assert rows
    missing = []
    batches = await harness.store.read_journal_batches(bridge_session_id)

    def bodies(payload):
        return {e["deduplicationKey"]: e for e in map(json.loads, payload.splitlines())}

    payloads = {None: bodies("".join(b.normalized for b in batches))}
    for row in rows:
        if row.direction == "moonmind_system":
            continue
        if row.artifact_ref not in payloads:
            payloads[row.artifact_ref] = bodies(
                await harness.gateway.read_text(row.artifact_ref)
            )
        body = payloads[row.artifact_ref].get(row.deduplication_key)
        if (
            not body
            or body["type"] != row.event_type
            or body.get("textPreview") != row.text_preview
        ):
            missing.append((row.sequence, row.event_type))
    return missing


def _stream_request(key: str) -> AgentExecutionRequest:
    return AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId=f"corr-{key}",
        idempotencyKey=f"idem-{key}",
        parameters={
            "omnigent": {
                "agent": {"agentName": "codex-native-ui"},
                "session": {"allowEmptyWorkspace": True},
                "prompt": {"text": "Do the task"},
            },
        },
    )


async def _settle_completed(**_kwargs: object):
    return "completed", {
        "status": "idle",
        "active_response_id": None,
        "summary": "done",
        "items": [],
    }


async def _measure_journal(monkeypatch, tmp_path, batch_size, database_url=None):
    """Replay identical paced or queued frames, including terminal capture."""
    from time import perf_counter

    from moonmind.omnigent import execute

    frames = _delta_frames(0, 512)
    frames.append({"type": "session.status", "status": "idle"})
    harness = await _durable_journal_harness(monkeypatch, tmp_path, database_url)
    readable = asyncio.Event()
    samples = []
    visible_ids = []
    started = 0.0
    cursor = 0

    class Client(_streamed_turn_client([frames])):
        async def stream_events(self, session_id):
            nonlocal started
            delivered = 0
            async for frame in super().stream_events(session_id):
                if delivered % batch_size == 0:
                    readable.clear()
                    started = perf_counter()
                yield frame
                delivered += 1
                if delivered % batch_size == 0:
                    await readable.wait()

    flush = execute._ActiveJournal.flush

    async def observe(journal, **kwargs):
        nonlocal cursor
        pending = journal.pending
        await flush(journal, **kwargs)
        if not pending or journal.pending:
            return
        page = await harness.store.list_event_page(
            journal._bridge_session_id, after=cursor
        )
        assert (
            len([r for r in page.rows if r.direction != "moonmind_system"]) == pending
        )
        visible_ids.extend(r.event_id for r in page.rows)
        cursor = page.rows[-1].sequence
        if page.rows[-1].event_type == "response.output_text.delta":
            assert (
                page.rows[-1].text_preview
                == f"token-{len(samples) * batch_size + batch_size - 1}"
            )
            samples.append(round(1000 * (perf_counter() - started), 3))
            readable.set()

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(execute, "OmnigentHttpClient", Client)
    monkeypatch.setattr(execute, "_await_marked_turn_terminal", _settle_completed)
    monkeypatch.setattr(execute._ActiveJournal, "flush", observe)
    capture = execute._build_capture_bundle
    phases = []

    async def snapshot():
        counters = dict(harness.operations)
        counters["index_updates"] = sum(harness.index_updates)
        counters["live_lines"] = sum(harness.gateway.active_writes)
        if database_url:
            counters.update(await _postgres_counters(harness.engine))
        phases.append(counters)

    live_peak_updates = 0

    async def record_live(*args, **kwargs):
        nonlocal live_peak_updates
        live_peak_updates = max(harness.index_updates, default=0)
        await snapshot()
        return await capture(*args, **kwargs)

    monkeypatch.setattr(execute, "_build_capture_bundle", record_live)
    try:
        await snapshot()
        result = await run_omnigent_execution(
            _stream_request("long-turn"),
            artifact_gateway=harness.gateway,
            run_store=harness.store,
        )
        await snapshot()
        assert result.metadata["normalizedStatus"] == "completed", result.summary
        row = await harness.store.get_existing("idem-long-turn")
        final = await harness.gateway.read_text(row.normalized_events_ref)
        assert await _index_rows_without_evidence(harness, row.bridge_session_id) == []
        indexed = await harness.store.list_events(row.bridge_session_id)
        assert [e.event_id for e in indexed] == visible_ids
        assert await harness.store.read_journal_batches(row.bridge_session_id) == []
        assert {
            r.artifact_ref for r in indexed if r.direction != "moonmind_system"
        } == {row.normalized_events_ref}
    finally:
        await harness.engine.dispose()

    assert len(samples) == 512 // batch_size
    assert [
        event["textPreview"]
        for event in map(json.loads, final.splitlines())
        if event["type"] == "response.output_text.delta"
    ] == [f"token-{index}" for index in range(512)]
    initial, live, total = phases

    def delta(end, start):
        return {k: end[k] - start[k] for k in end}

    metrics = {
        "delivery": batch_size,
        "live": delta(live, initial),
        "capture": delta(total, live),
        "total": delta(total, initial),
        "mean_ms": round(sum(samples) / len(samples), 3),
        "p95_ms": sorted(samples)[int(len(samples) * 0.95)],
        "progress_ms": samples,
    }
    print(
        "journal metrics",
        json.dumps({k: v for k, v in metrics.items() if k != "progress_ms"}),
    )
    for i in range(0, len(samples), 40):
        print("progress_ms", batch_size, i, samples[i : i + 40])
    # Two complete default chunks and the short terminal tail, in both formats.
    assert harness.gateway.active_writes == [256, 256, 256, 256, 1, 2]
    assert max(harness.gateway.active_writes) <= 256 + 32
    assert live_peak_updates <= 256 + 32
    # Each event changes its locator once, when its batch is sealed.
    assert metrics["live"]["index_updates"] <= len(frames) + 1
    assert metrics["live"]["live_lines"] == 1027
    assert metrics["total"]["index_updates"] <= 2 * (len(frames) + 1)
    assert metrics["live"]["deletes"] == 0
    assert metrics["total"]["index_inserts"] == len(visible_ids)
    return metrics


async def _postgres_counters(engine):
    """Force the single writer's stats out at each boundary in the test DB."""
    from sqlalchemy import text

    async with engine.begin() as conn:
        await conn.execute(text("SELECT pg_stat_force_next_flush()"))
    async with engine.connect() as conn:
        result = await conn.execute(
            text("""
            SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), '0/0') AS wal_bytes,
                   blks_read, blks_hit, tup_inserted, tup_updated, tup_deleted,
                   (SELECT n_tup_ins FROM pg_stat_user_tables
                    WHERE relname = 'omnigent_bridge_session_events') AS index_inserts
              FROM pg_stat_database WHERE datname = current_database()
        """)
        )
        return {k: int(v) for k, v in result.mappings().one().items()}


@pytest.mark.asyncio
@pytest.mark.timeout(120)
@pytest.mark.parametrize("batch_size", [1, 32], ids=["paced", "burst"])
async def test_live_journal_work_per_event_is_independent_of_journal_length(
    monkeypatch, tmp_path, batch_size
) -> None:
    await _measure_journal(monkeypatch, tmp_path, batch_size)


@pytest.mark.asyncio
@pytest.mark.timeout(120)
async def test_stream_failure_commits_every_delivered_event(
    monkeypatch, tmp_path
) -> None:
    """Events delivered before a stream error stay indexed with their evidence."""

    monkeypatch.setattr(
        "moonmind.omnigent.execute._JOURNAL_FLUSH_MAX_EVENTS", 4, raising=False
    )
    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(
        "moonmind.omnigent.execute.OmnigentHttpClient",
        _streamed_turn_client(
            [_delta_frames(0, 10) + [httpx.ReadError("provider stream reset")]]
        ),
    )
    harness = await _durable_journal_harness(monkeypatch, tmp_path)
    try:
        result = await run_omnigent_execution(
            _stream_request("stream-reset"),
            artifact_gateway=harness.gateway,
            run_store=harness.store,
        )
        row = await harness.store.get_existing("idem-stream-reset")
        indexed = await harness.store.list_events(row.bridge_session_id)
        missing_evidence = await _index_rows_without_evidence(
            harness, row.bridge_session_id
        )
    finally:
        await harness.engine.dispose()

    assert result.failure_class
    assert [
        event.text_preview
        for event in indexed
        if event.event_type == "response.output_text.delta"
    ] == [f"token-{index}" for index in range(10)]
    assert missing_evidence == []


@pytest.mark.asyncio
@pytest.mark.timeout(120)
async def test_live_journal_and_index_keep_no_informational_content(
    monkeypatch, tmp_path
) -> None:
    """Batches committed while the turn still runs are already free of it."""

    from moonmind.omnigent.bridge_store import STATUS_ACTIVE

    frames = informational_frames()
    live: dict[str, Any] = {}
    harness = await _durable_journal_harness(monkeypatch, tmp_path)

    class ObservedClient(
        _streamed_turn_client(
            [
                [
                    {"type": "session.status", "status": "running"},
                    *frames,
                    {"type": "session.status", "status": "idle"},
                ]
            ]
        )
    ):
        async def stream_events(self, session_id):
            async for frame in super().stream_events(session_id):
                if frame.get("status") == "idle":
                    while True:
                        row = await harness.store.get_existing("idem-informational")
                        rows = await harness.store.list_events(row.bridge_session_id)
                        if len(rows) > len(frames):
                            break
                        await asyncio.sleep(0.01)
                    live["status"] = row.status
                    live["batches"] = await harness.store.read_journal_batches(
                        row.bridge_session_id
                    )
                yield frame

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", ObservedClient)
    monkeypatch.setattr(
        "moonmind.omnigent.execute._await_marked_turn_terminal", _settle_completed
    )
    try:
        result = await run_omnigent_execution(
            _stream_request("informational"),
            artifact_gateway=harness.gateway,
            run_store=harness.store,
        )
        row = await harness.store.get_existing("idem-informational")
        indexed = await harness.store.list_events(row.bridge_session_id)
        missing_evidence = await _index_rows_without_evidence(
            harness, row.bridge_session_id
        )
    finally:
        await harness.engine.dispose()

    assert result.metadata["normalizedStatus"] == "completed"
    assert live["status"] == STATUS_ACTIVE
    assert missing_evidence == []
    informational = {frame["type"] for frame in frames}
    rows = [event for event in indexed if event.event_type in informational]
    assert [event.event_type for event in rows] == [frame["type"] for frame in frames]
    assert {event.normalized_status for event in rows} == {"running"}
    assert {event.text_preview for event in rows} == {None}
    recorded = [f"{batch.raw}{batch.normalized}" for batch in live["batches"]]
    assert "session.btw_sidechat" in "".join(recorded)
    recorded += [json.dumps(event.metadata_) for event in indexed]
    recorded += [
        path.read_bytes().decode(errors="replace")
        for path in (tmp_path / "blobs").rglob("*")
        if path.is_file()
    ]
    assert not [text for text in PRIVATE_TEXT if any(text in r for r in recorded)]


def _full_disk_journal_writes(monkeypatch, gateway, *, failures: int | None):
    """Fail live journal writes the way MinIO does once its disk is full."""

    from moonmind.workflows.temporal.artifacts import TemporalArtifactStorageFullError

    outage = {"remaining": failures, "failed": 0}
    write_text = gateway.write_text

    async def full_disk(*, request, name, payload, link_type, **kwargs):
        if _ACTIVE_JOURNAL_WRITE.match(name) and (
            outage["remaining"] is None or outage["remaining"] > 0
        ):
            if outage["remaining"] is not None:
                outage["remaining"] -= 1
            outage["failed"] += 1
            raise TemporalArtifactStorageFullError(
                "art_journal", operation="write_complete"
            )
        return await write_text(
            request=request, name=name, payload=payload, link_type=link_type, **kwargs
        )

    monkeypatch.setattr(gateway, "write_text", full_disk)
    return outage


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_storage_outage_keeps_progress_readable_at_stream_boundaries(
    monkeypatch, tmp_path
):
    """A failed upload must not hand control back with an in-memory-only tail."""
    from moonmind.omnigent import execute

    frames = [
        {"type": "response.output_text.delta", "delta": "one", "token": "private"},
        {"type": "response.elicitation_request", "requestId": "approval"},
        {"type": "session.status", "status": "idle"},
    ]
    harness = await _durable_journal_harness(monkeypatch, tmp_path)
    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(execute, "_JOURNAL_STORAGE_RETRY_DELAYS_SECONDS", (0.0,))
    monkeypatch.setattr(execute, "_JOURNAL_CHUNK_MAX_EVENTS", 1)
    monkeypatch.setattr(execute, "_await_marked_turn_terminal", _settle_completed)
    outage = _full_disk_journal_writes(monkeypatch, harness.gateway, failures=3)
    visible = asyncio.Event()
    observed = []
    flush = execute._ActiveJournal.flush

    class Client(_streamed_turn_client([frames])):
        async def stream_events(self, session_id):
            async for frame in super().stream_events(session_id):
                visible.clear()
                yield frame
                await visible.wait()

    async def check_boundary(journal, **kwargs):
        pending = journal.pending
        await flush(journal, **kwargs)
        if not pending:
            return
        # Publication takes this lock to move a batch into a chunk.
        async with journal._lock:
            await check_durable_state(journal)

    async def check_durable_state(journal):
        row = await harness.store.get_existing("idem-boundaries")
        indexed = await harness.store.list_events(row.bridge_session_id)
        provider = [r for r in indexed if r.direction != "moonmind_system"]
        assert len(provider) == journal.event_count
        raw, normalized = await restored_events(
            artifact_gateway=harness.gateway,
            durable_row=row,
            batches=await harness.store.read_journal_batches(row.bridge_session_id),
        )
        assert [r.event_type for r in provider] == [e["type"] for e in normalized]
        assert "private" not in json.dumps([raw, normalized])
        assert [r.deduplication_key for r in provider] == [
            e["deduplicationKey"] for e in normalized
        ]
        assert await _index_rows_without_evidence(harness, row.bridge_session_id) == []
        observed.append(provider[-1].normalized_status)
        visible.set()

    monkeypatch.setattr(execute, "OmnigentHttpClient", Client)
    monkeypatch.setattr(execute._ActiveJournal, "flush", check_boundary)
    try:
        result = await run_omnigent_execution(
            _stream_request("boundaries"),
            artifact_gateway=harness.gateway,
            run_store=harness.store,
        )
        assert result.failure_class is None
        assert outage["failed"] == 3
        assert observed == ["running", "awaiting_approval", "idle", "completed"]
    finally:
        await harness.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_successor_restores_running_journal_before_predecessor_cancel(
    monkeypatch, tmp_path
):
    """Reproduce the heartbeat-timeout overlap through the actual streaming driver."""
    from datetime import UTC, datetime, timedelta

    from moonmind.omnigent import activity_ownership, execute

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(execute, "_await_marked_turn_terminal", _settle_completed)
    monkeypatch.setattr(execute, "_JOURNAL_FLUSH_MAX_EVENTS", 1)
    old_indexed = asyncio.Event()
    new_claimed = asyncio.Event()
    old_stopped = asyncio.Event()
    provider_calls = []
    attachments = 0
    base = _streamed_turn_client([])

    class Provider(base):
        async def post_event(self, session_id, payload):
            provider_calls.append("post")
            return await super().post_event(session_id, payload)

        async def stream_events(self, session_id):
            nonlocal attachments
            attachments += 1
            if attachments == 1:
                yield _delta_frames(0, 1)[0]
                await new_claimed.wait()
                # The server still sends events to the timed-out delivery.
                yield _delta_frames(1, 2)[0]
                await asyncio.Event().wait()
            else:
                await old_stopped.wait()
                yield _delta_frames(2, 3)[0]
                yield {"type": "session.status", "status": "idle"}

        async def interrupt(self, session_id):
            provider_calls.append("interrupt")
            return {}

        async def stop_session(self, session_id):
            provider_calls.append("stop")
            return {}

    monkeypatch.setattr(execute, "OmnigentHttpClient", Provider)
    timestamp = datetime.now(UTC)
    info = SimpleNamespace(
        namespace="default",
        workflow_id="workflow",
        workflow_run_id="run",
        activity_id="7",
        attempt=1,
        current_attempt_scheduled_time=timestamp,
    )
    monkeypatch.setattr(
        activity_ownership,
        "activity",
        SimpleNamespace(
            in_activity=lambda: True,
            info=lambda: info,
            cancellation_details=lambda: None,
        ),
    )
    harness = await _durable_journal_harness(monkeypatch, tmp_path)
    index = harness.store.append_events
    claim = harness.store.claim_journal_delivery

    async def record_index(*args, **kwargs):
        result = await index(*args, **kwargs)
        if activity_ownership.journal_delivery_identity()["activityId"] == "7":
            old_indexed.set()
        return result

    async def record_claim(*args, **kwargs):
        row = await claim(*args, **kwargs)
        if activity_ownership.journal_delivery_identity()["activityId"] == "12":
            new_claimed.set()
        return row

    monkeypatch.setattr(harness.store, "append_events", record_index)
    monkeypatch.setattr(harness.store, "claim_journal_delivery", record_claim)
    request = _stream_request("overlap")

    async def run():
        return await run_omnigent_execution(
            request, artifact_gateway=harness.gateway, run_store=harness.store
        )

    old = successor = None
    try:
        with activity_ownership.journal_delivery_scope():
            old = asyncio.create_task(run())
        await asyncio.wait_for(old_indexed.wait(), timeout=10)
        info = SimpleNamespace(
            namespace="default",
            workflow_id="workflow",
            workflow_run_id="run",
            activity_id="12",
            attempt=1,
            current_attempt_scheduled_time=timestamp + timedelta(seconds=120),
        )
        with activity_ownership.journal_delivery_scope():
            successor = asyncio.create_task(run())
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(old, timeout=10)
        old_stopped.set()
        result = await asyncio.wait_for(successor, timeout=10)
        assert result.failure_class is None
        assert provider_calls == ["post"]
        row = await harness.store.get_existing("idem-overlap")
        assert row.status == "completed"
        final = await harness.gateway.read_text(row.normalized_events_ref)
        events = [json.loads(line) for line in final.splitlines()]
        assert sum(event["type"] == "stream.resume_gap" for event in events) == 1
        assert [
            event["textPreview"]
            for event in events
            if event["type"] == "response.output_text.delta"
        ] == ["token-0", "token-2"]
        assert await _index_rows_without_evidence(harness, row.bridge_session_id) == []
    finally:
        for task in (old, successor):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await harness.engine.dispose()


@pytest.mark.asyncio
async def test_journal_retry_preserves_committed_flush_boundary(monkeypatch, tmp_path):
    """A lost acknowledgement cannot concatenate a new event onto a committed batch."""
    from moonmind.omnigent import execute

    harness = await _durable_journal_harness(monkeypatch, tmp_path)
    request = _stream_request("lost-ack")
    row = await harness.store.get_or_create(
        request=request,
        endpoint_ref="test",
        agent_id=None,
        agent_name=None,
        target_metadata={},
    )
    journal = execute._ActiveJournal(
        artifact_gateway=harness.gateway,
        request=request,
        run_store=harness.store,
        bridge_session_id=row.bridge_session_id,
    )
    stage = harness.store.stage_journal_batch
    failed = False

    async def lose_ack(*args, **kwargs):
        nonlocal failed
        await stage(*args, **kwargs)
        if not failed:
            failed = True
            raise ConnectionError("commit acknowledgement lost")

    def append(index):
        raw = {"type": "session.terminal.activity", "event_id": f"paint-{index}"}
        journal.append_raw(raw, 10)
        journal.append(
            execute.build_omnigent_bridge_event(
                payload=raw,
                sequence=index + 1,
                request=request,
                omnigent_session_id="host",
                bridge_session_id=row.bridge_session_id,
            ).event
        )

    monkeypatch.setattr(harness.store, "stage_journal_batch", lose_ack)
    try:
        append(0)
        with pytest.raises(ConnectionError, match="acknowledgement lost"):
            await journal.flush()
        append(1)
        await journal.flush()
        batches = await harness.store.read_journal_batches(row.bridge_session_id)
        assert [batch.start for batch in batches] == [0, 1]
        assert [batch.count for batch in batches] == [1, 1]
        assert len(await harness.store.list_events(row.bridge_session_id)) == 2
        assert journal.pending == 0
        await journal.flush(wait_for_storage=True)
        assert await harness.store.read_journal_batches(row.bridge_session_id) == []
    finally:
        await journal.close()
        await harness.engine.dispose()


@pytest.mark.asyncio
async def test_normalized_upload_retry_reuses_committed_raw_bytes(
    monkeypatch, tmp_path
):
    from moonmind.omnigent import execute
    from moonmind.workflows.temporal.artifacts import TemporalArtifactStorageFullError

    harness = await _durable_journal_harness(monkeypatch, tmp_path)
    monkeypatch.setattr(execute, "_JOURNAL_STORAGE_RETRY_DELAYS_SECONDS", (0.0,))
    monkeypatch.setattr(execute, "_JOURNAL_CHUNK_MAX_EVENTS", 1)
    request = _stream_request("partial")
    row = await harness.store.get_or_create(
        request=request,
        endpoint_ref="test",
        agent_id=None,
        agent_name=None,
        target_metadata={},
    )
    write = harness.gateway.write_text
    failed = False

    async def fail_second_upload(**kwargs):
        nonlocal failed
        if not failed and ".normalized." in kwargs["name"]:
            failed = True
            raise TemporalArtifactStorageFullError(
                "art_journal", operation="write_complete"
            )
        return await write(**kwargs)

    monkeypatch.setattr(harness.gateway, "write_text", fail_second_upload)
    journal = execute._ActiveJournal(
        artifact_gateway=harness.gateway,
        request=request,
        run_store=harness.store,
        bridge_session_id=row.bridge_session_id,
    )
    try:
        for i in range(2):
            raw = {"type": "session.terminal.activity", "event_id": f"paint-{i}"}
            journal.append_raw(raw, 0)
            journal.append(
                execute.build_omnigent_bridge_event(
                    payload=raw,
                    sequence=i + 1,
                    request=request,
                    omnigent_session_id="host",
                    bridge_session_id=row.bridge_session_id,
                ).event
            )
            await journal.flush()
            assert (
                await _index_rows_without_evidence(harness, row.bridge_session_id) == []
            )
        await journal.flush(wait_for_storage=True)
        assert failed and harness.gateway.active_writes == [1, 1, 1, 1]
        assert await harness.store.read_journal_batches(row.bridge_session_id) == []
    finally:
        await harness.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(120)
async def test_live_turn_rides_out_a_full_artifact_store(monkeypatch, tmp_path) -> None:
    """Replays mm:c6eeb5e8-...T13:00:00Z: a full disk must not end a live turn.

    A journal flush failed while Codex was still working; the error escaped
    the stream loop and discarded 75 minutes of progress. The turn keeps
    running and indexing while committed batches await upload.
    """

    monkeypatch.setattr("moonmind.omnigent.execute._JOURNAL_CHUNK_MAX_EVENTS", 8)
    monkeypatch.setattr(
        "moonmind.omnigent.execute._JOURNAL_FLUSH_MAX_EVENTS", 4, raising=False
    )
    monkeypatch.setattr(
        "moonmind.omnigent.execute._JOURNAL_STORAGE_RETRY_DELAYS_SECONDS",
        (0.0,),
        raising=False,
    )
    frames = _delta_frames(0, 40) + [{"type": "session.status", "status": "idle"}]
    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(
        "moonmind.omnigent.execute.OmnigentHttpClient",
        _streamed_turn_client([frames]),
    )
    monkeypatch.setattr(
        "moonmind.omnigent.execute._await_marked_turn_terminal", _settle_completed
    )
    harness = await _durable_journal_harness(monkeypatch, tmp_path)
    outage = _full_disk_journal_writes(monkeypatch, harness.gateway, failures=12)
    try:
        result = await run_omnigent_execution(
            _stream_request("full-disk"),
            artifact_gateway=harness.gateway,
            run_store=harness.store,
        )
        row = await harness.store.get_existing("idem-full-disk")
        missing_evidence = await _index_rows_without_evidence(
            harness, row.bridge_session_id
        )
        final = await harness.gateway.read_text(row.normalized_events_ref)
    finally:
        await harness.engine.dispose()

    assert outage["remaining"] == 0
    assert result.failure_class is None
    assert result.metadata["normalizedStatus"] == "completed"
    assert row.status == "completed"
    assert missing_evidence == []
    deltas = [
        event["textPreview"]
        for event in map(json.loads, final.splitlines())
        if event["type"] == "response.output_text.delta"
    ]
    assert deltas == [f"token-{index}" for index in range(40)]


@pytest.mark.asyncio
@pytest.mark.timeout(120)
async def test_storage_outage_past_its_window_ends_the_bridge_session(
    monkeypatch, tmp_path
) -> None:
    """A failed attempt never leaves its bridge session reported ``active``."""

    from moonmind.workflows.temporal.artifacts import TemporalArtifactUnavailableError

    monkeypatch.setattr("moonmind.omnigent.execute._JOURNAL_CHUNK_MAX_EVENTS", 8)
    monkeypatch.setattr(
        "moonmind.omnigent.execute._JOURNAL_STORAGE_RETRY_DELAYS_SECONDS",
        (0.0,),
        raising=False,
    )
    monkeypatch.setattr(
        "moonmind.omnigent.execute._JOURNAL_STORAGE_OUTAGE_WINDOW_SECONDS",
        0.0,
        raising=False,
    )
    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(
        "moonmind.omnigent.execute.OmnigentHttpClient",
        _streamed_turn_client([_delta_frames(0, 10)]),
    )
    harness = await _durable_journal_harness(monkeypatch, tmp_path)
    _full_disk_journal_writes(monkeypatch, harness.gateway, failures=None)
    try:
        with pytest.raises(TemporalArtifactUnavailableError) as raised:
            await run_omnigent_execution(
                _stream_request("disk-stays-full"),
                artifact_gateway=harness.gateway,
                run_store=harness.store,
            )
        row = await harness.store.get_existing("idem-disk-stays-full")
    finally:
        await harness.engine.dispose()

    assert raised.value.code == "artifact_storage_full"
    assert row.status == "failed"


def _full_disk_final_snapshot_writes(monkeypatch, gateway, *, failures: int | None):
    """Fail the finished turn's terminal evidence the way a full MinIO does."""

    from moonmind.workflows.temporal.artifacts import TemporalArtifactStorageFullError

    outage = {"remaining": failures, "failed": 0}
    write_json = gateway.write_json

    async def full_disk(*, request, name, payload, link_type, **kwargs):
        if name == "output.omnigent.snapshot.final.json" and (
            outage["remaining"] is None or outage["remaining"] > 0
        ):
            if outage["remaining"] is not None:
                outage["remaining"] -= 1
            outage["failed"] += 1
            raise TemporalArtifactStorageFullError(
                "art_final", operation="write_complete"
            )
        return await write_json(
            request=request, name=name, payload=payload, link_type=link_type, **kwargs
        )

    monkeypatch.setattr(gateway, "write_json", full_disk)
    return outage


async def _completed_turn_with_full_evidence_store(monkeypatch, tmp_path, *, failures):
    frames = _delta_frames(0, 3) + [{"type": "session.status", "status": "idle"}]
    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(
        "moonmind.omnigent.execute.OmnigentHttpClient",
        _streamed_turn_client([frames]),
    )
    monkeypatch.setattr(
        "moonmind.omnigent.execute._await_marked_turn_terminal", _settle_completed
    )
    harness = await _durable_journal_harness(monkeypatch, tmp_path)
    outage = _full_disk_final_snapshot_writes(
        monkeypatch, harness.gateway, failures=failures
    )
    try:
        result = await run_omnigent_execution(
            _stream_request("full-evidence"),
            artifact_gateway=harness.gateway,
            run_store=harness.store,
        )
        row = await harness.store.get_existing("idem-full-evidence")
    finally:
        await harness.engine.dispose()
    return outage, result, row


@pytest.mark.asyncio
@pytest.mark.timeout(120)
async def test_finished_turn_evidence_waits_out_a_full_artifact_store(
    monkeypatch, tmp_path
) -> None:
    """A full disk while storing a finished turn's evidence never repeats it.

    The turn's receipt is recorded only after this evidence, so giving up here
    would license a successor Step Execution that bills the same work again.
    """

    monkeypatch.setattr(
        "moonmind.omnigent.execute._JOURNAL_STORAGE_RETRY_DELAYS_SECONDS",
        (0.0,),
        raising=False,
    )
    outage, result, row = await _completed_turn_with_full_evidence_store(
        monkeypatch, tmp_path, failures=3
    )

    assert outage["failed"] == 3
    assert result.failure_class is None
    assert result.metadata["normalizedStatus"] == "completed"
    assert row.status == "completed"


@pytest.mark.asyncio
@pytest.mark.timeout(120)
async def test_finished_turn_evidence_past_the_window_stops_without_a_retry(
    monkeypatch, tmp_path
) -> None:
    """A store that stays full ends the finished turn instead of restarting it."""

    monkeypatch.setattr(
        "moonmind.omnigent.execute._JOURNAL_STORAGE_OUTAGE_WINDOW_SECONDS",
        0.0,
        raising=False,
    )
    _outage, result, row = await _completed_turn_with_full_evidence_store(
        monkeypatch, tmp_path, failures=None
    )

    assert result.provider_error_code == "OMNIGENT_ARTIFACT_STORAGE_UNAVAILABLE"
    assert result.retry_recommendation == "do_not_retry"
    assert result.retry_disposition == "no_retry"
    assert "disk full" in result.summary
    assert row.status == "failed"


@pytest.mark.asyncio
@pytest.mark.timeout(120)
async def test_journal_backlog_from_an_outage_is_indexed_in_bounded_batches() -> None:
    """Indexing proceeds during an outage and recovered uploads stay bounded.

    asyncpg accepts 32,767 query arguments and the bridge store binds one per
    event (plus the session) to deduplicate them, so the backlog a recovered
    store receives must not arrive as a single append.
    """

    from moonmind.omnigent.execute import _ActiveJournal
    from moonmind.workflows.temporal.artifacts import TemporalArtifactStorageFullError

    max_query_arguments = 32_767
    storage = {"full": True}
    indexed: list[dict] = []
    uploaded = []

    class Gateway:
        async def write_text(self, *, name, **_kwargs):
            if storage["full"]:
                raise TemporalArtifactStorageFullError(
                    "art_journal", operation="write_complete"
                )
            if ".normalized." in name:
                uploaded.append(_kwargs["payload"].count("\n"))
            return f"art_{name}"

    class Store(StagedBatches):
        async def attach_active_journal_refs(self, *_args, batches, **_kwargs):
            del self.batches[: len(batches)]

        async def append_events(self, _bridge_session_id, events):
            if len(events) + 1 > max_query_arguments:
                raise RuntimeError(
                    "the number of query arguments cannot exceed 32767"
                )
            indexed.extend(events)

    journal = _ActiveJournal(
        artifact_gateway=Gateway(),
        request=None,
        run_store=Store(),
        bridge_session_id="brs_backlog",
    )
    for index in range(max_query_arguments):
        journal.append_raw({"type": "delta", "index": index}, 0)
        journal.append({"type": "delta", "sequence": index})
        if journal.pending == 32:
            await journal.flush()
    await journal.flush()
    assert journal.pending == 0
    assert len(indexed) == max_query_arguments
    assert uploaded == []

    storage["full"] = False
    await journal.flush(wait_for_storage=True)

    assert journal.pending == 0
    assert sum(uploaded) == max_query_arguments
    assert max(uploaded) <= 256
    assert [event["sequence"] for event in indexed] == list(
        range(max_query_arguments)
    )


@pytest.mark.asyncio
@pytest.mark.timeout(120)
@pytest.mark.parametrize("compact_before_retry", [False, True])
@pytest.mark.parametrize("crash_at", ["staged", "sealed", "sealed_unindexed"])
async def test_retry_restores_every_committed_journal_chunk(
    monkeypatch, tmp_path, compact_before_retry, crash_at
) -> None:
    """A crash after any journal commit loses no evidence.

    The batch may be staged but not indexed, or sealed into a chunk. Releases
    that indexed a chunk after sealing it could also leave it unindexed.

    The retry rebuilds the complete history from every committed chunk,
    reconciles the unindexed tail, and continues the same journal.
    """

    from sqlalchemy import delete

    from api_service.db.models import OmnigentBridgeSessionEvent

    class WorkerCrash(BaseException):
        pass

    monkeypatch.setattr(
        "moonmind.omnigent.execute._JOURNAL_CHUNK_MAX_EVENTS", 8, raising=False
    )
    monkeypatch.setattr(
        "moonmind.omnigent.execute._JOURNAL_FLUSH_MAX_EVENTS", 4, raising=False
    )
    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(
        "moonmind.omnigent.execute.OmnigentHttpClient",
        _streamed_turn_client(
            [
                _delta_frames(0, 30),
                _delta_frames(30, 50) + [{"type": "session.status", "status": "idle"}],
            ]
        ),
    )
    monkeypatch.setattr(
        "moonmind.omnigent.execute._await_marked_turn_terminal", _settle_completed
    )
    harness = await _durable_journal_harness(monkeypatch, tmp_path)
    store = harness.store
    append_events = store.append_events
    attach = store.attach_active_journal_refs
    committed = {"indexed": 0, "chunks": 0}

    async def crash_before_index(bridge_session_id, events):
        committed["indexed"] += sum(
            event.get("type") == "response.output_text.delta" for event in events
        )
        if committed["indexed"] > 16:
            raise WorkerCrash()
        return await append_events(bridge_session_id, events)

    async def crash_after_seal(*args, **kwargs):
        await attach(*args, **kwargs)
        committed["chunks"] += 1
        if committed["chunks"] == 2:
            raise WorkerCrash()

    request = _stream_request("retry")
    try:
        if crash_at == "staged":
            monkeypatch.setattr(store, "append_events", crash_before_index)
        else:
            monkeypatch.setattr(store, "attach_active_journal_refs", crash_after_seal)
        with pytest.raises(WorkerCrash):
            await run_omnigent_execution(
                request, artifact_gateway=harness.gateway, run_store=store
            )
        monkeypatch.setattr(store, "append_events", append_events)
        monkeypatch.setattr(store, "attach_active_journal_refs", attach)
        before = await store.get_existing("idem-retry")
        if crash_at == "staged":
            assert JOURNAL_TAIL_KEY in before.metadata_
        if crash_at == "sealed_unindexed":
            async with harness.sessions() as session:
                unindexed = await session.execute(
                    delete(OmnigentBridgeSessionEvent).where(
                        OmnigentBridgeSessionEvent.artifact_ref
                        == before.normalized_events_ref
                    )
                )
                assert unindexed.rowcount == 8
                await session.commit()
        assert (
            await _index_rows_without_evidence(harness, before.bridge_session_id) == []
        )
        if compact_before_retry:
            receipt = await store.compact_active_journals()
            assert receipt["compacted"] == 1
            assert await store.read_journal_batches(before.bridge_session_id) == []
            assert (
                await _index_rows_without_evidence(harness, before.bridge_session_id)
                == []
            )
        durable_row = await store.get_existing("idem-retry")
        _, restored = await restored_events(
            artifact_gateway=harness.gateway,
            durable_row=durable_row,
            batches=await store.read_journal_batches(durable_row.bridge_session_id),
        )
        result = await run_omnigent_execution(
            request, artifact_gateway=harness.gateway, run_store=store
        )
        row = await store.get_existing("idem-retry")
        missing_evidence = await _index_rows_without_evidence(
            harness, row.bridge_session_id
        )
        final = await harness.gateway.read_text(row.normalized_events_ref)
        indexed = await store.list_events(row.bridge_session_id)
    finally:
        await harness.engine.dispose()

    restored_deltas = [
        event["textPreview"]
        for event in restored
        if event["type"] == "response.output_text.delta"
    ]
    # The failed append leaves the entire delivered batch durable.
    assert len(restored_deltas) >= (20 if crash_at == "staged" else 16)
    assert restored_deltas == [
        f"token-{index}" for index in range(len(restored_deltas))
    ]
    assert result.metadata["normalizedStatus"] == "completed"
    assert missing_evidence == []
    final_deltas = [
        event["textPreview"]
        for event in map(json.loads, final.splitlines())
        if event["type"] == "response.output_text.delta"
    ]
    assert final_deltas == restored_deltas + [
        f"token-{index}" for index in range(30, 50)
    ]
    assert sorted(
        event.text_preview
        for event in indexed
        if event.event_type == "response.output_text.delta"
    ) == sorted(final_deltas)


@pytest.mark.asyncio
@pytest.mark.timeout(120)
@pytest.mark.parametrize("capture, kept", [({}, 7), ({"retentionDays": 3}, 3)])
@pytest.mark.parametrize("crash_at", ["uninterrupted", "staged", "sealed"])
async def test_every_journal_copy_expires_with_the_chosen_period(
    monkeypatch, tmp_path, crash_at, capture, kept
) -> None:
    """Live chunks and deployment copies hold the same events as the final journal."""

    from sqlalchemy import select

    from api_service.db.models import TemporalArtifact

    class WorkerCrash(BaseException):
        pass

    monkeypatch.setattr("moonmind.omnigent.execute._JOURNAL_CHUNK_MAX_EVENTS", 8)
    monkeypatch.setattr("moonmind.omnigent.execute._JOURNAL_FLUSH_MAX_EVENTS", 4)
    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    idle = [{"type": "session.status", "status": "idle"}]
    streams = [_delta_frames(0, 30) + idle]
    if crash_at != "uninterrupted":
        streams = [_delta_frames(0, 30), _delta_frames(30, 50) + idle]
    monkeypatch.setattr(
        "moonmind.omnigent.execute.OmnigentHttpClient", _streamed_turn_client(streams)
    )
    monkeypatch.setattr(
        "moonmind.omnigent.execute._await_marked_turn_terminal", _settle_completed
    )
    harness = await _durable_journal_harness(monkeypatch, tmp_path)
    store = harness.store
    request = _stream_request("retention").model_copy(
        update={
            "step_execution": AgentRuntimeStepExecutionLaunch(
                workflowId="mm:w1",
                runId="run-1",
                logicalStepId="implement",
                executionOrdinal=1,
                stepExecutionId="mm:w1:run-1:implement:execution:1",
                runtimeContextPolicy="fresh_agent_run",
            )
        }
    )
    request.parameters["omnigent"]["capture"] = capture
    attach = store.attach_active_journal_refs

    async def crash(*_args, **_kwargs):
        raise WorkerCrash()

    async def seal_then_crash(*args, **kwargs):
        await attach(*args, **kwargs)
        raise WorkerCrash()

    async def run():
        return await run_omnigent_execution(
            request, artifact_gateway=harness.gateway, run_store=store
        )

    try:
        if crash_at != "uninterrupted":
            with monkeypatch.context() as crashing:
                if crash_at == "staged":
                    crashing.setattr(store, "append_events", crash)
                else:
                    crashing.setattr(
                        store, "attach_active_journal_refs", seal_then_crash
                    )
                with pytest.raises(WorkerCrash):
                    await run()
            before = await store.get_existing("idem-retention")
            assert (before.normalized_events_ref is None) == (crash_at == "staged")
            assert (await store.compact_active_journals())["compacted"] == 1
        result = await run()
        async with harness.sessions() as session:
            journals = [
                (
                    row.metadata_json["name"],
                    round((row.expires_at - row.created_at).total_seconds() / 86_400),
                )
                for row in await session.scalars(select(TemporalArtifact))
                if ".sse." in row.metadata_json["name"]
            ]
    finally:
        await harness.engine.dispose()

    assert result.metadata["normalizedStatus"] == "completed"
    assert any(_ACTIVE_JOURNAL_WRITE.match(name) for name, _ in journals)
    assert any(name.endswith("sse.normalized.jsonl") for name, _ in journals)
    assert [entry for entry in journals if entry[1] != kept] == []


@pytest.mark.asyncio
async def test_run_omnigent_execution_reports_httpx_transport_errors(
    monkeypatch,
) -> None:
    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            raise httpx.ConnectError("connection failed")

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "Do the task"},
                },
            },
        )
    )

    assert result.failure_class == "integration_error"
    assert result.provider_error_code == "omnigent_http_error"
    assert result.metadata["normalizedStatus"] == "failed"
    assert result.metadata["externalStateRef"].startswith("artifact://omnigent/")
    assert result.metadata["checkpointKind"] == "external_state_ref"
    assert "workspaceRootRef" not in result.metadata
    # No provider work exists yet, so a fresh step execution is safe.
    assert result.retry_recommendation == "retry_step_execution"


@pytest.mark.asyncio
async def test_run_omnigent_execution_http_status_does_not_request_fresh_retry(
    monkeypatch,
) -> None:
    """Non-2xx provider responses keep the existing non-retryable contract.

    Only status-less transport failures reconciled as never accepted
    recommend a fresh step execution; a typed HTTP status may carry
    auth/billing or post-work semantics that a fresh session would discard.
    """

    from moonmind.workflows.adapters.omnigent_client import OmnigentClientError

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            raise OmnigentClientError(
                "Omnigent HTTP 500",
                status_code=500,
                failure_class="integration_error",
            )

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "Do the task"},
                },
            },
        )
    )

    assert result.failure_class == "integration_error"
    assert result.provider_error_code == "500"
    assert result.retry_recommendation is None


def _post_timeout_client(*, with_marker: bool, marker: str) -> type:
    """Provider double where the first-message POST times out ambiguously.

    All instances share one ``post_attempted`` flag so the fresh reconcile
    client in the failure path observes the same server state as the attempt
    client. Before the POST, snapshots carry no marker; after the POST
    attempt, the reconcile snapshot carries the marker only when
    ``with_marker`` is true (server accepted) and omits it otherwise.
    """

    shared = {"post_attempted": False}

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "opencode-native-ui"}]}

        async def create_session(
            self, payload: dict[str, object]
        ) -> dict[str, object]:
            return {"id": "session-1"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            if not shared["post_attempted"]:
                return {
                    "status": "idle",
                    "items": [{"id": "prior-item", "type": "message"}],
                }
            if with_marker:
                return {
                    "status": "idle",
                    "items": [
                        {"id": "prior-item", "type": "message"},
                        {
                            "id": "marked-user",
                            "type": "message",
                            "data": {"text": marker},
                        },
                    ],
                }
            return {
                "status": "idle",
                "items": [{"id": "prior-item", "type": "message"}],
            }

        async def post_event(
            self, session_id: str, payload: dict[str, object]
        ) -> dict[str, object]:
            shared["post_attempted"] = True
            raise httpx.ReadTimeout(
                "read timed out",
                request=httpx.Request("POST", "https://omnigent.test"),
            )

        async def stream_events(self, session_id: str):  # type: ignore[misc]
            if False:
                yield {}
            await asyncio.Event().wait()

    return FakeClient


@pytest.mark.asyncio
async def test_post_timeout_without_remote_accept_recommends_fresh_retry(
    monkeypatch, tmp_path
) -> None:
    """A POST timeout the server never accepted is safe to retry fresh."""

    correlation_id = "corr-post-timeout-absent"
    idempotency_key = "idem-post-timeout-absent"
    marker = (
        "MoonMind-Omnigent-Run:\n"
        f"  correlationId: {correlation_id}\n"
        f"  idempotencyKey: {idempotency_key}"
    )

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(
        "moonmind.omnigent.execute.OmnigentHttpClient",
        _post_timeout_client(with_marker=False, marker=marker),
    )

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId=correlation_id,
            idempotencyKey=idempotency_key,
            parameters={
                "omnigent": {
                    "agent": {"agentName": "opencode-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "Do the task"},
                },
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
        run_store=_RecordingBridgeStore(),
    )

    assert result.failure_class == "integration_error"
    assert result.provider_error_code == "omnigent_http_error"
    assert result.retry_recommendation == "retry_step_execution"


@pytest.mark.asyncio
async def test_post_timeout_with_remote_accept_withholds_fresh_retry(
    monkeypatch, tmp_path
) -> None:
    """A POST timeout the server accepted must not duplicate work fresh.

    The remote marker proves the session began work; recommending a fresh
    session with a new idempotency key would abandon the authoritative
    workspace. Fail safe with no fresh retry so existing reattach/manual
    paths preserve authority.
    """

    correlation_id = "corr-post-timeout-present"
    idempotency_key = "idem-post-timeout-present"
    marker = (
        "MoonMind-Omnigent-Run:\n"
        f"  correlationId: {correlation_id}\n"
        f"  idempotencyKey: {idempotency_key}"
    )

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(
        "moonmind.omnigent.execute.OmnigentHttpClient",
        _post_timeout_client(with_marker=True, marker=marker),
    )

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId=correlation_id,
            idempotencyKey=idempotency_key,
            parameters={
                "omnigent": {
                    "agent": {"agentName": "opencode-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "Do the task"},
                },
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
        run_store=_RecordingBridgeStore(),
    )

    assert result.failure_class == "integration_error"
    assert result.provider_error_code == "omnigent_http_error"
    assert result.retry_recommendation is None


@pytest.mark.asyncio
@pytest.mark.parametrize("model_location", ["session", "execution"])
async def test_run_omnigent_execution_uses_nested_session_parameters(
    monkeypatch,
    model_location,
) -> None:
    captured_session_payloads: list[dict[str, object]] = []

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            raise AssertionError("agentId should avoid list_agents lookup")

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            captured_session_payloads.append(payload)
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            return {}

        async def stream_events(self, session_id: str):
            yield {"type": "response.completed"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            return {
                "status": "completed",
                "summary": "done",
                "hostType": "external",
                "workspace": "/workspace/repo",
            }

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    model_parameters = {"modelOverride": "gpt-6.1-sol", "reasoningEffort": "max"}
    execution_parameters = {}
    if model_location == "execution":
        execution_parameters = {"model": "gpt-6.1-sol", "effort": "max"}
        model_parameters = {}
    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                **execution_parameters,
                "omnigent": {
                    "agent": {"agentId": "agent-1"},
                    "session": {
                        "hostType": "external",
                        "hostId": "host-1",
                        "workspace": "/workspace/repo",
                        **model_parameters,
                    },
                },
            },
        )
    )

    assert captured_session_payloads == [
        {
            "agent_id": "agent-1",
            "title": "MoonMind Agent Task",
            "idempotency_key": "idem-1",
            "labels": {
                "moonmind.correlation_id": "corr-1",
                "moonmind.idempotency_key": "idem-1",
                "moonmind.issue": "MM-1059",
            },
            "host_type": "external",
            "workspace": "/workspace/repo",
            "host_id": "host-1",
            "model_override": "gpt-6.1-sol",
            "reasoning_effort": "max",
            "terminal_launch_args": [],
        }
    ]
    assert result.metadata["hostType"] == "external"
    assert result.metadata["workspace"] == "/workspace/repo"


@pytest.mark.asyncio
async def test_run_omnigent_execution_derives_managed_workspace_from_workspace_spec(
    monkeypatch,
) -> None:
    captured_session_payloads: list[dict[str, object]] = []

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            raise AssertionError("agentId should avoid list_agents lookup")

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            captured_session_payloads.append(payload)
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            return {}

        async def stream_events(self, session_id: str):
            yield {"type": "response.completed"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            return {"status": "completed", "summary": "done"}

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            workspaceSpec={
                "repository": "https://github.com/org/repo",
                "branch": "feature-branch",
            },
            parameters={
                "omnigent": {
                    "agent": {"agentId": "agent-1"},
                    "session": {"hostType": "managed"},
                },
            },
        )
    )

    assert result.failure_class is None
    assert captured_session_payloads[0]["workspace"] == (
        "https://github.com/org/repo#feature-branch"
    )


@pytest.mark.asyncio
async def test_run_omnigent_execution_preserves_session_after_transport_error(
    monkeypatch,
    tmp_path,
) -> None:
    calls: list[tuple[str, object]] = []

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            calls.append(("create_session", payload))
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            raise httpx.ConnectError("provider write failed")

        async def stream_events(self, session_id: str):
            if False:
                yield {}

        async def delete_session(
            self,
            session_id: str,
            *,
            delete_branch: bool = False,
        ) -> dict[str, object]:
            calls.append(
                (
                    "delete_session",
                    {"session_id": session_id, "delete_branch": delete_branch},
                )
            )
            return {}

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)
    artifact_gateway = LocalOmnigentArtifactGateway(root=tmp_path)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "Do the task"},
                },
            },
        ),
        artifact_gateway=artifact_gateway,
    )

    assert result.failure_class == "integration_error"
    assert result.diagnostics_ref.startswith("artifact://omnigent/")
    assert result.metadata["externalStateRef"].startswith("artifact://omnigent/")
    external_state = json.loads(
        await artifact_gateway.read_text(result.metadata["externalStateRef"])
    )
    assert external_state["retry"]["sessionResolution"] == "created"
    assert external_state["retry"]["firstMessageOutcome"] == "pending"
    assert external_state["firstMessage"]["digest"]
    assert external_state["firstMessage"]["idempotencyMarkerPresent"] is True
    assert external_state["artifactRefs"]["diagnosticsRef"] == result.diagnostics_ref
    assert all(call[0] != "delete_session" for call in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("revoked", "durable"),
    [(False, True), (True, True), (False, False)],
    ids=["durable", "revoked", "no_durable_store"],
)
async def test_run_omnigent_execution_harvests_before_delete_on_cancellation(
    monkeypatch,
    tmp_path,
    revoked,
    durable,
) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    from api_service.db.models import Base
    from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore

    calls: list[tuple[str, object]] = []
    httpx_clients: list[object] = []
    cleanup_harvest_client_ids: list[int] = []

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            self.httpx_client = kwargs["client"]
            httpx_clients.append(self.httpx_client)

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            calls.append(("create_session", payload))
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            calls.append(("post_event", payload))
            return {}

        async def stream_events(self, session_id: str):
            if False:
                yield {}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            calls.append(("get_session", session_id))
            return {"id": session_id, "status": "running", "items": []}

        async def interrupt(self, session_id: str) -> dict[str, object]:
            calls.append(("interrupt", session_id))
            return {}

        async def stop_session(self, session_id: str) -> dict[str, object]:
            calls.append(("stop_session", session_id))
            return {}

        async def list_session_child_sessions(
            self, session_id: str, **_kwargs: object
        ) -> dict[str, object]:
            return {"data": [], "has_more": False}

        async def list_sessions(self, **_kwargs: object) -> dict[str, object]:
            return {"data": [], "has_more": False}

        async def list_changed_files(
            self, session_id: str, **_: object
        ) -> dict[str, object]:
            calls.append(("list_changed_files", session_id))
            cleanup_harvest_client_ids.append(id(self.httpx_client))
            return {"items": [{"path": "src/app.py"}]}

        async def list_workspace_files(
            self, session_id: str, **_: object
        ) -> dict[str, object]:
            calls.append(("list_workspace_files", session_id))
            return {"items": [{"path": "src/app.py", "type": "file"}]}

        async def get_workspace_file(
            self, session_id: str, path: str, **_: object
        ) -> bytes:
            calls.append(("get_workspace_file", path))
            return b"print('cancelled')\n"

        async def get_workspace_diff(
            self, session_id: str, path: str, **_: object
        ) -> bytes:
            calls.append(("get_workspace_diff", path))
            return b"diff --git a/src/app.py b/src/app.py\n"

        async def list_session_files(
            self, session_id: str, **_: object
        ) -> dict[str, object]:
            calls.append(("list_session_files", session_id))
            return {"items": []}

        async def delete_session(
            self,
            session_id: str,
            *,
            delete_branch: bool = False,
        ) -> dict[str, object]:
            calls.append(("delete_session", session_id))
            return {}

    async def cancel_immediately(_delay: float) -> None:
        raise asyncio.CancelledError()

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.activity_ownership.delivery_was_revoked", lambda: revoked)
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)
    monkeypatch.setattr("moonmind.omnigent.execute.asyncio.sleep", cancel_immediately)
    monkeypatch.setattr(
        "moonmind.omnigent.execute._heartbeat_state",
        lambda: {"omnigentSessionId": "session-1"},
    )

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/bridge.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    store = OmnigentBridgeSessionStore(
        sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    )

    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="corr-1",
        idempotencyKey="idem-1",
        parameters={
            "omnigent": {
                "endpointRef": "omnigent:endpoint:retry",
                "agent": {"agentName": "codex-native-ui"},
                "session": {"allowEmptyWorkspace": True},
                "prompt": {"text": "Do the task"},
                "capture": {"deleteOmnigentSessionAfterHarvest": True},
            },
        },
    )
    # The earlier delivery that left this heartbeat had bound its session.
    await store.get_or_create(
        request=request,
        endpoint_ref="omnigent:endpoint:retry",
        agent_id="agent-1",
        agent_name="codex-native-ui",
        target_metadata={},
    )
    await store.attach_session("idem-1", "session-1")

    with pytest.raises(asyncio.CancelledError):
        await run_omnigent_execution(
            request,
            artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
            run_store=(
                _RecordingBridgeStore() if revoked else store if durable else None
            ),
        )
    await engine.dispose()

    if revoked:
        assert not any(name in {"interrupt", "stop_session", "delete_session", "list_changed_files"} for name, _ in calls)
        assert len(httpx_clients) == 1
        return
    assert ("interrupt", "session-1") in calls
    assert ("stop_session", "session-1") in calls
    assert ("list_changed_files", "session-1") in calls
    # Without a durable store there is nowhere to commit proof of the save.
    assert (("delete_session", "session-1") in calls) is durable
    assert len(httpx_clients) == 2
    assert cleanup_harvest_client_ids == [id(httpx_clients[1])]
    if durable:
        assert calls.index(("list_changed_files", "session-1")) < calls.index(
            ("delete_session", "session-1")
        )
    manifest_path = _captured_path(tmp_path, "output.omnigent.capture_manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schemaVersion"] == "moonmind.omnigent.capture_manifest.v1"
    assert manifest["terminalStatus"] == "canceled"
    assert manifest["patchUnavailable"] is False
    assert manifest["evidenceCompleteness"]["status"] == "complete"
    assert manifest["capturePolicy"]["limits"]["maxListEntries"] == 100
    assert manifest["capturePolicy"]["limits"]["maxContentBytes"] == 10 * 1024 * 1024
    assert manifest["capturePolicy"]["limits"]["maxPreviewBytes"] == 256 * 1024
    assert manifest["capturePolicy"]["binaryHandling"].startswith("metadata_")
    assert manifest["capturePolicy"]["timeoutSeconds"] == 30
    assert manifest["capturePolicy"]["retry"] == {"maxAttempts": 3}
    assert [group["groupKey"] for group in manifest["resourceGroups"]] == [
        "changed_files",
        "diffs",
        "workspace_files",
        "session_files",
        "snapshots",
        "logs_and_journals",
        "diagnostics",
        "manifests",
    ]
    external_state_path = _captured_path(
        tmp_path, "checkpoint.omnigent.external_state.json"
    )
    external_state = json.loads(external_state_path.read_text(encoding="utf-8"))
    assert external_state["endpointRef"] == "omnigent:endpoint:retry"
    assert external_state["retry"]["sessionResolution"] == "attached"
    assert external_state["retry"]["attached"] is True
    assert external_state["retry"]["attachSource"] == (
        "bridge_session_store" if durable else "activity_heartbeat"
    )
    assert external_state["retry"]["firstMessageOutcome"] == "pending"
    assert external_state["firstMessage"]["idempotencyMarkerPresent"] is True
    assert external_state["firstMessage"]["posted"] is False


@pytest.mark.asyncio
async def test_run_omnigent_execution_dereferences_instruction_ref_when_prompt_text_is_absent(
    monkeypatch,
) -> None:
    posted_events: list[dict[str, Any]] = []

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            assert session_id == "session-1"
            posted_events.append(payload)
            return {}

        async def stream_events(self, session_id: str):
            assert session_id == "session-1"
            yield {"type": "response.completed"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            assert session_id == "session-1"
            return {"status": "completed", "summary": "done"}

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"instructionRef": "artifact://instruction"},
                },
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(
            readable_refs={"artifact://instruction": "Dereferenced instruction body"}
        ),
    )

    assert result.failure_class is None
    assert result.summary == "done"
    text = posted_events[0]["data"]["content"][0]["text"]
    assert "Dereferenced instruction body" in text
    assert "artifact://instruction" not in text


@pytest.mark.asyncio
async def test_run_omnigent_execution_preserves_inline_instruction_ref(
    monkeypatch,
) -> None:
    posted_events: list[dict[str, Any]] = []

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            posted_events.append(payload)
            return {}

        async def stream_events(self, session_id: str):
            yield {"type": "response.completed"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            return {"status": "completed", "summary": "done"}

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            instructionRef="Implement the requested change",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {},
                },
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(),
    )

    assert result.failure_class is None
    text = posted_events[0]["data"]["content"][0]["text"]
    assert "Implement the requested change" in text


@pytest.mark.asyncio
async def test_local_omnigent_artifact_gateway_rejects_traversal_refs(tmp_path) -> None:
    gateway = LocalOmnigentArtifactGateway(root=tmp_path)

    with pytest.raises(OmnigentArtifactError, match="escapes artifact root"):
        await gateway.read_text("artifact://omnigent/../../secret.txt")

    ref = await gateway.write_bytes(
        request=_request(),
        name="../session.log",
        payload=b"evidence",
        link_type="output.omnigent.session_file",
    )

    assert ref.startswith("artifact://omnigent/corr-1/")
    assert ref.endswith("/segment/session.log")
    assert await gateway.read_bytes(ref) == b"evidence"
    assert not (tmp_path.parent / "session.log").exists()


@pytest.mark.asyncio
async def test_local_omnigent_artifact_gateway_wraps_os_errors(
    tmp_path, monkeypatch
) -> None:
    # §17: a filesystem persistence failure (disk full, permission, missing
    # directory) must surface as OmnigentArtifactError so the required
    # artifact-persistence handler classifies it instead of letting a raw
    # OSError escape the activity.
    gateway = LocalOmnigentArtifactGateway(root=tmp_path)

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(Path, "write_bytes", _boom)

    with pytest.raises(OmnigentArtifactError):
        await gateway.write_bytes(
            request=_request(),
            name="output.omnigent.snapshot.final.json",
            payload=b"evidence",
            link_type="output.omnigent.snapshot",
        )


@pytest.mark.asyncio
async def test_run_omnigent_execution_raises_when_stream_ends_still_running(
    monkeypatch,
    tmp_path,
) -> None:
    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            return {"item_id": "marked-item"}

        async def stream_events(self, session_id: str):
            assert session_id == "session-1"
            if False:
                yield {}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            assert session_id == "session-1"
            return {"status": "running"}

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    with pytest.raises(OmnigentSessionStillRunningError):
        await run_omnigent_execution(
            AgentExecutionRequest(
                agentKind="external",
                agentId="omnigent",
                correlationId="corr-1",
                idempotencyKey="idem-1",
                parameters={
                    "omnigent": {
                        "agent": {"agentName": "codex-native-ui"},
                        "session": {"allowEmptyWorkspace": True},
                        "prompt": {"text": "Do the task"},
                    },
                },
            ),
            artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "continuation_option",
    [
        {},
        {"allow_same_session_continuation": False},
        {"allow_same_session_continuation": True},
    ],
)
async def test_stream_end_polls_unfinished_current_turn_before_completion(
    monkeypatch,
    tmp_path,
    continuation_option,
) -> None:
    snapshots = [
        {
            "status": "idle",
            "active_response_id": None,
            "items": [{"id": "prior-item", "type": "function_call_output"}],
        },
        {
            "status": "completed",
            "active_response_id": None,
            "items": [
                {
                    "id": "current-call",
                    "type": "function_call",
                    "data": {"call_id": "current-call"},
                }
            ],
        },
    ]
    awaited: dict[str, object] = {}

    class FakeClient:
        def __init__(self, **_: object) -> None:
            self.snapshot_index = 0

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            return {"item_id": "marked-item"}

        async def stream_events(self, session_id: str):
            if False:
                yield {}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            snapshot = snapshots[min(self.snapshot_index, len(snapshots) - 1)]
            self.snapshot_index += 1
            return snapshot

    async def reject_unfinished_turn(**kwargs: object):
        awaited.update(kwargs)
        raise OmnigentSessionStillRunningError("unfinished current tool call")

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)
    monkeypatch.setattr(
        "moonmind.omnigent.execute._await_marked_turn_terminal",
        reject_unfinished_turn,
    )

    with pytest.raises(OmnigentSessionStillRunningError):
        await run_omnigent_execution(
            AgentExecutionRequest(
                agentKind="external",
                agentId="omnigent",
                correlationId="corr-1",
                idempotencyKey="idem-unfinished-current-turn",
                timeoutPolicy={
                    "timeout_seconds": 9000,
                    "max_timeout_seconds": 54000,
                    "progress_stall_seconds": 900,
                    "execution_budget_mode": "progress_aware",
                },
                parameters={
                    "omnigent": {
                        "agent": {"agentName": "codex-native-ui"},
                        "session": {"allowEmptyWorkspace": True},
                        "prompt": {"text": "Do the task"},
                    },
                },
            ),
            artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
            **continuation_option,
        )

    assert awaited["baseline_item_ids"] == frozenset({"prior-item"})
    assert awaited["terminal_status"] == "completed"
    assert awaited["timeout_seconds"] == 8400.0
    assert awaited["allow_same_session_continuation"] is continuation_option.get(
        "allow_same_session_continuation", False
    )


@pytest.mark.asyncio
async def test_run_omnigent_execution_reuses_heartbeat_session_on_retry(
    monkeypatch,
    tmp_path,
) -> None:
    calls: list[str] = []

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            calls.append("create_session")
            return {"id": "new-session"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            calls.append("post_event")
            return {}

        async def stream_events(self, session_id: str):
            assert session_id == "existing-session"
            yield {"type": "response.completed"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            return {"status": "completed", "summary": "reattached"}

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)
    monkeypatch.setattr(
        "moonmind.omnigent.execute._heartbeat_state",
        lambda: {
            "omnigentSessionId": "existing-session",
            "firstMessagePosted": True,
        },
    )

    artifact_gateway = LocalOmnigentArtifactGateway(root=tmp_path)
    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "continue"},
                },
            },
        ),
        artifact_gateway=artifact_gateway,
    )

    external_state = json.loads(
        await artifact_gateway.read_text(result.metadata["externalStateRef"])
    )
    assert result.summary == "reattached"
    assert calls == []
    assert external_state["firstMessage"]["state"] == "posted"
    assert "firstMessageResponseRef" not in external_state["artifactRefs"]


@pytest.mark.asyncio
async def test_run_omnigent_execution_reconciles_idle_snapshot_before_retry_stream(
    monkeypatch,
    tmp_path,
) -> None:
    awaited: dict[str, object] = {}
    terminal_snapshot = {
        "status": "idle",
        "active_response_id": None,
        "summary": "completed before retry attached",
        "items": [
            {
                "id": "current-call",
                "type": "function_call",
                "data": {"call_id": "current-call"},
            },
            {
                "id": "current-output",
                "type": "function_call_output",
                "data": {"call_id": "current-call"},
            },
            {
                "id": "current-assistant",
                "type": "message",
                "data": {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Done"}],
                },
            },
        ],
    }

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            raise AssertionError("retry must reuse the heartbeat session")

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            raise AssertionError("retry must not repost the first message")

        async def stream_events(self, session_id: str):
            raise AssertionError(
                "an already-terminal retry must not wait on a heartbeat-only stream"
            )
            if False:
                yield {}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            assert session_id == "existing-session"
            return terminal_snapshot

    async def capture_terminal_wait(**kwargs: object):
        awaited.update(kwargs)
        return "completed", terminal_snapshot

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)
    monkeypatch.setattr(
        "moonmind.omnigent.execute._heartbeat_state",
        lambda: {
            "omnigentSessionId": "existing-session",
            "firstMessagePosted": True,
            "preDispatchItemIds": ["prior-item"],
        },
    )
    monkeypatch.setattr(
        "moonmind.omnigent.execute._await_marked_turn_terminal",
        capture_terminal_wait,
    )

    artifact_gateway = LocalOmnigentArtifactGateway(root=tmp_path)
    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-missed-terminal-edge",
            idempotencyKey="idem-missed-terminal-edge",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "continue"},
                },
            },
        ),
        artifact_gateway=artifact_gateway,
    )

    external_state = json.loads(
        await artifact_gateway.read_text(result.metadata["externalStateRef"])
    )
    assert result.summary == "completed before retry attached"
    assert awaited["baseline_item_ids"] == frozenset({"prior-item"})
    assert external_state["terminalReconciliation"] == {
        "source": "reattached_inactive_snapshot",
        "status": "completed",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("heartbeat_type", "reconciliation_source"),
    [
        ("session.heartbeat", "session_heartbeat_snapshot"),
        ("response.heartbeat", "response_heartbeat_snapshot"),
    ],
)
async def test_run_omnigent_execution_reconciles_idle_snapshot_from_heartbeat(
    monkeypatch,
    tmp_path,
    heartbeat_type: str,
    reconciliation_source: str,
) -> None:
    awaited: dict[str, object] = {}
    terminal_snapshot = {
        "status": "idle",
        "active_response_id": None,
        "summary": "completed without terminal event",
        "items": [
            {
                "id": "current-call",
                "type": "function_call",
                "data": {"call_id": "current-call"},
            },
            {
                "id": "current-output",
                "type": "function_call_output",
                "data": {"call_id": "current-call"},
            },
        ],
    }

    class FakeClient:
        def __init__(self, **_: object) -> None:
            self.posted = asyncio.Event()

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            self.posted.set()
            return {"pending_id": "pending-1"}

        async def stream_events(self, session_id: str):
            await self.posted.wait()
            yield {"type": heartbeat_type, "status": "running"}
            raise AssertionError(
                "heartbeat reconciliation must finish without another SSE edge"
            )

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            assert session_id == "session-1"
            if not self.posted.is_set():
                return {
                    "status": "idle",
                    "active_response_id": None,
                    "items": [{"id": "prior-item", "type": "message"}],
                }
            return terminal_snapshot

    async def capture_terminal_wait(**kwargs: object):
        awaited.update(kwargs)
        return "completed", terminal_snapshot

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)
    monkeypatch.setattr(
        "moonmind.omnigent.execute._await_marked_turn_terminal",
        capture_terminal_wait,
    )

    artifact_gateway = LocalOmnigentArtifactGateway(root=tmp_path)
    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-heartbeat-terminal-reconcile",
            idempotencyKey="idem-heartbeat-terminal-reconcile",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "do the work"},
                },
            },
        ),
        artifact_gateway=artifact_gateway,
    )

    external_state = json.loads(
        await artifact_gateway.read_text(result.metadata["externalStateRef"])
    )
    assert result.summary == "completed without terminal event"
    assert awaited["baseline_item_ids"] == frozenset({"prior-item"})
    assert external_state["terminalReconciliation"] == {
        "source": reconciliation_source,
        "status": "completed",
    }
    normalized_path = _captured_path(tmp_path, "runtime.omnigent.sse.normalized.jsonl")
    normalized_events = [
        json.loads(line)
        for line in normalized_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    reconciled = normalized_events[-1]
    assert reconciled["metadata"]["moonmind"] == {
        "source": "omnigent_terminal_reconciliation",
        "terminalReconciliationSource": reconciliation_source,
        "workflowChatVisible": True,
    }
    marker = (
        "MoonMind-Omnigent-Run:\n"
        "  correlationId: corr-heartbeat-terminal-reconcile\n"
        "  idempotencyKey: idem-heartbeat-terminal-reconcile"
    )
    marker_digest = hashlib.sha256(f"session-1\n{marker}".encode()).hexdigest()
    assert reconciled["deduplicationKey"] == (
        f"terminal-reconciliation:{marker_digest}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure_code", "provider_failure"),
    [
        ("provider_failure", None),
        ("codex_reauth_required", None),
        (None, None),
        (
            "native_turn_error",
            {
                "providerErrorClass": "rate_limit",
                "providerErrorCode": "native_turn_error",
            },
        ),
    ],
)
async def test_run_omnigent_execution_preserves_durable_failed_terminal_on_retry(
    monkeypatch,
    tmp_path,
    failure_code,
    provider_failure,
) -> None:
    terminal_calls: list[str] = []

    class Row:
        bridge_session_id = ""
        omnigent_session_id = "existing-session"
        status = "failed"
        first_message_state = "terminal"
        first_message_posted_at = object()
        first_message_pending_id = "pending-1"
        first_message_item_id = "item-1"
        terminal_refs = {
            "outputRefs": [],
            "diagnosticsRef": "artifact:diagnostics",
            "metadataRefs": {"finalSnapshotRef": "artifact:final"},
            "resourceProjection": {},
            "failureClass": "execution_error",
            "failureCode": failure_code,
            "summary": "durable provider failure",
            "providerFailure": provider_failure,
        }
        metadata_: dict[str, object] = {}

    row = Row()

    class Store:
        async def get_binding(self, *_args: object, **_kwargs: object) -> None:
            return None

        async def get_or_create(self, **_kwargs: object) -> Row:
            return row

        async def mark_prepared(self, *_args: object, **_kwargs: object) -> Row:
            return row

        async def mark_terminal(
            self, *_args: object, status: str, **_kwargs: object
        ) -> Row:
            terminal_calls.append(status)
            return row

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            raise AssertionError("retry must reuse the durable session")

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            raise AssertionError("retry must not repost a terminal turn")

        async def stream_events(self, session_id: str):
            raise AssertionError("retry must not stream after a durable terminal")
            if False:
                yield {}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            assert session_id == "existing-session"
            return {
                "status": "idle",
                "summary": "provider has returned to idle",
                "last_task_error": {
                    "code": "later_turn_error",
                    "message": "unrelated turn",
                },
                "providerFailure": {"providerErrorClass": "auth"},
            }

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-durable-terminal",
            idempotencyKey="idem-durable-terminal",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                }
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
        run_store=Store(),
        first_message_text="continue",
    )

    assert result.metadata["normalizedStatus"] == "failed"
    assert result.failure_class == (
        "integration_error"
        if failure_code == "codex_reauth_required" or provider_failure
        else "execution_error"
    )
    assert result.summary == "durable provider failure"
    assert result.provider_error_code == failure_code
    assert result.retry_recommendation == (
        "retry_after_cooldown"
        if provider_failure
        else "reauthenticate"
        if failure_code == "codex_reauth_required"
        else None
    )
    if provider_failure:
        assert result.provider_failure["providerErrorClass"] == "rate_limit"
        assert result.retry_disposition == "wait"
    assert terminal_calls == ["failed"]


@pytest.mark.asyncio
async def test_run_omnigent_execution_continues_existing_session_with_new_message(
    monkeypatch,
    tmp_path,
) -> None:
    calls: list[tuple[str, str]] = []

    class FakeClient:
        def __init__(self, **_: object) -> None:
            self.stream_started = False

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            raise AssertionError("same-session continuation must not create a session")

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            assert self.stream_started is True
            text = str(payload["data"]["content"][0]["text"])
            calls.append((session_id, text))
            return {"pending_id": "pending-continuation-1"}

        async def stream_events(self, session_id: str):
            assert session_id == "existing-session"
            self.stream_started = True
            yield {"type": "turn.started"}
            yield {"type": "turn.completed"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            assert session_id == "existing-session"
            return {"status": "completed", "summary": "continuation complete"}

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-continuation-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                }
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
        resume_session_id="existing-session",
        first_message_text="Continue the current task.",
        defer_bridge_terminal=True,
    )

    assert calls and calls[0][0] == "existing-session"
    assert calls[0][1].startswith("Continue the current task.")
    assert "idem-continuation-1" in calls[0][1]
    assert result.summary == "continuation complete"
    assert result.metadata["deferredBridgeTerminal"]["status"] == "completed"
    assert result.metadata["deferredBridgeTerminal"]["idempotencyKey"] == (
        "idem-continuation-1"
    )


@pytest.mark.asyncio
async def test_run_omnigent_execution_reuses_persisted_session_on_retry(
    monkeypatch,
    tmp_path,
) -> None:
    calls: list[str] = []
    recorded_sessions: list[dict[str, object]] = []

    class Row:
        omnigent_session_id = "persisted-session"
        first_message_state = "posted"
        first_message_pending_id = "pending-1"
        first_message_item_id = "item-1"

    class Store:
        async def get_or_create(self, **_: object) -> Row:
            return Row()

        async def get_binding(self, *_a: object, **_k: object) -> None:
            return None

        async def mark_prepared(self, *_: object, **__: object) -> Row:
            return Row()

        async def mark_terminal(self, *_: object, **__: object) -> Row:
            return Row()

        async def record_session_created(
            self, idempotency_key: str, **kwargs: object
        ) -> Row:
            recorded_sessions.append({"idempotency_key": idempotency_key, **kwargs})
            return Row()

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            calls.append("create_session")
            return {"id": "new-session"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            calls.append("post_event")
            return {}

        async def stream_events(self, session_id: str):
            assert session_id == "persisted-session"
            yield {"type": "response.completed"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            return {"status": "completed", "summary": "durably reattached"}

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)
    artifact_gateway = LocalOmnigentArtifactGateway(root=tmp_path)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "continue"},
                },
            },
        ),
        run_store=Store(),
        artifact_gateway=artifact_gateway,
    )

    assert result.summary == "durably reattached"
    assert calls == []
    assert recorded_sessions == [
        {
            "idempotency_key": "idem-1",
            "session_id": "persisted-session",
            "agent_id": "agent-1",
            "endpoint_ref": "default",
            "capabilities": None,
            "session_status": "completed",
            "session_snapshot": {"status": "completed", "summary": "durably reattached"},
        }
    ]
    assert result.metadata["checkpointKind"] == "external_state_ref"
    assert result.metadata["stateCheckpointRef"] == result.metadata["externalStateRef"]
    assert "workspaceRootRef" not in result.metadata
    assert result.metadata["externalStateRef"].startswith("artifact://omnigent/")
    external_state = json.loads(
        await artifact_gateway.read_text(result.metadata["externalStateRef"])
    )
    assert external_state["retry"]["sessionResolution"] == "attached"
    assert external_state["retry"]["attached"] is True
    assert external_state["retry"]["attachSource"] == "bridge_session_store"
    assert external_state["retry"]["firstMessageOutcome"] == "already_posted"
    assert external_state["firstMessage"]["state"] == "posted"
    assert external_state["firstMessage"]["posted"] is True
    assert external_state["firstMessage"]["responseIdentifiers"] == {
        "pendingId": "pending-1",
        "itemId": "item-1",
    }
    assert external_state["artifactRefs"]["diagnosticsRef"] == result.diagnostics_ref


@pytest.mark.asyncio
async def test_run_omnigent_execution_reuses_persisted_item_frontier_on_retry(
    monkeypatch,
    tmp_path,
) -> None:
    calls: list[str] = []
    awaited: dict[str, object] = {}
    terminal_snapshot = {
        "status": "idle",
        "active_response_id": None,
        "summary": "durably reattached after marker eviction",
        "items": [
            {
                "id": "current-call",
                "type": "function_call",
                "data": {"call_id": "current-call"},
            },
            {
                "id": "current-output",
                "type": "function_call_output",
                "data": {"call_id": "current-call"},
            },
            {
                "id": "current-assistant",
                "type": "message",
                "data": {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Done"}],
                },
            },
        ],
    }

    class Row:
        omnigent_session_id = "persisted-session"
        first_message_state = "posted"
        first_message_pending_id = "pending-1"
        first_message_item_id = "marked-item"
        metadata_ = {FIRST_MESSAGE_ITEM_FRONTIER_KEY: ["prior-item"]}

    class Store:
        async def get_or_create(self, **_: object) -> Row:
            return Row()

        async def get_binding(self, *_a: object, **_k: object) -> None:
            return None

        async def mark_prepared(self, *_: object, **__: object) -> Row:
            return Row()

        async def mark_terminal(self, *_: object, **__: object) -> Row:
            return Row()

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            calls.append("create_session")
            return {"id": "new-session"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            calls.append("post_event")
            return {}

        async def stream_events(self, session_id: str):
            assert session_id == "persisted-session"
            yield {"type": "response.completed"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            assert session_id == "persisted-session"
            return terminal_snapshot

    async def capture_terminal_wait(**kwargs: object):
        awaited.update(kwargs)
        return "completed", terminal_snapshot

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)
    monkeypatch.setattr(
        "moonmind.omnigent.execute._await_marked_turn_terminal",
        capture_terminal_wait,
    )
    artifact_gateway = LocalOmnigentArtifactGateway(root=tmp_path)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-persisted-frontier",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "continue"},
                },
            },
        ),
        run_store=Store(),
        artifact_gateway=artifact_gateway,
    )

    assert result.summary == "durably reattached after marker eviction"
    assert calls == []
    assert awaited["baseline_item_ids"] == frozenset({"prior-item"})


@pytest.mark.asyncio
async def test_run_omnigent_execution_reports_disabled_idempotency_marker(
    monkeypatch,
    tmp_path,
) -> None:
    posted_events: list[dict[str, Any]] = []

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            posted_events.append(payload)
            return {}

        async def stream_events(self, session_id: str):
            yield {"type": "response.completed"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            return {"status": "completed", "summary": "done"}

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    artifact_gateway = LocalOmnigentArtifactGateway(root=tmp_path)
    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {
                        "text": "continue",
                        "includeIdempotencyMarker": False,
                    },
                },
            },
        ),
        artifact_gateway=artifact_gateway,
    )

    assert result.failure_class is None
    assert result.metadata["stateCheckpointRef"] == result.metadata["externalStateRef"]
    text = posted_events[0]["data"]["content"][0]["text"]
    assert "moonmind:first-message" not in text
    external_state = json.loads(
        await artifact_gateway.read_text(result.metadata["externalStateRef"])
    )
    assert external_state["firstMessage"]["idempotencyMarkerPresent"] is False


@pytest.mark.asyncio
async def test_run_omnigent_execution_reconciles_posting_state_without_duplicate_prompt(
    monkeypatch,
    tmp_path,
) -> None:
    calls: list[str] = []
    marker: dict[str, str] = {}

    class Row:
        omnigent_session_id = "persisted-session"
        first_message_state = "posting"

    class PostedRow:
        omnigent_session_id = "persisted-session"
        first_message_state = "posted"

    class Store:
        async def get_or_create(self, **_: object) -> Row:
            return Row()

        async def get_binding(self, *_a: object, **_k: object) -> None:
            return None

        async def mark_prepared(self, *_: object, **__: object) -> Row:
            marker["value"] = str(__["marker"])
            return Row()

        async def mark_posted(self, *_: object, **__: object) -> PostedRow:
            calls.append("mark_posted")
            return PostedRow()

        async def mark_terminal(self, *_: object, **__: object) -> PostedRow:
            return PostedRow()

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            calls.append("create_session")
            return {"id": "new-session"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            calls.append("post_event")
            return {}

        async def stream_events(self, session_id: str):
            assert session_id == "persisted-session"
            yield {"type": "response.completed"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            if session_id == "persisted-session":
                return {
                    "status": "completed",
                    "summary": "reconciled",
                    "events": [{"text": marker.get("value", "")}],
                }
            return {"status": "completed", "summary": "child"}

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)
    artifact_gateway = LocalOmnigentArtifactGateway(root=tmp_path)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "continue"},
                },
            },
        ),
        run_store=Store(),
        artifact_gateway=artifact_gateway,
    )

    assert result.summary == "reconciled"
    assert "mark_posted" in calls
    assert "create_session" not in calls
    assert "post_event" not in calls
    external_state = json.loads(
        await artifact_gateway.read_text(result.metadata["externalStateRef"])
    )
    assert external_state["retry"]["sessionResolution"] == "attached"
    assert external_state["retry"]["firstMessageOutcome"] == "reconciled"
    assert external_state["retry"]["reconciliationChecked"] is True
    assert external_state["retry"]["markerFound"] is True


@pytest.mark.asyncio
async def test_run_omnigent_execution_fails_closed_when_posting_state_cannot_reconcile(
    monkeypatch,
    tmp_path,
) -> None:
    calls: list[str] = []

    class Row:
        omnigent_session_id = "persisted-session"
        first_message_state = "posting"

    class Store:
        async def get_or_create(self, **_: object) -> Row:
            return Row()

        async def get_binding(self, *_a: object, **_k: object) -> None:
            return None

        async def mark_prepared(self, *_: object, **__: object) -> Row:
            return Row()

        async def mark_posted(self, *_: object, **__: object) -> Row:
            calls.append("mark_posted")
            return Row()

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            calls.append("post_event")
            return {}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            return {"status": "running", "summary": "no marker present"}

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)
    artifact_gateway = LocalOmnigentArtifactGateway(root=tmp_path)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "continue"},
                },
            },
        ),
        run_store=Store(),
        artifact_gateway=artifact_gateway,
    )

    # §17: ambiguous `posting` reconciliation fails closed as integration_error.
    assert result.failure_class == "integration_error"
    assert result.provider_error_code == "omnigent_first_message_reconcile_failed"
    assert result.diagnostics_ref.startswith("artifact://omnigent/")
    assert "post_event" not in calls
    assert "mark_posted" not in calls
    external_state = json.loads(
        await artifact_gateway.read_text(result.metadata["externalStateRef"])
    )
    assert external_state["retry"]["sessionResolution"] == "attached"
    assert external_state["retry"]["firstMessageOutcome"] == "unrecoverable_mismatch"
    assert external_state["retry"]["mismatchReason"] == "reconcile_failed"
    assert external_state["retry"]["markerFound"] is False
    assert external_state["artifactRefs"]["diagnosticsRef"] == result.diagnostics_ref


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "durable_state",
    [
        "not_prepared",
        "prepared",
        "posting",
        "response_before_posted_persistence",
        "posted",
        "terminal",
    ],
)
async def test_run_omnigent_execution_digest_mismatch_is_non_retryable_with_diagnostics(
    monkeypatch,
    tmp_path,
    durable_state: str,
) -> None:
    class Row:
        omnigent_session_id = "persisted-session"
        first_message_state = (
            "posting"
            if durable_state == "response_before_posted_persistence"
            else durable_state
        )

    class Store:
        async def get_or_create(self, **_: object) -> Row:
            return Row()

        async def get_binding(self, *_a: object, **_k: object) -> None:
            return None

        async def mark_prepared(self, *_: object, **__: object) -> Row:
            raise OmnigentDigestMismatchError("digest changed")

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            raise AssertionError("digest mismatch must not post")

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            return {"status": "running", "summary": "existing session"}

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)
    artifact_gateway = LocalOmnigentArtifactGateway(root=tmp_path)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "changed prompt"},
                },
            },
        ),
        run_store=Store(),
        artifact_gateway=artifact_gateway,
    )

    # §17: first-message digest mismatch is a conflicting replay under the same
    # idempotency key and maps to user_error, not execution_error.
    assert result.failure_class == "user_error"
    assert result.provider_error_code == "omnigent_first_message_digest_mismatch"
    assert result.diagnostics_ref.startswith("artifact://omnigent/")
    external_state = json.loads(
        await artifact_gateway.read_text(result.metadata["externalStateRef"])
    )
    assert external_state["retry"]["firstMessageOutcome"] == "unrecoverable_mismatch"
    assert external_state["retry"]["mismatchReason"] == "digest_mismatch"
    assert external_state["artifactRefs"]["diagnosticsRef"] == result.diagnostics_ref


@pytest.mark.asyncio
async def test_run_omnigent_execution_harvests_changed_and_session_files(
    monkeypatch,
    tmp_path,
) -> None:
    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            return {"pending_id": "pending-1"}

        async def stream_events(self, session_id: str):
            yield {"type": "response.completed"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            return {
                "status": "completed",
                "summary": "done",
                "githubPrUrl": "https://github.example/org/repo/pull/1",
            }

        async def list_changed_files(
            self, session_id: str, **_: object
        ) -> dict[str, object]:
            return {"items": [{"path": "src/app.py"}]}

        async def get_workspace_file(
            self, session_id: str, path: str, **_: object
        ) -> bytes:
            return {
                "README.md": b"# Project\n",
                "src/app.py": b"print('changed')\n",
            }[path]

        async def list_workspace_files(
            self, session_id: str, **_: object
        ) -> dict[str, object]:
            return {
                "items": [
                    {"path": "README.md", "type": "file"},
                    {"path": "src", "type": "directory"},
                ]
            }

        async def get_workspace_diff(
            self, session_id: str, path: str, **_: object
        ) -> bytes:
            assert path == "src/app.py"
            return b"diff --git a/src/app.py b/src/app.py\n"

        async def list_session_files(
            self, session_id: str, **_: object
        ) -> dict[str, object]:
            return {"items": [{"id": "file-1", "filename": "session.log"}]}

        async def get_session_file_content(
            self, session_id: str, file_id: str, **_: object
        ) -> bytes:
            assert file_id == "file-1"
            return b"session evidence\n"

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "Do the task"},
                },
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
    )

    assert result.failure_class is None
    assert result.metadata["changedFilesIndexRef"].startswith("artifact://omnigent/")
    assert result.metadata["workspaceFilesIndexRef"].startswith("artifact://omnigent/")
    assert result.metadata["sessionFilesIndexRef"].startswith("artifact://omnigent/")
    assert result.metadata["githubPrUrl"] == "https://github.example/org/repo/pull/1"
    manifest_path = _captured_path(tmp_path, "output.omnigent.capture_manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["workspaceFiles"][0]["path"] == "README.md"
    assert manifest["workspaceFiles"][0]["contentType"] == "text/markdown"
    assert manifest["workspaceFiles"][0]["sizeBytes"] == len(b"# Project\n")
    assert manifest["workspaceDiffs"][0]["path"] == "src/app.py"
    assert manifest["patchUnavailable"] is False
    manifest_resources = next(
        group["items"] for group in manifest["resourceGroups"]
        if group["groupKey"] == "manifests"
    )
    assert {resource["label"] for resource in manifest_resources} >= {
        "Changed-file index", "Workspace-file index", "Session-file index"
    }
    external_state_path = _captured_path(
        tmp_path, "checkpoint.omnigent.external_state.json"
    )
    external_state = json.loads(external_state_path.read_text(encoding="utf-8"))
    assert external_state["patchEvidence"] == {
        "diffRefs": [
            {
                "path": "src/app.py",
                "artifactRef": manifest["workspaceDiffs"][0]["artifactRef"],
            }
        ],
        "patchUnavailable": False,
    }


@pytest.mark.asyncio
async def test_run_omnigent_execution_honors_workspace_files_capture_opt_out(
    monkeypatch,
    tmp_path,
) -> None:
    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            return {"pending_id": "pending-1"}

        async def stream_events(self, session_id: str):
            yield {"type": "response.completed"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            return {"status": "completed", "summary": "done"}

        async def list_changed_files(
            self, session_id: str, **_: object
        ) -> dict[str, object]:
            return {"items": [{"path": "src/app.py"}]}

        async def get_workspace_file(
            self, session_id: str, path: str, **_: object
        ) -> bytes:
            assert path == "src/app.py"
            return b"print('changed')\n"

        async def list_workspace_files(
            self, session_id: str, **_: object
        ) -> dict[str, object]:
            raise AssertionError("workspaceFiles=false must skip workspace file harvest")

        async def get_workspace_diff(
            self, session_id: str, path: str, **_: object
        ) -> bytes:
            assert path == "src/app.py"
            return b"diff --git a/src/app.py b/src/app.py\n"

        async def list_session_files(
            self, session_id: str, **_: object
        ) -> dict[str, object]:
            return {"items": []}

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "Do the task"},
                    "capture": {"workspaceFiles": False},
                },
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
    )

    assert result.failure_class is None
    assert "workspaceFilesIndexRef" not in result.metadata
    manifest_path = _captured_path(tmp_path, "output.omnigent.capture_manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert "workspaceFilesIndexRef" not in manifest
    assert "workspaceFiles" not in manifest
    assert manifest["changedFiles"][0]["path"] == "src/app.py"
    assert manifest["workspaceDiffs"][0]["path"] == "src/app.py"


@pytest.mark.asyncio
async def test_run_omnigent_execution_caps_resource_harvest(
    monkeypatch,
    tmp_path,
) -> None:
    changed_fetches: list[str] = []
    session_fetches: list[str] = []

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            return {"pending_id": "pending-1"}

        async def stream_events(self, session_id: str):
            yield {"type": "response.completed"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            return {"status": "completed", "summary": "done"}

        async def list_changed_files(
            self, session_id: str, **_: object
        ) -> dict[str, object]:
            return {"items": [{"path": f"src/file_{index}.py"} for index in range(101)]}

        async def get_workspace_file(
            self, session_id: str, path: str, **_: object
        ) -> bytes:
            changed_fetches.append(path)
            return b"changed\n"

        async def list_session_files(
            self, session_id: str, **_: object
        ) -> dict[str, object]:
            return {
                "items": [
                    {"id": f"file-{index}", "filename": f"session-{index}.log"}
                    for index in range(101)
                ]
            }

        async def get_session_file_content(
            self, session_id: str, file_id: str, **_: object
        ) -> bytes:
            session_fetches.append(file_id)
            return b"session evidence\n"

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "Do the task"},
                },
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
    )

    assert result.failure_class is None
    assert len(changed_fetches) == 100
    assert changed_fetches[-1] == "src/file_99.py"
    assert len(session_fetches) == 100
    assert session_fetches[-1] == "file-99"


@pytest.mark.asyncio
async def test_run_omnigent_execution_records_missing_resource_harvest_and_child_evidence(
    monkeypatch,
    tmp_path,
) -> None:
    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            return {"pending_id": "pending-1"}

        async def stream_events(self, session_id: str):
            yield child_created("child-1", parent="session-1")
            yield {"type": "response.completed"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            if session_id == "child-1":
                return {"status": "completed", "summary": "child done"}
            return {"status": "completed", "summary": "done"}

        async def list_changed_files(
            self, session_id: str, **_: object
        ) -> dict[str, object]:
            raise RuntimeError("diff endpoint missing")

        async def list_session_files(
            self, session_id: str, **_: object
        ) -> dict[str, object]:
            raise RuntimeError("session file endpoint missing")

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "Do the task"},
                },
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
    )

    assert result.failure_class is None
    assert result.metadata["childSessionsRef"].startswith("artifact://omnigent/")
    manifest_path = _captured_path(tmp_path, "output.omnigent.capture_manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["patchUnavailable"] is True
    assert manifest["childSessions"] == 1
    assert manifest["childSessionEvidence"][0]["childSessionId"] == "child-1"
    assert "changedFilesUnavailable" in manifest
    assert "workspaceFilesUnavailable" in manifest
    assert "sessionFilesUnavailable" in manifest
    # §17: optional resource-harvest failure resolves to completed-with-diagnostics
    # (no failure class) when policy does not require full evidence.
    assert manifest["optionalResourceHarvest"]["outcome"] == "completed_with_diagnostics"
    assert manifest["optionalResourceHarvest"]["failureClass"] is None


class _HarvestFailureClient:
    """Fake client that completes a session but fails every resource harvest."""

    def __init__(self, **_: object) -> None:
        pass

    async def list_agents(self) -> dict[str, object]:
        return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

    async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
        return {"id": "session-1"}

    async def post_event(
        self,
        session_id: str,
        payload: dict[str, object],
    ) -> dict[str, object]:
        return {"pending_id": "pending-1"}

    async def stream_events(self, session_id: str):
        yield {"type": "response.completed"}

    async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
        return {"status": "completed", "summary": "done"}

    async def list_changed_files(
        self, session_id: str, **_: object
    ) -> dict[str, object]:
        raise RuntimeError("changed-file endpoint missing")

    async def list_workspace_files(
        self, session_id: str, **_: object
    ) -> dict[str, object]:
        raise RuntimeError("workspace-file endpoint missing")

    async def list_session_files(
        self, session_id: str, **_: object
    ) -> dict[str, object]:
        raise RuntimeError("session-file endpoint missing")


@pytest.mark.asyncio
async def test_run_omnigent_execution_escalates_harvest_failure_when_full_evidence(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(
        "moonmind.omnigent.execute.OmnigentHttpClient", _HarvestFailureClient
    )

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "Do the task"},
                    "capture": {"requireFullEvidence": True},
                },
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
    )

    # §17: required full evidence turns an optional harvest failure into a
    # system_error rather than completed-with-diagnostics.
    assert result.failure_class == "system_error"
    assert result.provider_error_code == "omnigent_required_resource_evidence_missing"
    # §17: the escalated failure result must not inherit the provider's
    # success snapshot summary ("done") and must describe the missing evidence.
    assert result.summary != "done"
    assert "evidence" in result.summary.lower()
    manifest_path = _captured_path(tmp_path, "output.omnigent.capture_manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["optionalResourceHarvest"]["outcome"] == "required_evidence_missing"
    assert manifest["optionalResourceHarvest"]["failureClass"] == "system_error"


@pytest.mark.asyncio
async def test_run_omnigent_execution_harvest_failure_completes_without_policy(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(
        "moonmind.omnigent.execute.OmnigentHttpClient", _HarvestFailureClient
    )

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "Do the task"},
                },
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
    )

    # §17: without a full-evidence policy an optional harvest failure stays a
    # completed run (no failure class).
    assert result.failure_class is None
    assert result.provider_error_code is None


@pytest.mark.asyncio
async def test_run_omnigent_execution_required_artifact_persistence_is_system_error(
    monkeypatch,
    tmp_path,
) -> None:
    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            return {"id": "session-1"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            return {"status": "running"}

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    # Unresolvable MoonMind artifact ref -> artifact-authority read
                    # failure raised as OmnigentArtifactError.
                    "prompt": {"instructionRef": "artifact://omnigent/missing-ref"},
                },
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
    )

    # §17: required artifact-persistence/authority failure -> system_error.
    assert result.failure_class == "system_error"
    assert result.provider_error_code == "omnigent_artifact_persistence_failed"


@pytest.mark.asyncio
async def test_run_omnigent_execution_invalid_session_payload_is_user_error(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "session": {
                        "hostType": "managed",
                        "hostId": "host-1",
                        "workspace": "https://github.com/o/r",
                    },
                    "prompt": {"text": "Do the task"},
                },
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
    )

    # §17: invalid session-create payload (managed hostId) -> user_error.
    assert result.failure_class == "user_error"
    assert result.provider_error_code == "omnigent_invalid_session_payload"


@pytest.mark.asyncio
async def test_snapshot_derived_terminal_status_is_indexed(
    monkeypatch,
    tmp_path,
) -> None:
    """A stream that ends non-terminal but a terminal final snapshot must still
    record a terminal event in the durable event index (OmnigentBridge §7.2)."""
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    from api_service.db.models import Base
    from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            return {"pending_id": "pending-1"}

        async def stream_events(self, session_id: str):
            # Stream ends without ever emitting a terminal normalized status.
            yield {"session": {"status": "running"}}
            yield {"session": {"status": "running"}}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            # The provider's final snapshot is terminal.
            return {"status": "completed", "summary": "done"}

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/bridge.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    store = OmnigentBridgeSessionStore(session_maker)

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    try:
        result = await run_omnigent_execution(
            AgentExecutionRequest(
                agentKind="external",
                agentId="omnigent",
                correlationId="corr-1",
                idempotencyKey="idem-1",
                parameters={
                    "omnigent": {
                        "agent": {"agentName": "codex-native-ui"},
                        "session": {"allowEmptyWorkspace": True},
                        "prompt": {"text": "Do the task"},
                    },
                },
            ),
            run_store=store,
            artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
        )
        assert result.metadata["normalizedStatus"] == "completed"

        from sqlalchemy import select

        from api_service.db.models import OmnigentBridgeSession

        async with session_maker() as session:
            row = (
                await session.execute(
                    select(OmnigentBridgeSession).where(
                        OmnigentBridgeSession.idempotency_key == "idem-1"
                    )
                )
            ).scalar_one()
            bridge_session_id = row.bridge_session_id

        events = await store.list_events(bridge_session_id)
    finally:
        await engine.dispose()

    # The event index must contain a terminal completion event even though the
    # stream itself never emitted one, and sequences must stay unique/monotonic.
    sequences = [e.sequence for e in events]
    assert sequences == sorted(sequences)
    assert len(sequences) == len(set(sequences))
    assert events[-1].normalized_status == "completed"
    assert events[-1].event_type == "session.final_snapshot"


@pytest.mark.asyncio
async def test_run_omnigent_execution_rejects_cross_owner_bridge_session(
    monkeypatch,
) -> None:
    """§16 rule 1: authorize the bridge session before any provider call."""

    from moonmind.omnigent.bridge_security import BridgeSessionBinding

    class Store:
        async def get_binding(self, *_a: object, **_k: object) -> BridgeSessionBinding:
            return BridgeSessionBinding(
                workflow_id="other-workflow", agent_run_id="other-run"
            )

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            raise AssertionError("provider call must not happen before authorization")

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "Do the task"},
                },
            },
        ),
        run_store=Store(),
    )

    assert result.failure_class == "user_error"
    assert result.provider_error_code == "omnigent_authorization_denied"
    assert result.metadata["authorizationDenied"] is True


@pytest.mark.asyncio
async def test_run_omnigent_execution_rechecks_owner_after_get_or_create(
    monkeypatch,
) -> None:
    """§16 rule 1: reject a concurrently created cross-owner durable row."""

    class Row:
        moonmind_workflow_id = "other-workflow"
        moonmind_agent_run_id = "other-run"

    class Store:
        async def get_binding(self, *_a: object, **_k: object) -> None:
            return None

        async def get_or_create(self, *_a: object, **_k: object) -> Row:
            return Row()

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, *_a: object, **_k: object) -> dict[str, object]:
            raise AssertionError("session attach/create must not use cross-owner row")

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "Do the task"},
                },
            },
        ),
        run_store=Store(),
    )

    assert result.failure_class == "user_error"
    assert result.provider_error_code == "omnigent_authorization_denied"
    assert result.metadata["authorizationDenied"] is True


@pytest.mark.asyncio
async def test_run_omnigent_execution_redacts_raw_events_before_persistence(
    monkeypatch,
    tmp_path,
) -> None:
    """§16 rule 5: raw provider events are redacted before artifact write."""

    class FakeClient:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            return {"id": "session-1"}

        async def post_event(
            self,
            session_id: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            return {}

        async def stream_events(self, session_id: str):
            yield {"type": "host.capabilities", "api_token": "sk-should-not-persist"}
            yield {"type": "response.completed"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            return {"status": "completed", "summary": "done"}

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                    "prompt": {"text": "Do the task"},
                },
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
    )

    assert result.failure_class is None
    raw_path = _captured_path(tmp_path, "runtime.omnigent.sse.raw.jsonl")
    raw_text = raw_path.read_text(encoding="utf-8")
    assert "sk-should-not-persist" not in raw_text
    assert "[REDACTED]" in raw_text
    normalized_path = _captured_path(tmp_path, "runtime.omnigent.sse.normalized.jsonl")
    normalized_events = [
        json.loads(line)
        for line in normalized_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert normalized_events[0]["schemaVersion"] == "moonmind.omnigent_bridge.event.v1"
    assert normalized_events[0]["sequence"] == 1
    assert normalized_events[0]["type"] == "host.capabilities"
    assert normalized_events[0]["normalizedStatus"] == "running"
    assert normalized_events[0]["data"] == {}
    assert normalized_events[0]["metadata"]["moonmind"] == {
        "workflowChatVisible": False,
        "source": "omnigent_stream",
    }
    assert any(
        event["type"] == "response.completed"
        and event["normalizedStatus"] == "completed"
        for event in normalized_events
    )
    # This fake emits completion before post_event returns, so the queue marks
    # it as pre-post replay. The corroborating terminal snapshot is therefore
    # appended as the authoritative terminal index entry.
    assert normalized_events[-1]["type"] == "session.final_snapshot"
    assert normalized_events[-1]["normalizedStatus"] == "completed"

    # Scan the actual durable artifact bodies emitted by the execution, rather
    # than reconstructed projections. This includes the raw and normalized
    # journals, diagnostics, manifest, snapshots, and external-state evidence.
    persisted = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(tmp_path.rglob("*"))
        if path.is_file()
    )
    assert "sk-should-not-persist" not in persisted
    assert "[REDACTED]" in persisted


def test_safe_heartbeat_swallows_transient_errors(monkeypatch):
    """A transient heartbeat transport failure must not kill the liveness task.

    Regression for mm:5151c917 where activity Heartbeat timeout fired on a
    healthy turn after the background heartbeat task died on a non-RuntimeError.
    """
    from unittest.mock import patch

    with patch(
        "moonmind.omnigent.execute.activity.heartbeat",
        side_effect=ConnectionError("transient"),
    ):
        _safe_heartbeat({"activityAlive": True})


def test_safe_heartbeat_reraises_cancellation():
    """Cancellation owns the lifecycle; heartbeat must never swallow it."""
    from unittest.mock import patch

    with patch(
        "moonmind.omnigent.execute.activity.heartbeat",
        side_effect=asyncio.CancelledError(),
    ):
        with pytest.raises(asyncio.CancelledError):
            _safe_heartbeat({"activityAlive": True})


def _host_lost_snapshot(marker: str, *, host_online: bool = False) -> dict[str, Any]:
    """The resolver:pr:4554 session after a Docker engine restart killed its host.

    The turn stopped inside a tool call, so the stock server's ``idle`` status
    sits beside an unmatched ``function_call`` that can never produce output.
    """

    return {
        "status": "idle",
        "active_response_id": None,
        "runner_online": host_online,
        "host_online": host_online,
        "host_resumable": False,
        "items": [
            {
                "id": "marked-user",
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"resolve\n\n{marker}"}],
                },
            },
            {
                "id": "wait-for-ci",
                "type": "function_call",
                "data": {"call_id": "call-ci", "name": "bash"},
            },
        ],
    }


class _RestartedOmnigentTransportPool:
    """Replay the Omnigent server restart through the real HTTP client.

    The first requests are refused while the server boots; afterwards it
    serves the orphaned session and keeps its SSE stream open with the
    heartbeat-only frames a session with a dead runner receives.
    """

    def __init__(
        self,
        marker: str,
        *,
        refused_connections: int,
        snapshot: dict[str, Any] | None = None,
    ) -> None:
        self.refused = {"remaining": refused_connections, "count": 0}
        session_snapshot = snapshot or _host_lost_snapshot(marker)
        self.paths: list[str] = []

        async def heartbeats():
            while True:
                yield (
                    b"event: session.heartbeat\n"
                    b'data: {"type": "session.heartbeat"}\n\n'
                )
                await asyncio.sleep(0.01)

        async def handler(request: httpx.Request) -> httpx.Response:
            if self.refused["remaining"] > 0:
                self.refused["remaining"] -= 1
                self.refused["count"] += 1
                raise httpx.ConnectError(
                    "All connection attempts failed", request=request
                )
            path = request.url.path
            self.paths.append(f"{request.method} {path}")
            if path == "/v1/agents":
                return httpx.Response(
                    200,
                    json={
                        "data": [{"id": "agent-1", "name": "opencode-native-ui"}],
                        "has_more": False,
                    },
                )
            if path == "/v1/sessions/session-1/stream":
                return httpx.Response(
                    200,
                    content=heartbeats(),
                    headers={"content-type": "text/event-stream"},
                )
            if path == "/v1/sessions/session-1" and request.method == "GET":
                return httpx.Response(200, json=session_snapshot)
            return httpx.Response(200, json={})

        self._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    def client(self) -> httpx.AsyncClient:
        return self._client


@pytest.mark.asyncio
async def test_run_omnigent_execution_recovers_turn_orphaned_by_host_loss(
    monkeypatch,
    tmp_path,
) -> None:
    """Replay resolver:pr:4554:head:122131097cc7 through the production boundary.

    A Docker engine restart killed the on-demand host and the Omnigent server
    together. The retried Activity reattached while the server was still
    refusing connections, and then found a session whose host never came back.
    The execution must wait out the server outage, then report the lost host
    as a typed, step-retryable failure instead of an untyped transport error
    or an indefinite wait on a tool call that can never finish.
    """

    correlation_id = "corr-host-lost"
    idempotency_key = "idem-host-lost"
    marker = (
        "MoonMind-Omnigent-Run:\n"
        f"  correlationId: {correlation_id}\n"
        f"  idempotencyKey: {idempotency_key}"
    )
    store = _RecordingBridgeStore()
    store.row.omnigent_session_id = "session-1"
    store.row.first_message_state = "posted"
    store.row.first_message_posted_at = object()
    pool = _RestartedOmnigentTransportPool(marker, refused_connections=3)

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(
        "moonmind.workflows.adapters.omnigent_client."
        "_CONNECT_OUTAGE_RETRY_INTERVAL_SECONDS",
        0.0,
    )
    monkeypatch.setattr(
        "moonmind.omnigent.execute._TERMINAL_RECONCILIATION_INTERVAL_SECONDS", 0.0
    )
    monkeypatch.setattr(
        "moonmind.omnigent.execute._SESSION_HOST_LOSS_GRACE_SECONDS", 0.05
    )

    loop = asyncio.get_running_loop()
    started = loop.time()
    token = _ACTIVITY_HEARTBEAT_STATE.set({})
    try:
        result = await asyncio.wait_for(
            run_omnigent_execution(
                AgentExecutionRequest(
                    agentKind="external",
                    agentId="omnigent",
                    correlationId=correlation_id,
                    idempotencyKey=idempotency_key,
                    parameters={
                        "omnigent": {
                            "agent": {"agentName": "opencode-native-ui"},
                            "session": {"allowEmptyWorkspace": True},
                            "prompt": {"text": "resolve"},
                        },
                    },
                ),
                artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
                run_store=store,
                transport_pool=pool,
            ),
            timeout=10.0,
        )
    finally:
        _ACTIVITY_HEARTBEAT_STATE.reset(token)
        await pool.client().aclose()

    assert pool.refused["count"] == 3, "the server outage must be waited out"
    assert "GET /v1/sessions/session-1/stream" in pool.paths
    assert "POST /v1/sessions" not in pool.paths, "the orphaned session is reattached"
    assert result.failure_class == "integration_error"
    assert result.provider_error_code == "OMNIGENT_SESSION_HOST_LOST"
    assert result.retry_recommendation == "retry_step_execution"
    assert result.metadata["omnigentSessionId"] == "session-1"
    assert "host" in result.summary
    assert [call["status"] for call in store.terminal_calls] == ["failed"]
    assert loop.time() - started < 10.0


@pytest.mark.asyncio
async def test_server_partition_reattaches_healthy_turn_without_duplicate(
    monkeypatch,
    tmp_path,
) -> None:
    """A temporary Omnigent server partition is waited out, not repeated.

    The host and its accepted turn stayed healthy while only the server was
    unreachable. The retried Activity reconnects to that same turn and reports
    its result without creating another session or posting the prompt again.
    """

    correlation_id = "corr-partition"
    idempotency_key = "idem-partition"
    marker = (
        "MoonMind-Omnigent-Run:\n"
        f"  correlationId: {correlation_id}\n"
        f"  idempotencyKey: {idempotency_key}"
    )
    store = _RecordingBridgeStore()
    store.row.omnigent_session_id = "session-1"
    store.row.first_message_state = "posted"
    store.row.first_message_posted_at = object()
    healthy = _host_lost_snapshot(marker, host_online=True)
    healthy["items"] = [
        healthy["items"][0],
        _CODEX_PATCH_CALL,
        _CODEX_PATCH_OUTPUT,
        _CODEX_FINAL,
    ]
    pool = _RestartedOmnigentTransportPool(
        marker, refused_connections=3, snapshot=healthy
    )

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(
        "moonmind.workflows.adapters.omnigent_client."
        "_CONNECT_OUTAGE_RETRY_INTERVAL_SECONDS",
        0.0,
    )
    monkeypatch.setattr(
        "moonmind.omnigent.execute._TERMINAL_RECONCILIATION_INTERVAL_SECONDS", 0.0
    )
    monkeypatch.setattr(
        "moonmind.omnigent.execute._SESSION_HOST_LOSS_GRACE_SECONDS", 0.05
    )
    from moonmind.omnigent.execute import _await_marked_turn_terminal

    async def short_quiescence(**kwargs):
        # The real transcript-quiescence gate, with a test-sized quiet period.
        kwargs.update(
            interval_seconds=0.005,
            quiet_period_seconds=0.02,
            tool_only_quiet_period_seconds=0.02,
        )
        return await _await_marked_turn_terminal(**kwargs)

    monkeypatch.setattr(
        "moonmind.omnigent.execute._await_marked_turn_terminal", short_quiescence
    )

    token = _ACTIVITY_HEARTBEAT_STATE.set({})
    try:
        result = await asyncio.wait_for(
            run_omnigent_execution(
                AgentExecutionRequest(
                    agentKind="external",
                    agentId="omnigent",
                    correlationId=correlation_id,
                    idempotencyKey=idempotency_key,
                    parameters={
                        "omnigent": {
                            "agent": {"agentName": "opencode-native-ui"},
                            "session": {"allowEmptyWorkspace": True},
                            "prompt": {"text": "resolve"},
                        },
                    },
                ),
                artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
                run_store=store,
                transport_pool=pool,
            ),
            timeout=10.0,
        )
    finally:
        _ACTIVITY_HEARTBEAT_STATE.reset(token)
        await pool.client().aclose()

    assert pool.refused["count"] == 3, "the server outage must be waited out"
    assert [path for path in pool.paths if path.startswith("POST ")] == []
    assert result.failure_class is None
    assert result.retry_recommendation != "retry_step_execution"
    assert result.metadata["omnigentSessionId"] == "session-1"
    assert [call["status"] for call in store.terminal_calls] == ["completed"]


def test_host_loss_grace_restarts_when_the_host_reconnects() -> None:
    """A host that reconnects after an Omnigent restart keeps its turn."""

    loop = asyncio.new_event_loop()
    try:
        watchdog = _MarkedTurnStartWatchdog(
            loop=loop, timeout_seconds=300.0, host_loss_grace_seconds=60.0
        )
        marker = "current-marker"
        progress = {"boundarySource": "marker", "progress": True}
        now = loop.time()

        watchdog.observe(
            _host_lost_snapshot(marker), progress, observation_started_at=now
        )
        watchdog.observe(
            _host_lost_snapshot(marker, host_online=True),
            progress,
            observation_started_at=now + 30.0,
        )
        # Offline again: the grace restarts instead of counting the online gap.
        watchdog.observe(
            _host_lost_snapshot(marker), progress, observation_started_at=now + 61.0
        )
        watchdog.observe(
            _host_lost_snapshot(marker), progress, observation_started_at=now + 120.0
        )
        # A resumable host is expected to come back, so it never counts as lost.
        resumable = _host_lost_snapshot(marker)
        resumable["host_resumable"] = True
        watchdog.observe(resumable, progress, observation_started_at=now + 500.0)
        watchdog.observe(
            _host_lost_snapshot(marker), progress, observation_started_at=now + 561.0
        )
        with pytest.raises(OmnigentSessionStillRunningError) as excinfo:
            watchdog.observe(
                _host_lost_snapshot(marker),
                progress,
                observation_started_at=now + 621.0,
            )
        assert excinfo.value.code == "OMNIGENT_SESSION_HOST_LOST"
    finally:
        loop.close()


def _codex_native_snapshot(
    status: str, marker: str, *work: dict[str, Any]
) -> dict[str, Any]:
    return {
        "harness": "codex-native",
        "status": status,
        "active_response_id": None,
        "items": [_marked_user_item(marker), *work],
    }


_CODEX_COMMENTARY = {
    "id": "assistant-commentary",
    "type": "message",
    "status": "completed",
    "data": {
        "role": "assistant",
        "content": [
            {"type": "output_text", "text": "Tests pass. I'm wiring removal next."}
        ],
    },
}
_CODEX_PATCH_CALL = {
    "id": "patch-call",
    "type": "function_call",
    "status": "completed",
    "data": {"name": "apply_patch", "call_id": "patch-1"},
}
_CODEX_PATCH_OUTPUT = {
    "id": "patch-output",
    "type": "function_call_output",
    "status": "completed",
    "data": {"call_id": "patch-1", "output": "updated"},
}
_CODEX_FINAL = {
    "id": "assistant-final",
    "type": "message",
    "status": "completed",
    "data": {
        "role": "assistant",
        "content": [{"type": "output_text", "text": "Done."}],
    },
}


def test_running_codex_native_turn_is_not_a_terminal_candidate() -> None:
    """Replay mm:337458ba remediation: Codex turn status stays authoritative.

    The native Codex injection response completes immediately, so a running
    turn projects no active response id. A commentary message followed by a
    long reasoning pause must not look like a finished turn.
    """

    marker = "MoonMind-Omnigent-Run: remediation-1"

    assert not _snapshot_confirms_current_turn_terminal(
        _codex_native_snapshot("running", marker, _CODEX_COMMENTARY),
        marker=marker,
    )
    assert _snapshot_confirms_current_turn_terminal(
        _codex_native_snapshot("idle", marker, _CODEX_COMMENTARY),
        marker=marker,
    )


def test_running_codex_native_turn_uses_the_stall_recovery_budget() -> None:
    from moonmind.omnigent.execute import _MarkedTurnStalledError

    loop = asyncio.new_event_loop()
    try:
        marker = "MoonMind-Omnigent-Run: stalled-native-turn"
        snapshot = _codex_native_snapshot("running", marker, _CODEX_COMMENTARY)
        turn_state = _marked_turn_item_state(snapshot, marker=marker)
        watchdog = _MarkedTurnStartWatchdog(
            loop=loop, timeout_seconds=300, stall_timeout_seconds=60
        )
        observed_at = loop.time()
        watchdog.observe(snapshot, turn_state, observation_started_at=observed_at)
        assert watchdog.currently_active is True
        with pytest.raises(_MarkedTurnStalledError):
            watchdog.observe(
                snapshot, turn_state, observation_started_at=observed_at + 61
            )
        # Completion clears live turn authority without restarting the budget.
        watchdog.observe(
            _codex_native_snapshot("idle", marker, _CODEX_COMMENTARY),
            turn_state,
            observation_started_at=observed_at + 62,
        )
        assert watchdog.currently_active is False
    finally:
        loop.close()


@pytest.mark.asyncio
async def test_snapshot_polling_waits_for_codex_native_turn_to_leave_running() -> None:
    marker = "MoonMind-Omnigent-Run: remediation-1"
    commentary_only = _codex_native_snapshot("running", marker, _CODEX_COMMENTARY)
    finished = _codex_native_snapshot(
        "idle",
        marker,
        _CODEX_COMMENTARY,
        _CODEX_PATCH_CALL,
        _CODEX_PATCH_OUTPUT,
        _CODEX_FINAL,
    )

    class Client:
        calls = 0

        async def get_session(self, _session_id: str, **_: bool) -> dict[str, Any]:
            self.calls += 1
            # Stay quiet on the commentary far longer than the quiet period.
            return commentary_only if self.calls <= 40 else finished

    status, snapshot = await _await_marked_turn_terminal(
        client=Client(),
        session_id="session-1",
        marker=marker,
        event_count=2,
        terminal_status="completed",
        interval_seconds=0.001,
        quiet_period_seconds=0.002,
        tool_only_quiet_period_seconds=0.002,
    )

    assert status == "completed"
    assert snapshot is finished


@pytest.mark.asyncio
async def test_running_codex_native_tool_output_does_not_request_continuation() -> None:
    marker = "MoonMind-Omnigent-Run: remediation-1"
    tool_only = _codex_native_snapshot(
        "running", marker, _CODEX_PATCH_CALL, _CODEX_PATCH_OUTPUT
    )
    finished = _codex_native_snapshot(
        "idle", marker, _CODEX_PATCH_CALL, _CODEX_PATCH_OUTPUT, _CODEX_FINAL
    )

    class Client:
        calls = 0

        async def get_session(self, _session_id: str, **_: bool) -> dict[str, Any]:
            self.calls += 1
            return tool_only if self.calls <= 40 else finished

    status, snapshot = await _await_marked_turn_terminal(
        client=Client(),
        session_id="session-1",
        marker=marker,
        event_count=2,
        terminal_status="completed",
        interval_seconds=0.001,
        quiet_period_seconds=0.002,
        tool_only_quiet_period_seconds=0.002,
        allow_same_session_continuation=True,
    )

    assert status == "completed"
    assert snapshot is finished


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session_model,status",
    [("claude-opus-5", "matched"), (None, "replaced")],
)
async def test_omnigent_result_discloses_a_replaced_session_model(
    monkeypatch, tmp_path, session_model, status
) -> None:
    """A pin Omnigent could not serve is reported, not relabelled as requested."""

    class FakeClient:
        def __init__(self, **_: object) -> None:
            self.stream_started = False

        async def list_agents(self) -> dict[str, object]:
            return {"items": [{"id": "agent-1", "name": "claude-native-ui"}]}

        async def create_session(self, payload: dict[str, object]) -> dict[str, object]:
            assert payload["model_override"] == "claude-opus-5"
            return {"id": "session-1"}

        async def post_event(self, session_id, payload):
            assert self.stream_started is True
            return {"pending_id": "pending-1"}

        async def stream_events(self, session_id: str):
            self.stream_started = True
            yield {"session": {"status": "running"}}
            yield {"type": "response.completed"}

        async def get_session(self, session_id: str, **_: bool) -> dict[str, object]:
            return {
                "status": "completed",
                "summary": "done",
                # Omnigent clears an unserved pick before launching its default.
                "model_override": session_model,
                "llm_model": session_model or "claude-opus-5-5",
            }

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", FakeClient)
    monkeypatch.setattr("moonmind.omnigent.execute._safe_heartbeat", lambda _d: None)

    result = await run_omnigent_execution(
        AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            parameters={
                "omnigent": {
                    "agent": {"agentName": "claude-native-ui"},
                    "session": {
                        "allowEmptyWorkspace": True,
                        "modelOverride": "claude-opus-5",
                        "reasoningEffort": "medium",
                    },
                    "prompt": {"text": "Do the task"},
                },
            },
        ),
        artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path),
    )

    assert result.metadata["modelSelection"] == {
        "requestedModel": "claude-opus-5",
        "sessionModelOverride": session_model,
        "reportedModel": session_model or "claude-opus-5-5",
        "status": status,
    }
