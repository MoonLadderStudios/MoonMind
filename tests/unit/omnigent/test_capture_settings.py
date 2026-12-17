"""Capture settings have one effect, from the authored value to the saved artifact.

Each case runs a real entry point against the durable artifact store and reads
back what was saved and when it expires.
Source issue: MoonLadderStudios/MoonMind#5735.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from sqlalchemy import select

from api_service.db.models import TemporalArtifact
from moonmind.omnigent.bridge_artifacts import (
    LocalOmnigentArtifactGateway,
    _build_capture_bundle,
)
from moonmind.omnigent.bridge_config import parse_bridge_config
from moonmind.omnigent.bridge_proxy import OmnigentBridgeSessionProxy
from moonmind.schemas.agent_runtime_models import (
    AgentExecutionRequest,
    AgentRuntimeStepExecutionLaunch,
)
from moonmind.workflows.temporal.artifacts import (
    TemporalArtifactRepository,
    TemporalArtifactService,
    TemporalArtifactValidationError,
)
from tests.helpers.omnigent_children import child_created
from tests.helpers.omnigent_journal import SavedJournal
from tests.unit.omnigent.test_session_deletion import (  # noqa: F401 -- fixtures
    SESSION,
    _cancel_run,
    _error,
    _Omnigent,
    _row,
    _seed,
    db,
    durable_gateway,
)

pytestmark = pytest.mark.asyncio

RECOVERY_RECORDS = {
    "diagnostics.omnigent",
    "checkpoint.omnigent.external_state_ref",
    "output.omnigent.capture_manifest",
}
JOURNALS = {"runtime.omnigent.sse.raw", "runtime.omnigent.sse.normalized"}
FINAL_SNAPSHOT = "output.omnigent.snapshot.final"
CHILD = {"runtime.omnigent.child_session.snapshot", "runtime.omnigent.child_sessions"}
CHILD_EVENT = child_created("child-1", parent=SESSION)

GROUP_ARTIFACTS = {
    "snapshots": {FINAL_SNAPSHOT, "runtime.omnigent.snapshot.initial"},
    "childSessions": CHILD,
    "changedFiles": {"output.omnigent.changed_files.index"},
    "workspaceFiles": {"output.omnigent.workspace_files.index"},
    "workspaceDiffs": {"output.omnigent.workspace_diff"},
    "sessionFiles": {
        "output.omnigent.session_files.index",
        "output.omnigent.session_file",
    },
}
EXPLICIT_DEFAULTS = {
    "stream": True,
    "snapshots": True,
    "childSessions": True,
    "changedFiles": True,
    "workspaceFiles": True,
    "workspaceDiffs": "capability_probe",
    "sessionFiles": True,
}


async def _saved(maker) -> dict[str, TemporalArtifact]:
    """Return what the store holds, by the kind of evidence."""

    async with maker() as session:
        rows = (await session.execute(select(TemporalArtifact))).scalars()
        return {str((row.metadata_json or {}).get("link_type")): row for row in rows}


def _days_kept(row: TemporalArtifact) -> int | None:
    if row.expires_at is None:
        return None
    return round((row.expires_at - row.created_at).total_seconds() / 86_400)


async def _manifest(gateway, saved: dict[str, TemporalArtifact]) -> dict[str, Any]:
    row = saved["output.omnigent.capture_manifest"]
    return json.loads(await gateway.read_text(f"artifact:{row.artifact_id}"))


async def _planned_capture(gateway, provider, capture: dict[str, Any] | None):
    return await _build_capture_bundle(
        client=provider,
        artifact_gateway=gateway,
        request=AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            correlationId="corr-1",
            idempotencyKey="idem-1",
            stepExecution=AgentRuntimeStepExecutionLaunch(
                workflowId="mm:w1",
                runId="run-1",
                logicalStepId="implement",
                executionOrdinal=1,
                stepExecutionId="mm:w1:run-1:implement:execution:1",
                runtimeContextPolicy="fresh_agent_run",
            ),
        ),
        session_id=SESSION,
        agent_id="agent-1",
        initial_snapshot={"id": SESSION, "items": []},
        final_snapshot={"id": SESSION, "status": "idle", "items": []},
        first_message_request=None,
        first_message_response=None,
        first_message_posted=True,
        first_message_response_identifiers=None,
        journal=SavedJournal([CHILD_EVENT]),
        terminal_status="completed",
        diagnostics={},
        harvest_resources=True,
        external_state={"endpointRef": "default"},
        capture_policy=capture,
    )


async def _bridge_harvest(store, gateway, provider, capture: dict[str, Any] | None):
    await _seed(store)
    defaults = {"deleteProviderSessionAfterHarvest": True}
    proxy = OmnigentBridgeSessionProxy(
        run_store=store,
        client=provider,
        artifact_gateway=gateway,
        default_agent_name="codex",
        config=parse_bridge_config(
            {
                "sessionDefaults": {
                    **defaults,
                    **({} if capture is None else {"capture": capture}),
                }
            }
        ),
    )
    return await proxy.harvest_session(SESSION)


def _startup_log(monkeypatch, tmp_path, caplog, capture: str) -> str:
    """Start the API's configuration check with this bridge document."""

    from api_service.main import _assert_omnigent_configuration_is_current

    document = tmp_path / "bridge.yaml"
    document.write_text(
        "schemaVersion: moonmind.omnigent_bridge.v1\n"
        f"sessionDefaults: {{hostType: managed, {capture}}}\n"
    )
    monkeypatch.setenv("OMNIGENT_BRIDGE_CONFIG_PATH", str(document))
    with caplog.at_level(logging.WARNING):
        _assert_omnigent_configuration_is_current()
    return caplog.text


def _provider(**state: Any) -> _Omnigent:
    return _Omnigent(children={"child-1": []}, **state)


# --- which evidence is saved -------------------------------------------------


@pytest.mark.parametrize("entry", ["plan", "bridge"])
@pytest.mark.parametrize("capture", [None, {}, EXPLICIT_DEFAULTS])
async def test_omitted_settings_equal_the_spelled_out_defaults(
    entry, capture, db, durable_gateway
) -> None:
    store, maker = db
    if entry == "plan":
        await _planned_capture(durable_gateway, _provider(), capture)
    else:
        await _bridge_harvest(store, durable_gateway, _provider(), capture)

    saved = await _saved(maker)
    expected = set().union(*GROUP_ARTIFACTS.values(), RECOVERY_RECORDS, JOURNALS)
    if entry == "bridge":
        # This request saw no events, no start snapshot and no run state.
        expected -= {
            *JOURNALS,
            "runtime.omnigent.snapshot.initial",
            "checkpoint.omnigent.external_state_ref",
        }
    assert expected <= set(saved)
    manifest = await _manifest(durable_gateway, saved)
    effective = manifest["capturePolicy"]["effective"]
    assert all(effective[group] is True for group in GROUP_ARTIFACTS)
    assert effective["retentionDays"] == 30
    assert "ignored" not in manifest["capturePolicy"]


@pytest.mark.parametrize("entry", ["plan", "bridge"])
@pytest.mark.parametrize("group", GROUP_ARTIFACTS)
async def test_a_disabled_group_is_not_saved_and_recovery_records_are(
    entry, group, db, durable_gateway
) -> None:
    store, maker = db
    provider = _provider()
    if entry == "plan":
        await _planned_capture(durable_gateway, provider, {group: False})
    else:
        await _bridge_harvest(store, durable_gateway, provider, {group: False})

    saved = await _saved(maker)
    assert not GROUP_ARTIFACTS[group] & set(saved)
    assert "output.omnigent.capture_manifest" in saved
    assert "diagnostics.omnigent" in saved
    if entry == "plan":
        assert RECOVERY_RECORDS | JOURNALS <= set(saved)
    manifest = await _manifest(durable_gateway, saved)
    assert manifest["capturePolicy"]["effective"][group] is False
    # A chosen omission is not reported as evidence that went missing.
    assert not any(
        key.startswith(group)
        for key in manifest["evidenceCompleteness"]["unavailableReasons"]
    )


async def test_every_optional_group_off_still_leaves_recovery_records(
    db, durable_gateway
) -> None:
    _store, maker = db
    bundle = await _planned_capture(
        durable_gateway, _provider(), {"stream": False, "evidence": False}
    )

    assert set(await _saved(maker)) == RECOVERY_RECORDS
    assert bundle.external_state_ref and bundle.diagnostics_ref


@pytest.mark.parametrize("capture", ["", "capture: {snapshots: true}"])
async def test_startup_reports_nothing_for_supported_bridge_settings(
    capture, monkeypatch, tmp_path, caplog
) -> None:
    assert "capture.stream" not in _startup_log(monkeypatch, tmp_path, caplog, capture)


@pytest.mark.parametrize("value", ["true", "false"])
async def test_startup_names_the_bridge_stream_setting_as_retired(
    value, monkeypatch, tmp_path, caplog
) -> None:
    log = _startup_log(monkeypatch, tmp_path, caplog, f"capture: {{stream: {value}}}")

    assert "sessionDefaults.capture.stream has no effect" in log


# --- mandatory records, strict evidence, and unsupported recorded settings ---


@pytest.mark.parametrize(
    ("capture", "fails"),
    [
        ({}, False),
        ({"required": True}, False),
        ({"requireFullEvidence": False}, False),
        ({"requireFullEvidence": True}, True),
        ({"required": True, "requireFullEvidence": True}, True),
    ],
)
async def test_only_full_evidence_makes_a_missing_file_fail_the_run(
    capture, fails, db, durable_gateway
) -> None:
    _store, maker = db
    provider = _provider(failures={"get_session_file_content": _error(404)})

    bundle = await _planned_capture(durable_gateway, provider, capture)

    assert bundle.optional_harvest_failed is True
    assert bool(bundle.resource_harvest_failure_class) is fails
    saved = await _saved(maker)
    assert RECOVERY_RECORDS <= set(saved)
    manifest = await _manifest(durable_gateway, saved)
    assert manifest["evidenceCompleteness"]["status"] == (
        "required_missing" if fails else "degraded"
    )


async def test_recorded_settings_without_an_effect_are_named_in_the_manifest(
    db, durable_gateway
) -> None:
    """A plan admitted by an older release still launches."""

    _store, maker = db
    recorded = {
        "required": False,
        "retentionDays": "90",
        "artifactClasses": ["events"],
        "snapshots": None,
    }
    await _planned_capture(durable_gateway, _provider(), recorded)

    saved = await _saved(maker)
    assert RECOVERY_RECORDS | {FINAL_SNAPSHOT} <= set(saved)
    assert _days_kept(saved[FINAL_SNAPSHOT]) == 30
    policy = (await _manifest(durable_gateway, saved))["capturePolicy"]
    assert policy["requested"] == recorded
    assert set(policy["ignored"]) == {"required", "retentionDays", "artifactClasses"}


# --- how long evidence is kept -----------------------------------------------


@pytest.mark.parametrize(
    ("capture", "optional", "journals", "recovery"),
    [
        ({}, 30, 7, 30),
        ({"retentionDays": 30}, 30, 7, 30),
        ({"retentionDays": 3}, 3, 3, 30),
        ({"retentionDays": 90}, 90, 7, 90),
        ({"retentionCeilingDays": 10}, 10, 7, 30),
        ({"retentionDays": 90, "retentionCeilingDays": 10}, 10, 7, 30),
        ({"retentionDays": 5, "retentionCeilingDays": 10}, 5, 5, 30),
    ],
)
async def test_retention_days_set_the_expiry_of_saved_evidence(
    capture, optional, journals, recovery, db, durable_gateway
) -> None:
    _store, maker = db
    await _planned_capture(durable_gateway, _provider(), capture)

    saved = await _saved(maker)
    kept = {kind: _days_kept(row) for kind, row in saved.items()}
    evidence = set(kept) - JOURNALS - RECOVERY_RECORDS
    assert {kept[kind] for kind in JOURNALS} == {journals}
    assert {kept[kind] for kind in RECOVERY_RECORDS} == {recovery}
    assert {kept[kind] for kind in evidence} == {optional}
    policy = (await _manifest(durable_gateway, saved))["capturePolicy"]
    assert policy["effective"]["retentionDays"] == optional
    limited = capture.get("retentionDays", 0) > capture.get(
        "retentionCeilingDays", 3650
    )
    assert ("retentionDays" in policy.get("ignored", {})) is limited


async def test_chosen_retention_survives_linking_and_unpinning(
    db, durable_gateway
) -> None:
    _store, maker = db
    await _planned_capture(durable_gateway, _provider(), {"retentionDays": 3})
    artifact_id = (await _saved(maker))[FINAL_SNAPSHOT].artifact_id
    principal = "service:omnigent-bridge"
    async with maker() as session:
        row = await session.get(TemporalArtifact, artifact_id)
        principal = row.created_by_principal or principal
        service = TemporalArtifactService(TemporalArtifactRepository(session))
        await service.link_artifact(
            artifact_id=artifact_id,
            principal=principal,
            execution_ref={
                "namespace": "default",
                "workflow_id": "mm:w1",
                "run_id": "run-1",
                "link_type": "output.summary",
            },
        )
    assert _days_kept((await _saved(maker))[FINAL_SNAPSHOT]) == 3

    async with maker() as session:
        service = TemporalArtifactService(TemporalArtifactRepository(session))
        await service.pin(artifact_id=artifact_id, principal=principal, reason="keep")
    assert _days_kept((await _saved(maker))[FINAL_SNAPSHOT]) is None

    async with maker() as session:
        service = TemporalArtifactService(TemporalArtifactRepository(session))
        await service.unpin(artifact_id=artifact_id, principal=principal)
    assert _days_kept((await _saved(maker))[FINAL_SNAPSHOT]) == 3


async def test_only_the_store_records_a_retention_period(db, durable_gateway) -> None:
    _store, maker = db
    async with maker() as session:
        service = TemporalArtifactService(TemporalArtifactRepository(session))
        for period in (0, True, "3"):
            with pytest.raises(TemporalArtifactValidationError):
                await service.create(principal="user-1", retention_days=period)
        with pytest.raises(TemporalArtifactValidationError):
            await service.create(
                principal="user-1", metadata_json={"retention_days": 3650}
            )


async def test_a_gateway_without_expiry_accepts_a_retention_period(tmp_path) -> None:
    gateway = LocalOmnigentArtifactGateway(root=tmp_path / "local")
    bundle = await _planned_capture(gateway, _provider(), {"retentionDays": 3})

    assert await gateway.read_text(bundle.capture_manifest_ref)


# --- disabled conversation evidence never licenses a deletion ----------------


@pytest.mark.parametrize(
    ("capture", "children", "missing"),
    [
        ({"snapshots": False}, {}, "snapshots_capture_disabled"),
        (
            {"childSessions": False},
            {"child-1": []},
            "childSessions_capture_disabled",
        ),
        ({"childSessions": False}, {}, None),
        ({"workspaceDiffs": False}, {}, None),
    ],
)
async def test_cancelled_session_is_kept_when_its_conversation_is_not_saved(
    capture, children, missing, db, durable_gateway, monkeypatch
) -> None:
    store, maker = db
    provider = _Omnigent(children=children)
    await _cancel_run(
        monkeypatch,
        provider,
        durable_gateway,
        store,
        capture=capture,
        step=AgentRuntimeStepExecutionLaunch(
            workflowId="mm:w1",
            runId="run-1",
            logicalStepId="implement",
            executionOrdinal=1,
            stepExecutionId="mm:w1:run-1:implement:execution:1",
            runtimeContextPolicy="fresh_agent_run",
        ),
    )

    row = await _row(maker)
    assert row.status == "canceled"
    assert provider.deletions == (0 if missing else 1)
    receipt = row.metadata_["capture_receipt"]
    assert receipt["missingEvidence"] == ([missing] if missing else [])
