"""Router tests for the Omnigent Bridge Session API Facade.

MM-1155 (source: MM-1140): the public session routes are exposed at the
configured mount path, POST /v1/sessions validates operator admission and the
referenced workflow, and bridge failure classes map onto HTTP status codes.
"""

from __future__ import annotations

import importlib
from time import monotonic
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from api_service.api.routers.omnigent_bridge import (
    OMNIGENT_BRIDGE_MOUNT_PATH,
    _get_bridge_proxy,
    _get_bridge_store,
    _get_execution_service,
    _get_launch_default_agent_selection,
    _reconcile_facade_mutation,
    _require_bridge_enabled,
    get_capability_registry,
    router,
)
from api_service.auth_providers import get_instance_access, instance_operator_principal
from moonmind.omnigent.bridge_config import (
    HOST_PROTOCOL_MODE_EMBEDDED,
    HOST_PROTOCOL_MODE_PROXY,
    BridgeConfigError,
    parse_bridge_config,
)
from moonmind.omnigent.bridge_proxy import (
    BridgeSessionEventRequest,
    OmnigentBridgeError,
)
from moonmind.omnigent.control_plane.records import ControlPlaneOutcome
from moonmind.omnigent.control_plane.turn_sources import TurnSource
from moonmind.omnigent.effective_capabilities import CAPABILITY_NAMES
from moonmind.security.operator_admission import OperatorAdmission

_USER_ID = uuid4()

_CREATE_PATH = f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions"
_AGENTS_PATH = f"{OMNIGENT_BRIDGE_MOUNT_PATH}/api/agents"
_HOSTS_PATH = f"{OMNIGENT_BRIDGE_MOUNT_PATH}/api/hosts"
_READINESS_PATH = f"{OMNIGENT_BRIDGE_MOUNT_PATH}/readiness"
_EVENTS_PATH = f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/sess-77/events"
_ELICITATION_RESOLVE_PATH = (
    f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/sess-77/elicitations/el-1/resolve"
)

# Sentinel so ``_FakeProxy(session_owner=None)`` can distinguish "no owner
# bound" from "use the default mm:w1 owner".
_UNSET = object()


@pytest.mark.asyncio
async def test_ambiguous_stop_reconciles_terminal_provider_state_without_repost(
    monkeypatch,
) -> None:
    store = SimpleNamespace(get_lifecycle_event_metadata=AsyncMock(return_value=None))
    facade = SimpleNamespace(
        get_session=AsyncMock(return_value={"id": "sess-77", "status": "stopped"})
    )
    recorded = AsyncMock(return_value="2026-08-09T00:00:00+00:00")
    module = importlib.import_module("api_service.api.routers.omnigent_bridge")
    monkeypatch.setattr(module, "_record_facade_mutation_audit", recorded)
    row = SimpleNamespace(idempotency_key="bridge-key")
    scan = SimpleNamespace(audit_metadata=lambda: {}, payload_digest="sha256:payload")

    result = await _reconcile_facade_mutation(
        store=store,
        row=row,
        facade=facade,
        control_type="stop",
        idempotency_key="request-key",
        provider_session_id="sess-77",
        chat_binding_id="binding-1",
        actor="user-1",
        scan_evidence=scan,
    )

    assert result == {"id": "binding-1", "status": "stopped", "reconciled": True}
    facade.get_session.assert_awaited_once_with("sess-77")
    recorded.assert_awaited_once()


@pytest.mark.asyncio
async def test_ambiguous_message_is_not_reposted_without_provider_evidence() -> None:
    store = SimpleNamespace(get_lifecycle_event_metadata=AsyncMock(return_value=None))
    facade = SimpleNamespace(get_session=AsyncMock())

    result = await _reconcile_facade_mutation(
        store=store,
        row=SimpleNamespace(idempotency_key="bridge-key"),
        facade=facade,
        control_type="message",
        idempotency_key="request-key",
        provider_session_id="sess-77",
        chat_binding_id="binding-1",
        actor="user-1",
        scan_evidence=SimpleNamespace(),
    )

    assert result is None
    facade.get_session.assert_not_awaited()


@pytest.fixture(autouse=True)
def _controlled_bridge_policy_authority(monkeypatch):
    """Use the existing persisted policy authority for isolated route tests."""

    module = importlib.import_module("api_service.api.routers.omnigent_bridge")

    policy_authority = {
        "policyRef": "omnigent-codex@1",
        "policyDigest": "sha256:durable-policy",
        "snapshotRef": "omnigent-policy:sha256:durable-snapshot",
        "validation": {"valid": True, "diagnostics": []},
        "boundaries": {
            "host": {
                "serverImageRef": "registry.test/server@sha256:" + "1" * 64,
                "hostImageRef": "registry.test/host@sha256:" + "2" * 64,
            }
        },
    }

    monkeypatch.setattr(
        module,
        "_resolve_bridge_policy_authority",
        AsyncMock(return_value=policy_authority),
    )


def test_readiness_reports_selected_mode_and_conformance_state(monkeypatch) -> None:
    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.example.test")
    # Native-UI serving readiness follows the enable controls, not the server
    # image identity: the default mutable ``latest`` image is ready.
    monkeypatch.delenv("OMNIGENT_NATIVE_UI_VERSION", raising=False)
    monkeypatch.delenv("OMNIGENT_NATIVE_UI_ENABLED", raising=False)
    monkeypatch.setenv(
        "OMNIGENT_IMAGE_REF", "ghcr.io/omnigent-ai/omnigent-server:latest"
    )
    app = FastAPI()
    app.include_router(router, prefix=OMNIGENT_BRIDGE_MOUNT_PATH)
    app.dependency_overrides[get_instance_access] = _mock_user
    client = TestClient(app)

    response = client.get(_READINESS_PATH)

    assert response.status_code == 200
    assert response.json()["selectedMode"] == "upstream_omnigent_server_proxy"
    assert response.json()["protocolProfile"] == "omnigent.server.v1"
    assert response.json()["conformanceState"] == "ready"
    diagnostics = response.json()["compatibilityDiagnostics"]
    assert diagnostics["bridgeMode"] == "upstream_omnigent_server_proxy"
    assert diagnostics["compatibilityProfile"] == "omnigent.server.v1"
    assert diagnostics["rollbackRecommendation"] is None
    assert [row["hostMode"] for row in diagnostics["supportMatrix"]] == [
        "on_demand_docker",
    ]
    assert diagnostics["policyAuthority"] == {
        "policyRef": "omnigent-codex@1",
        "policyDigest": "sha256:durable-policy",
        "policySnapshotRef": "omnigent-policy:sha256:durable-snapshot",
        "validation": {"valid": True, "diagnostics": []},
    }
    # Native Omnigent UI serving readiness (MoonLadderStudios/MoonMind#3638).
    native_ui = diagnostics["nativeUi"]
    assert native_ui["servingEnabled"] is True
    assert native_ui["ready"] is True
    assert native_ui["reason"] is None
    assert native_ui["compatibilityVersion"] == "1"
    # Build identity is provenance (``serverImage``), not a serving gate.
    assert "reportedVersion" not in native_ui
    assert "supportedVersions" not in native_ui
    assert native_ui["credentialSeparation"] is True
    assert native_ui["directUpstreamBrowserExposure"] is False
    assert native_ui["scopedRoutes"]["uiMountPath"] == (
        "/omnigent-ui/workflow-chat/{chatBindingId}"
    )


def test_embedded_readiness_selection_is_retired() -> None:
    # Retired (#3955): an enabled embedded selection fails fast with the proxy
    # alternative instead of rendering evidence-gated readiness. The enabled
    # bridge reports the proxy-only topology.
    with pytest.raises(BridgeConfigError, match="3955"):
        parse_bridge_config(
            {
                "compatibility": {"hostProtocolMode": HOST_PROTOCOL_MODE_EMBEDDED},
                "hostConnection": {
                    "embedded": {
                        "proxyConformanceEvidenceRef": "arbitrary",
                        "liveSmokeEvidenceRef": "missing",
                        "hostAuthConformanceEvidenceRef": "unauthorized",
                    }
                },
            }
        )
    readiness = parse_bridge_config({}).readiness()
    assert readiness["selectedMode"] == HOST_PROTOCOL_MODE_PROXY
    assert readiness["evidenceRefs"] == {}


def _fake_store_dependency() -> "_FakeStore":
    """Return a store instance for ``dependency_overrides``.

    Binding ``_FakeStore`` itself would let FastAPI introspect ``__init__`` and
    deep-copy the sentinel ``owner`` default, breaking the owner identity check.
    """
    return _FakeStore()


def _mock_user(request: Request):
    request.state.operator_admitted_at = monotonic()
    return OperatorAdmission(via="loopback")


class _FakeService:
    def __init__(self, owner_id: Any) -> None:
        self._owner_id = owner_id

    async def describe_execution(self, workflow_id: str):
        return SimpleNamespace(owner_id=self._owner_id)


class _FakeProxy:
    def __init__(self, *, session_owner: Any | None = _UNSET) -> None:
        self.created: list[dict[str, Any]] = []
        self.posted_events: list[dict[str, Any]] = []
        self.resolved_elicitations: list[dict[str, Any]] = []
        self.resource_calls: list[tuple[str, str, str | None]] = []
        self.attached: list[str] = []
        self.deleted: list[str] = []
        self.create_error: OmnigentBridgeError | None = None
        self.stream_error: OmnigentBridgeError | None = None
        self.resolve_elicitation_error: OmnigentBridgeError | None = None
        # By default a read resolves to the mm:w1 owner used across the tests;
        # pass ``session_owner=None`` to simulate a session the bridge does not
        # own, or an explicit binding to simulate a foreign owner.
        self._session_owner = (
            SimpleNamespace(workflow_id="mm:w1", agent_run_id="ar-1")
            if session_owner is _UNSET
            else session_owner
        )

    async def create_session(
        self, *, request, binding, default_agent_override=None
    ):
        if self.create_error is not None:
            raise self.create_error
        self.created.append(
            {
                "binding": binding,
                "request": request,
                "default_agent_override": default_agent_override,
            }
        )
        return {"id": "sess-1", "status": "running", "moonmind": {"reused": False}}

    async def get_session_owner(self, session_id: str):
        return self._session_owner

    async def get_session(self, session_id: str):
        return {"id": session_id, "status": "completed"}

    async def attach_session(self, *, session_id: str, binding):
        self.attached.append(session_id)
        return {"id": session_id, "moonmind": {"reused": True}}

    async def delete_session(self, session_id: str):
        self.deleted.append(session_id)
        return {"ok": True}

    async def stop_session(self, session_id: str):
        return await self.post_event(
            session_id=session_id,
            event=BridgeSessionEventRequest(type="stop"),
        )

    async def stream_events(self, session_id: str, *, after: int = 0):
        assert after == 0
        if self.stream_error is not None:
            raise self.stream_error
        yield {"type": "response.completed", "session": {"status": "completed"}}

    async def post_event(self, *, session_id: str, event, actor=None):
        self.posted_events.append({"session_id": session_id, "event": event})
        return {"ok": True, "type": event.type}

    async def resolve_elicitation(
        self,
        *,
        session_id: str,
        elicitation_id: str,
        payload,
        actor=None,
    ):
        self.resolved_elicitations.append(
            {
                "session_id": session_id,
                "elicitation_id": elicitation_id,
                "payload": payload,
            }
        )
        if self.resolve_elicitation_error is not None:
            raise self.resolve_elicitation_error
        return {"ok": True, "elicitationId": elicitation_id}

    async def list_agents(self):
        return [{"id": "agent-1", "name": "codex"}]

    async def list_hosts(self):
        return [{"id": "host-profile-bound", "status": "ready"}]

    async def get_resource(self, operation, session_id, value=None):
        self.resource_calls.append((operation, session_id, value))
        if operation in {"workspace_file", "workspace_diff", "session_file"}:
            return b"content"
        return {"files": [{"path": "src/main.py"}]}


class _FakeStore:
    def __init__(
        self,
        *,
        owner: Any | None = _UNSET,
        rows: list[Any] | None = None,
        session_overrides: dict[str, Any] | None = None,
    ) -> None:
        self._owner = (
            SimpleNamespace(workflow_id="mm:w1", agent_run_id="ar-1")
            if owner is _UNSET
            else owner
        )
        self._rows = (
            rows
            if rows is not None
            else [
                SimpleNamespace(
                    event_id="evt-1",
                    bridge_session_id="brs-1",
                    sequence=1,
                    timestamp=SimpleNamespace(
                        isoformat=lambda: "2026-07-09T00:00:00+00:00"
                    ),
                    direction="host_to_moonmind",
                    event_type="response.delta",
                    normalized_status="running",
                    text_preview="hello from bridge",
                    artifact_ref=None,
                    metadata_={"responseId": "resp-1"},
                )
            ]
        )
        self._session_overrides = session_overrides or {}
        self.active_modes: dict[str, int] = {}
        self.appended_events: list[dict[str, Any]] = []
        self.lifecycle_events: list[dict[str, Any]] = []
        self.claims: set[str] = set()
        self.canonical_claims: list[dict[str, Any]] = []
        self.canonical_settlements: list[dict[str, Any]] = []
        self.page_reads: list[int] = []
        self.session_reads = 0

    async def active_host_protocol_modes(self, *, exclude_idempotency_key=None):
        self.excluded_idempotency_key = exclude_idempotency_key
        return self.active_modes

    async def get_bridge_session_owner(self, bridge_session_id: str):
        return self._owner

    async def list_events(self, bridge_session_id: str):
        return self._rows

    async def list_event_page(self, bridge_session_id: str, *, after: int, limit: int):
        self.page_reads.append(after)
        rows = [row for row in self._rows if row.sequence > after]
        return SimpleNamespace(
            rows=rows[:limit],
            has_more=len(rows) > limit,
            latest_sequence=max((row.sequence for row in self._rows), default=0),
            earliest_sequence=min((row.sequence for row in self._rows), default=None),
            session_status=self._session().status,
        )

    async def list_event_tail_page(
        self, bridge_session_id: str, *, before: int | None, limit: int
    ):
        rows = [row for row in self._rows if before is None or row.sequence < before]
        rows = rows[-limit:]
        latest = max((row.sequence for row in self._rows), default=0)
        delivered = rows[-1].sequence if rows else (before or latest + 1) - 1
        return SimpleNamespace(
            rows=rows,
            has_more=delivered < latest,
            latest_sequence=latest,
            earliest_sequence=min((row.sequence for row in self._rows), default=None),
            session_status=self._session().status,
        )

    async def get_bridge_session(self, bridge_session_id: str):
        self.session_reads += 1
        return self._session()

    async def get_session_by_provider_session_id(self, session_id: str):
        return self._session() if session_id == "sess-77" else None

    async def claim_canonical_turn_command(
        self,
        *,
        row: Any,
        command_type: str,
        turn_source: Any,
        idempotency_key: str,
        payload_digest: str,
        actor_principal: str | None = None,
    ):
        """Record the canonical turn claim every mutation must make (#3707)."""

        self.canonical_claims.append(
            {
                "commandType": command_type,
                "turnSource": getattr(turn_source, "value", turn_source),
                "idempotencyKey": idempotency_key,
                "payloadDigest": payload_digest,
                "actorPrincipal": actor_principal,
            }
        )
        return SimpleNamespace(
            outcome=ControlPlaneOutcome.APPLIED,
            owns_delivery=True,
            session_id="oms-77",
            turn_attempt_id=f"ota-{len(self.canonical_claims)}",
            command_id=f"ocm-{len(self.canonical_claims)}",
            idempotency_key=idempotency_key,
        )

    async def settle_canonical_turn_command(
        self,
        *,
        workflow_id: str,
        idempotency_key: str,
        outcome: Any,
        provider_receipt_id: str | None = None,
        result_ref: str | None = None,
    ):
        self.canonical_settlements.append(
            {
                "workflowId": workflow_id,
                "idempotencyKey": idempotency_key,
                "outcome": outcome,
            }
        )
        return outcome

    async def get_session_by_chat_binding_id(self, chat_binding_id: str):
        return self._session() if chat_binding_id == "chatb-77" else None

    async def claim_lifecycle_event(
        self,
        idempotency_key: str,
        *,
        event_type: str,
        event_identity: str,
        summary: str,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        if event_identity in self.claims:
            return False
        self.claims.add(event_identity)
        self.lifecycle_events.append(
            {"event_identity": event_identity, "metadata": metadata or {}}
        )
        return True

    async def record_lifecycle_event(
        self,
        idempotency_key: str,
        *,
        event_type: str,
        event_identity: str,
        summary: str,
        metadata: dict[str, Any] | None = None,
    ):
        self.lifecycle_events.append(
            {"event_identity": event_identity, "metadata": metadata or {}}
        )
        return self._session()

    async def get_lifecycle_event_metadata(
        self, idempotency_key: str, *, event_identity: str
    ) -> dict[str, Any] | None:
        for event in reversed(self.lifecycle_events):
            if event["event_identity"] == event_identity:
                return dict(event["metadata"])
        return None

    async def append_events(self, bridge_session_id: str, events: list[dict[str, Any]]):
        assert bridge_session_id == "brs-1"
        self.appended_events.extend(events)

    def _session(self):
        capabilities = {name: True for name in CAPABILITY_NAMES}
        terminal_status = next(
            (
                row.normalized_status
                for row in reversed(self._rows)
                if row.normalized_status
                in {"completed", "failed", "canceled", "timed_out"}
            ),
            None,
        )
        values = dict(
            bridge_session_id="brs-1",
            chat_binding_id="chatb-77",
            moonmind_workflow_id=getattr(self._owner, "workflow_id", ""),
            moonmind_run_id="run-1",
            moonmind_agent_run_id=getattr(self._owner, "agent_run_id", ""),
            step_execution_id="step-1",
            idempotency_key="idem-1",
            status=terminal_status or "active",
            compatibility_profile="omnigent.server.v1",
            provider_profile_id="profile-1",
            credential_generation=4,
            host_binding_ref="host-ref",
            omnigent_host_id="host-ref",
            omnigent_session_id="sess-77",
            terminal_refs={},
            effective_launch_snapshot_json={
                "executionProfileRef": "agent-profile://p/versions/7",
                "executionProfileDigest": "sha256:agent",
                "launchPolicyRef": "policy://launch/3",
                "snapshotRef": "artifact://launch",
                "policyAuthority": {
                    "snapshotRef": "artifact://policy",
                    "policyDigest": "sha256:policy",
                },
            },
            metadata_={
                "callerAuthorities": {"operator": capabilities},
                "capabilityAuthority": {
                    "fresh": True,
                    "providerProfileGeneration": 4,
                    "upstream": capabilities,
                    "agentProfile": capabilities,
                    "launchPolicy": capabilities,
                    "state": {"sessionEpoch": 2, "capabilities": capabilities},
                },
            },
            diagnostics_ref=None,
            capture_manifest_ref=None,
            initial_snapshot_ref=None,
            final_snapshot_ref=None,
            raw_events_ref=None,
            normalized_events_ref=None,
            external_state_ref=None,
        )
        values.update(self._session_overrides)
        return SimpleNamespace(**values)

    async def resolve_projection_session(self, **kwargs):
        if self._owner is None:
            return None
        return self._session()


def _build(
    *,
    owner_id: Any = _USER_ID,
    caller: Any | None = None,
    proxy: _FakeProxy | None = None,
    store: _FakeStore | None = None,
    config: Any | None = None,
    registry: Any | None = None,
) -> tuple[TestClient, _FakeProxy, _FakeStore]:
    app = FastAPI()
    app.include_router(router, prefix=OMNIGENT_BRIDGE_MOUNT_PATH)
    proxy = proxy or _FakeProxy()
    store = store or _FakeStore()
    app.dependency_overrides[get_instance_access] = (
        _mock_user if caller is None else lambda: caller
    )
    app.dependency_overrides[_get_execution_service] = lambda: _FakeService(owner_id)
    app.dependency_overrides[_get_bridge_proxy] = lambda: proxy
    app.dependency_overrides[_get_bridge_store] = lambda: store
    app.dependency_overrides[_get_launch_default_agent_selection] = lambda: None
    if registry is not None:
        app.dependency_overrides[get_capability_registry] = lambda: registry
    if config is not None:
        app.dependency_overrides[_require_bridge_enabled] = lambda: config
        if config.host_protocol_mode == HOST_PROTOCOL_MODE_EMBEDDED:
            app.dependency_overrides[_get_bridge_proxy] = lambda: None
    return TestClient(app), proxy, store


def _create_body(**overrides: Any) -> dict[str, Any]:
    body = {
        "agent_id": "agent-1",
        "host_type": "managed",
        "workspace": "https://github.com/org/repo#main",
        "labels": {
            "moonmind.workflow_id": "mm:w1",
            "moonmind.idempotency_key": "idem-1",
            "moonmind.correlation_id": "corr-1",
        },
    }
    body.update(overrides)
    return body


def test_create_session_success_at_mount_path() -> None:
    client, proxy, _ = _build()
    resp = client.post(_CREATE_PATH, json=_create_body())
    assert resp.status_code == 200
    assert resp.json()["id"] == "sess-1"
    assert len(proxy.created) == 1
    binding = proxy.created[0]["binding"]
    assert binding.workflow_id == "mm:w1"
    assert binding.idempotency_key == "idem-1"
    assert binding.correlation_id == "corr-1"


def test_instance_operator_can_create_control_and_read_retained_session() -> None:
    client, proxy, store = _build(owner_id="retained-owner")
    metadata = store._session().metadata_
    metadata["callerAuthorities"] = {
        instance_operator_principal(): {name: True for name in CAPABILITY_NAMES}
    }
    store._session_overrides["metadata_"] = metadata
    client.app.dependency_overrides[get_instance_access] = lambda: OperatorAdmission(
        via="trusted_ingress"
    )

    created = client.post(_CREATE_PATH, json=_create_body())
    assert created.status_code == 200, created.text
    projected = client.get(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/events"
    )
    assert projected.status_code == 200, projected.text
    controlled = client.post(_EVENTS_PATH, json={"type": "stop"})
    assert controlled.status_code == 200, controlled.text
    assert len(proxy.created) == 1
    assert len(proxy.posted_events) == 1


def test_create_session_blocks_mode_transition_with_active_other_mode() -> None:
    store = _FakeStore()
    store.active_modes = {HOST_PROTOCOL_MODE_EMBEDDED: 2, "unknown": 1}
    client, proxy, _ = _build(store=store)

    response = client.post(_CREATE_PATH, json=_create_body())

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "omnigent_bridge_mode_transition_blocked",
        "message": (
            "The configured Omnigent host protocol mode cannot take ownership "
            "while active sessions belong to another or an unknown mode. Drain "
            "or terminalize those sessions first."
        ),
        "selectedMode": "upstream_omnigent_server_proxy",
        "activeSessionModes": {
            HOST_PROTOCOL_MODE_EMBEDDED: 2,
            "unknown": 1,
        },
    }
    assert not proxy.created
    assert store.excluded_idempotency_key == "idem-1"


def test_create_session_requires_idempotency_label() -> None:
    client, _, _ = _build()
    body = _create_body(labels={"moonmind.workflow_id": "mm:w1"})
    resp = client.post(_CREATE_PATH, json=body)
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "user_error"


def test_create_session_requires_workflow_label() -> None:
    client, _, _ = _build()
    body = _create_body(labels={"moonmind.idempotency_key": "idem-1"})
    resp = client.post(_CREATE_PATH, json=body)
    assert resp.status_code == 400


def test_create_session_denies_unadmitted_caller() -> None:
    client, proxy, _ = _build(caller=SimpleNamespace(id=_USER_ID, is_superuser=False))
    resp = client.post(_CREATE_PATH, json=_create_body())
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "workflow_ownership_denied"
    assert not proxy.created


def test_create_session_maps_user_error_to_400() -> None:
    proxy = _FakeProxy()
    proxy.create_error = OmnigentBridgeError("bad host", failure_class="user_error")
    client, _, _ = _build(proxy=proxy)
    resp = client.post(_CREATE_PATH, json=_create_body())
    assert resp.status_code == 400
    assert resp.json()["detail"]["message"] == "bad host"


def test_create_session_maps_integration_error_to_502() -> None:
    proxy = _FakeProxy()
    proxy.create_error = OmnigentBridgeError(
        "upstream down", failure_class="integration_error"
    )
    client, _, _ = _build(proxy=proxy)
    resp = client.post(_CREATE_PATH, json=_create_body())
    assert resp.status_code == 502


def test_get_session_returns_snapshot_for_operator() -> None:
    client, _, _ = _build()
    resp = client.get(f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/sess-77")
    assert resp.status_code == 200
    assert resp.json() == {"id": "sess-77", "status": "completed"}


def test_get_session_unknown_session_is_not_found() -> None:
    # A provider session id the bridge does not own is never proxied upstream.
    proxy = _FakeProxy(session_owner=None)
    client, _, _ = _build(proxy=proxy)
    resp = client.get(f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/sess-unknown")
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "omnigent_bridge_session_unknown"


def test_get_session_denies_unadmitted_caller() -> None:
    # Retained person ownership does not admit a caller to the operator surface,
    # and the refusal does not say that the session exists.
    client, _, _ = _build(caller=SimpleNamespace(id=_USER_ID, is_superuser=False))
    resp = client.get(f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/sess-77")
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "omnigent_bridge_session_unknown"


def test_list_agents_returns_catalog() -> None:
    client, _, _ = _build()
    resp = client.get(_AGENTS_PATH)
    assert resp.status_code == 200
    assert resp.json() == [{"id": "agent-1", "name": "codex"}]


@pytest.mark.parametrize("alias", ["agentId", "agent_id"])
def test_list_agents_accepts_upstream_identifier_aliases(alias: str) -> None:
    class _AliasedAgentProxy(_FakeProxy):
        async def list_agents(self):
            return [{alias: "agent-1", "name": "codex"}]

    client, _, _ = _build(proxy=_AliasedAgentProxy())

    response = client.get(_AGENTS_PATH)

    assert response.status_code == 200
    assert response.json()[0]["id"] == "agent-1"


def test_list_hosts_returns_bounded_profile_discovery() -> None:
    client, _, _ = _build()
    resp = client.get(_HOSTS_PATH)
    assert resp.status_code == 200
    host = resp.json()[0]
    assert host["id"] == "host-profile-bound"
    assert host["status"] == "ready"
    diagnostics = host["compatibilityDiagnostics"]
    assert diagnostics["lifecycleState"] == "ready"
    assert diagnostics["bridgeMode"] == "upstream_omnigent_server_proxy"


def test_resource_route_authorizes_before_proxying() -> None:
    client, proxy, _ = _build()
    path = (
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/sess-77/resources/"
        "environments/default/filesystem/src/main.py"
    )
    resp = client.get(path)
    assert resp.status_code == 200
    assert resp.content == b"content"
    assert proxy.resource_calls == [("workspace_file", "sess-77", "src/main.py")]


def test_resource_route_rejects_unknown_session_without_proxying() -> None:
    proxy = _FakeProxy(session_owner=None)
    client, _, _ = _build(proxy=proxy)
    resp = client.get(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/unknown/resources/files"
    )
    assert resp.status_code == 404
    assert proxy.resource_calls == []


def test_attach_reconciles_existing_provider_session() -> None:
    client, proxy, _ = _build()
    resp = client.post(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/sess-77/attach",
        json=_create_body(),
    )
    assert resp.status_code == 200
    assert proxy.attached == ["sess-77"]


def test_delete_authorizes_and_delegates() -> None:
    registry = SimpleNamespace(
        revoke_scope=Mock(return_value=["cap-1"]),
        has_live_session_authority=Mock(return_value=True),
    )
    client, proxy, store = _build(registry=registry)
    resp = client.delete(f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/sess-77")
    assert resp.status_code == 200
    assert proxy.deleted == ["sess-77"]
    registry.revoke_scope.assert_called_once_with(
        run_id="run-1",
        host_id="host-ref",
        session_id="sess-77",
        step_id="step-1",
    )
    assert store.appended_events[0]["metadata"] == {
        "revokedCount": 1,
        "reason": "session_deleted",
    }


def test_delete_blocks_host_mutation_when_retrieval_authority_is_unresolved() -> None:
    store = _FakeStore()
    store.get_session_by_provider_session_id = AsyncMock(return_value=None)
    registry = SimpleNamespace(
        revoke_scope=Mock(return_value=[]),
        has_live_session_authority=Mock(return_value=True),
    )
    client, proxy, _ = _build(store=store, registry=registry)

    response = client.delete(f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/sess-77")

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == (
        "omnigent_retrieval_authority_unresolved"
    )
    assert proxy.deleted == []
    registry.revoke_scope.assert_not_called()


def test_delete_proceeds_when_session_owns_no_live_retrieval_authority() -> None:
    """An unscopable session with no live capability must not block cleanup."""
    store = _FakeStore()
    store.get_session_by_provider_session_id = AsyncMock(return_value=None)
    registry = SimpleNamespace(
        revoke_scope=Mock(return_value=[]),
        has_live_session_authority=Mock(return_value=False),
    )
    client, proxy, _ = _build(store=store, registry=registry)

    response = client.delete(f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/sess-77")

    assert response.status_code == 200
    assert proxy.deleted == ["sess-77"]
    registry.revoke_scope.assert_not_called()


def test_provider_stream_authorizes_and_proxies_sse() -> None:
    client, _, _ = _build()
    resp = client.get(f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/sess-77/stream")
    assert resp.status_code == 200
    assert '"type":"response.completed"' in resp.text
    assert "id:" not in resp.text


@pytest.mark.parametrize("admitted", [True, False])
def test_live_side_chat_reaches_only_callers_who_may_read_the_session(
    admitted: bool,
) -> None:
    from tests.helpers.omnigent_informational_frames import (
        SIDE_CHAT_ANSWER,
        SIDE_CHAT_QUESTION,
        side_chat_frame,
    )

    opened: list[str] = []

    class SideChatProxy(_FakeProxy):
        async def stream_events(self, session_id: str, *, after: int = 0):
            opened.append(session_id)
            yield side_chat_frame()

    proxy = SideChatProxy() if admitted else SideChatProxy(session_owner=None)
    client, _, _ = _build(proxy=proxy)
    response = client.get(f"{_CREATE_PATH}/sess-77/stream")

    assert response.status_code == (200 if admitted else 404)
    assert opened == (["sess-77"] if admitted else [])
    assert (SIDE_CHAT_ANSWER in response.text) is admitted
    assert (SIDE_CHAT_QUESTION in response.text) is admitted


@pytest.mark.parametrize(
    "method,suffix,body",
    [
        ("GET", "", None),
        ("GET", "/stream", None),
        ("POST", "/events", {"type": "message"}),
        ("DELETE", "", None),
    ],
)
@pytest.mark.parametrize("lookup_failure", ["unavailable", "ambiguous"])
def test_session_metadata_failure_never_falls_back_to_current_proxy(
    method, suffix, body, lookup_failure
) -> None:
    from moonmind.omnigent.bridge_store import BridgeProjectionAmbiguousError

    store = _FakeStore()
    failure = (
        BridgeProjectionAmbiguousError
        if lookup_failure == "ambiguous"
        else RuntimeError
    )
    store.get_session_by_provider_session_id = AsyncMock(
        side_effect=failure("private store detail")
    )
    client, proxy, _ = _build(store=store)
    proxy.get_session_owner = AsyncMock(wraps=proxy.get_session_owner)
    response = client.request(method, f"{_CREATE_PATH}/sess-77{suffix}", json=body)
    assert response.status_code == (404 if lookup_failure == "ambiguous" else 503)
    assert response.json()["detail"]["code"] == (
        "omnigent_bridge_session_unknown"
        if lookup_failure == "ambiguous"
        else "omnigent_bridge_session_metadata_unavailable"
    )
    assert "private store detail" not in response.text
    proxy.get_session_owner.assert_not_awaited()
    assert proxy.posted_events == []
    assert proxy.deleted == []


@pytest.mark.parametrize(
    "late_event", [False, True], ids=["retained", "late-publication"]
)
def test_embedded_stream_emits_durable_sse_cursor_and_resumes(late_event: bool) -> None:
    store = _FakeStore(
        session_overrides={
            "status": "completed",
            "metadata_": {"hostProtocolMode": HOST_PROTOCOL_MODE_EMBEDDED},
        },
    )
    store._rows[0].sequence = 5
    list_page = store.list_event_page

    async def page_with_late_publication(bridge_session_id, *, after, limit):
        if late_event and after == 5 and limit == 1 and len(store._rows) == 1:
            last = SimpleNamespace(**vars(store._rows[0]))
            last.sequence = 6
            last.event_id = "evt-late"
            last.text_preview = "confirmed after terminal observation"
            store._rows.append(last)
        return await list_page(bridge_session_id, after=after, limit=limit)

    store.list_event_page = AsyncMock(side_effect=page_with_late_publication)
    client, proxy, _ = _build(store=store)
    proxy.stream_events = Mock(side_effect=AssertionError("retired stream was proxied"))

    response = client.get(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/sess-77/stream",
        headers={"Last-Event-ID": "4"},
    )

    assert response.status_code == 200
    expected_cursors = [4, 5, 5, 6] if late_event else [4, 5]
    assert [
        call.kwargs["after"] for call in store.list_event_page.call_args_list
    ] == expected_cursors
    proxy.stream_events.assert_not_called()
    terminal_sequence = 6 if late_event else 5
    assert response.text.count(f"id: {terminal_sequence}\n") == 2
    assert '"type":"response.delta"' in response.text
    assert '"type":"terminal"' in response.text
    if late_event:
        assert "confirmed after terminal observation" in response.text


def test_provider_stream_encodes_async_failure_without_disclosing_details() -> None:
    proxy = _FakeProxy()
    proxy.stream_error = OmnigentBridgeError(
        "upstream unavailable",
        failure_class="integration_error",
        status_code=502,
        code="omnigent_bridge_upstream_transport",
    )
    client, _, _ = _build(proxy=proxy)

    resp = client.get(f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/sess-77/stream")

    assert resp.status_code == 200
    assert "event: error" in resp.text
    assert "omnigent_bridge_upstream_transport" in resp.text
    assert "upstream unavailable" not in resp.text


@pytest.mark.parametrize(
    ("upstream_status", "expected_status"),
    [(401, 401), (403, 403), (404, 404), (409, 409), (429, 429),
     (500, 500), (502, 502), (504, 504)],
)
def test_owner_routes_preserve_bounded_http_and_sse_failure_contract(
    upstream_status: int, expected_status: int
) -> None:
    code = f"omnigent_bridge_upstream_{upstream_status}"
    proxy = _FakeProxy()
    proxy.create_error = OmnigentBridgeError(
        "credential-shaped Bearer secret must stay bounded",
        failure_class="integration_error",
        status_code=upstream_status,
        code=code,
    )
    create_client, _, _ = _build(proxy=proxy)
    http_response = create_client.post(_CREATE_PATH, json=_create_body())
    assert http_response.status_code == expected_status
    assert http_response.json()["detail"]["code"] == code

    proxy.create_error = None
    proxy.stream_error = OmnigentBridgeError(
        "credential-shaped Bearer secret must stay bounded",
        failure_class="integration_error",
        status_code=upstream_status,
        code=code,
    )
    sse_response = create_client.get(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/sess-77/stream"
    )
    assert sse_response.status_code == 200
    assert "event: error" in sse_response.text
    assert code in sse_response.text
    assert "Bearer secret" not in sse_response.text


def test_all_resource_route_classes_delegate() -> None:
    client, proxy, _ = _build()
    base = f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/sess-77/resources"
    paths = [
        f"{base}/environments/default/changes",
        f"{base}/environments/default/filesystem",
        f"{base}/environments/default/filesystem/src/main.py",
        f"{base}/environments/default/diff/src/main.py",
        f"{base}/files",
        f"{base}/files/file-1/content",
    ]
    for path in paths:
        assert client.get(path).status_code == 200
    assert [call[0] for call in proxy.resource_calls] == [
        "changed_files",
        "workspace_files",
        "workspace_file",
        "workspace_diff",
        "session_files",
        "session_file",
    ]


def test_all_id_bearing_route_classes_reject_unknown_owner() -> None:
    proxy = _FakeProxy(session_owner=None)
    client, _, _ = _build(proxy=proxy)
    base = f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/unknown"
    requests = [
        lambda: client.get(base),
        lambda: client.delete(base),
        lambda: client.post(f"{base}/events", json={"type": "interrupt"}),
        lambda: client.post(
            f"{base}/elicitations/el-1/resolve", json={"answer": "yes"}
        ),
        lambda: client.get(f"{base}/stream"),
        lambda: client.get(f"{base}/resources/environments/default/changes"),
        lambda: client.get(f"{base}/resources/environments/default/filesystem"),
        lambda: client.get(f"{base}/resources/environments/default/filesystem/a.txt"),
        lambda: client.get(f"{base}/resources/environments/default/diff/a.txt"),
        lambda: client.get(f"{base}/resources/files"),
        lambda: client.get(f"{base}/resources/files/file-1/content"),
    ]
    assert all(call().status_code == 404 for call in requests)
    assert proxy.attached == []
    assert proxy.deleted == []
    assert proxy.posted_events == []
    assert proxy.resolved_elicitations == []
    assert proxy.resource_calls == []


@pytest.mark.parametrize("resolution", ["deleted_binding", "ambiguous_binding"])
def test_all_owner_authorized_route_classes_fail_closed_before_upstream(
    resolution: str,
) -> None:
    """Deleted and ambiguous bindings share the non-enumerating API policy."""
    proxy = _FakeProxy(session_owner=None)
    client, _, _ = _build(proxy=proxy)
    base = f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/{resolution}"
    requests = (
        lambda: client.get(base),
        lambda: client.get(f"{base}/stream"),
        lambda: client.post(f"{base}/events", json={"type": "interrupt"}),
        lambda: client.delete(base),
        lambda: client.get(f"{base}/resources/environments/default/changes"),
        lambda: client.get(f"{base}/resources/files"),
    )

    responses = [request() for request in requests]

    assert {response.status_code for response in responses} == {404}
    assert all(
        response.json()["detail"]["code"] == "omnigent_bridge_session_unknown"
        for response in responses
    )
    assert proxy.posted_events == []
    assert proxy.deleted == []
    assert proxy.resource_calls == []


def test_duplicate_authorization_headers_never_survive_api_or_sse_failures() -> None:
    proxy = _FakeProxy(session_owner=None)
    client, _, _ = _build(proxy=proxy)
    secret_values = ("Bearer ghp_duplicate_one", "Bearer github_pat_duplicate_two")
    headers = [("Authorization", value) for value in secret_values]
    paths = (
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/unknown",
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/unknown/stream",
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/unknown/resources/files",
    )

    responses = [client.request("GET", path, headers=headers) for path in paths]

    assert {response.status_code for response in responses} == {404}
    serialized = "\n".join(response.text for response in responses)
    assert all(secret not in serialized for secret in secret_values)
    assert proxy.resource_calls == []


@pytest.mark.parametrize("binding_state", ["unknown", "deleted", "ambiguous"])
def test_every_id_route_non_enumerates_unresolvable_bindings_without_upstream(
    binding_state: str,
) -> None:
    """All unresolved durable-binding states share the no-upstream policy."""

    proxy = _FakeProxy(session_owner=None)
    client, _, _ = _build(proxy=proxy)
    base = f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/session-{binding_state}"
    calls = [
        lambda: client.get(base),
        lambda: client.delete(base),
        lambda: client.post(f"{base}/events", json={"type": "interrupt"}),
        lambda: client.post(
            f"{base}/elicitations/el-1/resolve", json={"answer": "yes"}
        ),
        lambda: client.get(f"{base}/stream"),
        lambda: client.get(f"{base}/resources/environments/default/changes"),
        lambda: client.get(f"{base}/resources/environments/default/filesystem"),
        lambda: client.get(f"{base}/resources/environments/default/filesystem/a.txt"),
        lambda: client.get(f"{base}/resources/environments/default/diff/a.txt"),
        lambda: client.get(f"{base}/resources/files"),
        lambda: client.get(f"{base}/resources/files/file-1/content"),
    ]
    responses = [call() for call in calls]
    assert {response.status_code for response in responses} == {404}
    assert {
        response.json()["detail"]["code"] for response in responses
    } == {"omnigent_bridge_session_unknown"}
    assert proxy.posted_events == []
    assert proxy.resolved_elicitations == []
    assert proxy.resource_calls == []
    assert proxy.deleted == []


def test_duplicate_authorization_headers_never_reach_upstream_or_response() -> None:
    proxy = _FakeProxy(session_owner=None)
    client, _, _ = _build(proxy=proxy)
    response = client.get(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/unknown/resources/files",
        headers=[
            ("Authorization", "Bearer user-jwt-secret-one"),
            ("Authorization", "Bearer user-jwt-secret-two"),
        ],
    )
    assert response.status_code == 404
    rendered = response.text
    assert "user-jwt-secret" not in rendered
    assert proxy.resource_calls == []


def test_post_event_authorizes_and_delegates() -> None:
    client, proxy, _ = _build()
    resp = client.post(_EVENTS_PATH, json={"type": "interrupt"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "type": "interrupt"}
    assert proxy.posted_events[0]["session_id"] == "sess-77"
    assert proxy.posted_events[0]["event"].type == "interrupt"


def test_post_event_unknown_session_is_not_found() -> None:
    proxy = _FakeProxy(session_owner=None)
    client, _, _ = _build(proxy=proxy)
    resp = client.post(_EVENTS_PATH, json={"type": "interrupt"})
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "omnigent_bridge_session_unknown"
    assert not proxy.posted_events


def test_resolve_elicitation_authorizes_and_delegates() -> None:
    store = _FakeStore()
    client, proxy, _ = _build(store=store)
    resp = client.post(_ELICITATION_RESOLVE_PATH, json={"answer": "yes"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "elicitationId": "el-1"}
    assert proxy.resolved_elicitations == [
        {
            "session_id": "sess-77",
            "elicitation_id": "el-1",
            "payload": {"answer": "yes"},
        }
    ]
    # The approval response is an ordinary canonical turn, not an independent
    # bridge authority (#3707 §1).
    assert [claim["turnSource"] for claim in store.canonical_claims] == [
        TurnSource.APPROVAL_RESPONSE.value
    ]
    assert store.canonical_claims[0]["idempotencyKey"] == (
        "elicitation:sess-77:el-1"
    )
    assert [
        settlement["outcome"] for settlement in store.canonical_settlements
    ] == [ControlPlaneOutcome.APPLIED]


def test_resolve_elicitation_parks_delivery_ambiguity_on_provider_failure() -> None:
    store = _FakeStore()
    client, proxy, _ = _build(store=store)
    proxy.resolve_elicitation_error = OmnigentBridgeError(
        "upstream unavailable", status_code=502
    )

    resp = client.post(_ELICITATION_RESOLVE_PATH, json={"answer": "yes"})

    assert resp.status_code == 502
    assert [
        settlement["outcome"] for settlement in store.canonical_settlements
    ] == [ControlPlaneOutcome.DELIVERY_UNKNOWN]


def test_resolve_elicitation_reports_structured_error_when_mode_has_no_facade() -> None:
    app = FastAPI()
    app.include_router(router, prefix=OMNIGENT_BRIDGE_MOUNT_PATH)
    app.dependency_overrides[get_instance_access] = _mock_user
    app.dependency_overrides[_get_execution_service] = lambda: _FakeService(_USER_ID)
    app.dependency_overrides[_get_bridge_proxy] = lambda: None

    response = TestClient(app).post(
        _ELICITATION_RESOLVE_PATH, json={"answer": "yes"}
    )

    assert response.status_code == 501
    assert response.json()["detail"] == {
        "code": "omnigent_bridge_mode_unsupported",
        "message": "Unsupported bridge mode",
    }


def test_session_authorization_reports_structured_error_when_proxy_is_missing() -> None:
    app = FastAPI()
    app.include_router(router, prefix=OMNIGENT_BRIDGE_MOUNT_PATH)
    app.dependency_overrides[get_instance_access] = _mock_user
    app.dependency_overrides[_get_execution_service] = lambda: _FakeService(_USER_ID)
    app.dependency_overrides[_get_bridge_proxy] = lambda: None

    response = TestClient(app).delete(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/sess-77"
    )

    assert response.status_code == 501
    assert response.json()["detail"] == {
        "code": "omnigent_bridge_mode_unsupported",
        "message": "Unsupported bridge mode",
    }


def test_resolve_bridge_session_projection_returns_latest_binding() -> None:
    client, _, _ = _build(store=_FakeStore(session_overrides={
        "provider_lease_id": "provider-lease-1",
        "credential_generation": 4,
        "host_lease_ref": "host-lease-1",
        "omnigent_host_id": "host-1",
        "omnigent_runner_id": "runner-1",
        "effective_launch_snapshot_json": {
            "hostMode": "on_demand_docker",
            "executionProfileRef": "codex-default@2",
            "launchPolicyRef": "restricted@3",
            "snapshotRef": "omnigent-launch:sha256:safe-ref",
            "compatibilityEvidenceRef": "artifact://embedded-mode-row",
            "serverImageRef": "registry.test/server@sha256:" + "1" * 64,
            "hostImageRef": "registry.test/host@sha256:" + "2" * 64,
            "hostArchitecture": "linux/amd64",
            "policyAuthority": {
                "policyId": "restricted",
                "policyVersion": 3,
                "policyRef": "restricted@3",
                "policyDigest": "sha256:policy-digest",
                "snapshotRef": "omnigent-policy:restricted@3:sha256:policy-digest",
                "validation": {"valid": True, "diagnostics": []},
            },
        },
    }))
    resp = client.get(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/resolve?workflowId=mm%3Aw1"
    )
    assert resp.status_code == 200
    assert resp.json()["bridgeSessionId"] == "brs-1"
    assert resp.json()["workflowId"] == "mm:w1"
    expected_identity = {
        "providerLeaseRef": "provider-lease-1",
        "credentialGeneration": 4,
        "hostLeaseRef": "host-lease-1",
        "hostMode": "on_demand_docker",
        "executionProfileRef": "codex-default@2",
        "launchPolicyRef": "restricted@3",
        "policyId": "restricted",
        "policyVersion": 3,
        "policyDigest": "sha256:policy-digest",
        "policyValidation": {"valid": True, "diagnostics": []},
        "policySnapshotRef": "omnigent-policy:restricted@3:sha256:policy-digest",
        "effectiveLaunchSnapshotRef": "omnigent-launch:sha256:safe-ref",
        "omnigentHostRef": "host-1",
        "omnigentRunnerRef": "runner-1",
    }
    assert {key: resp.json()[key] for key in expected_identity} == expected_identity
    diagnostics = resp.json()["compatibilityDiagnostics"]
    assert diagnostics["bridgeMode"] == "upstream_omnigent_server_proxy"
    assert diagnostics["hostMode"] == "on_demand_docker"
    assert diagnostics["authGeneration"] == 4
    assert diagnostics["evidenceRef"] == "artifact://embedded-mode-row"
    assert diagnostics["lifecycleState"] == "active"
    assert diagnostics["serverImage"].startswith("registry.test/server@sha256:")
    assert diagnostics["hostImage"].startswith("registry.test/host@sha256:")
    assert diagnostics["supportedCapabilities"] == []


def test_resolve_bridge_session_projection_filters_capabilities_to_booleans() -> None:
    store = _FakeStore(session_overrides={"metadata_": {"interventionCapabilities": {
        "sendFollowUp": True, "interruptTurn": False, "malformed": "yes", 7: True,
    }}})
    client, _, _ = _build(store=store)
    resp = client.get(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/resolve?workflowId=mm%3Aw1"
    )
    assert resp.status_code == 200
    assert resp.json()["capabilities"] == {"sendFollowUp": True, "interruptTurn": False}


def test_resolve_bridge_session_projects_bounded_initial_retrieval() -> None:
    evidence = {
        "state": "degraded",
        "contextPackRef": "artifact://context/pack.json",
        "resultCount": 3,
        "truncated": True,
        "reason": "local_fallback_after_retrieval_error",
        "firstMessageConsumedContextRef": True,
        "firstMessageDigest": "sha256-safe",
    }
    store = _FakeStore(
        session_overrides={"metadata_": {"initialRetrieval": evidence}}
    )
    client, _, _ = _build(store=store)
    resp = client.get(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/resolve?workflowId=mm%3Aw1"
    )
    assert resp.status_code == 200
    assert resp.json()["initialRetrieval"] == evidence


def test_resolve_bridge_session_projection_denies_absent_capabilities() -> None:
    client, _, _ = _build(store=_FakeStore(session_overrides={"metadata_": {}}))
    resp = client.get(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/resolve?workflowId=mm%3Aw1"
    )
    assert resp.status_code == 200
    assert resp.json()["capabilities"] == {}


def test_list_bridge_session_events_returns_chat_projection_shape() -> None:
    client, _, _ = _build()
    resp = client.get(f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/events")
    assert resp.status_code == 200
    body = resp.json()
    assert body["bridgeSessionId"] == "brs-1"
    assert body["schemaVersion"] == "moonmind.bridge-session-events-page.v1"
    assert body["hasMore"] is False
    event = body["items"][0]
    assert event["sequence"] == 1
    assert event["stream"] == "stdout"
    assert event["text"] == "hello from bridge"
    assert event["kind"] == "assistant_message_delta"
    assert event["sessionId"] == "brs-1"
    assert event["metadata"]["source"] == "omnigent_bridge"


def test_get_bridge_session_resources_returns_authorized_terminal_projection() -> None:
    projection = {
        "schemaVersion": "moonmind.omnigent.resource_projection.v1",
        "completeness": "complete",
        "groups": [
            {"groupKey": "changed_files", "title": "Changed files", "resources": []}
        ],
    }
    client, _, _ = _build(
        store=_FakeStore(
            session_overrides={
                "status": "completed",
                "terminal_refs": {"resourceProjection": projection},
            }
        )
    )
    resp = client.get(f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/resources")
    assert resp.status_code == 200
    assert resp.json() == projection


def test_list_bridge_session_events_handles_nullable_event_type() -> None:
    rows = [
        SimpleNamespace(
            event_id="evt-null",
            bridge_session_id="brs-1",
            sequence=1,
            timestamp=SimpleNamespace(isoformat=lambda: "2026-07-09T00:00:00+00:00"),
            direction="host_to_moonmind",
            event_type=None,
            normalized_status="running",
            text_preview=None,
            artifact_ref=None,
            metadata_={},
        ),
        SimpleNamespace(
            event_id="evt-delta",
            bridge_session_id="brs-1",
            sequence=2,
            timestamp=SimpleNamespace(isoformat=lambda: "2026-07-09T00:00:01+00:00"),
            direction="host_to_moonmind",
            event_type="response.output_text.delta",
            normalized_status="running",
            text_preview="chunk",
            artifact_ref=None,
            metadata_={},
        ),
    ]
    client, _, _ = _build(store=_FakeStore(rows=rows))

    resp = client.get(f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/events")

    assert resp.status_code == 200
    events = resp.json()["items"]
    assert events[0]["stream"] == "stdout"
    assert events[0]["text"] == "Bridge session event."
    assert events[0]["kind"] == "system_annotation"
    assert events[1]["kind"] == "assistant_message_delta"


def test_stream_bridge_session_events_keeps_since_and_stops_on_terminal() -> None:
    rows = [
        SimpleNamespace(
            event_id="evt-1",
            bridge_session_id="brs-1",
            sequence=1,
            timestamp=SimpleNamespace(isoformat=lambda: "2026-07-09T00:00:00+00:00"),
            direction="host_to_moonmind",
            event_type="response.output_text.delta",
            normalized_status="running",
            text_preview="old",
            artifact_ref=None,
            metadata_={},
        ),
        SimpleNamespace(
            event_id="evt-2",
            bridge_session_id="brs-1",
            sequence=2,
            timestamp=SimpleNamespace(isoformat=lambda: "2026-07-09T00:00:01+00:00"),
            direction="host_to_moonmind",
            event_type="response.completed",
            normalized_status="completed",
            text_preview="done",
            artifact_ref=None,
            metadata_={},
        ),
    ]
    client, _, _ = _build(store=_FakeStore(rows=rows))

    with client.stream(
        "GET", f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/stream?since=1"
    ) as resp:
        body = resp.read().decode()

    assert resp.status_code == 200
    assert "evt-1" not in body
    assert "evt-2" in body
    assert "event: bridge_event" in body
    assert "id: 2" in body


def test_event_page_is_bounded_and_cursor_based() -> None:
    rows = [
        SimpleNamespace(
            event_id=f"evt-{sequence}",
            bridge_session_id="brs-1",
            sequence=sequence,
            timestamp=SimpleNamespace(isoformat=lambda: "2026-07-09T00:00:00+00:00"),
            direction="host_to_moonmind",
            event_type="response.delta",
            normalized_status="running",
            text_preview=str(sequence),
            artifact_ref=None,
            metadata_={},
        )
        for sequence in range(1, 5)
    ]
    client, _, _ = _build(store=_FakeStore(rows=rows))
    resp = client.get(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/events?after=1&limit=2"
    )
    assert resp.status_code == 200
    body = resp.json()
    assert [item["sequence"] for item in body["items"]] == [2, 3]
    assert body["nextCursor"] == "3"
    assert body["hasMore"] is True
    assert body["latestSequence"] == 4


@pytest.mark.parametrize("query", ["", "?tail=true", "?tail=true&before=2"])
def test_list_bridge_session_events_denies_unadmitted_caller(query: str) -> None:
    client, _, _ = _build(caller=SimpleNamespace(id=_USER_ID, is_superuser=False))
    resp = client.get(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/events{query}"
    )
    assert resp.status_code == 404
    assert resp.json()["detail"] == {"code": "omnigent_bridge_session_unknown"}


def _sequenced_rows(sequences, *, terminal_at: int | None = None) -> list[Any]:
    return [
        SimpleNamespace(
            event_id=f"evt-{sequence}",
            bridge_session_id="brs-1",
            sequence=sequence,
            timestamp=SimpleNamespace(isoformat=lambda: "2026-07-09T00:00:00+00:00"),
            direction="host_to_moonmind",
            event_type="response.delta",
            normalized_status="completed" if sequence == terminal_at else "running",
            text_preview=str(sequence),
            artifact_ref=None,
            metadata_={},
        )
        for sequence in sequences
    ]


def test_event_tail_page_shows_newest_events_and_walks_back_on_demand() -> None:
    client, _, _ = _build(
        store=_FakeStore(rows=_sequenced_rows(range(1, 11), terminal_at=10))
    )
    route = f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/events"

    newest = client.get(f"{route}?tail=true&limit=3").json()
    earlier = client.get(f"{route}?tail=true&before=8&limit=3").json()
    oldest = client.get(f"{route}?tail=true&before=2&limit=3").json()

    assert [item["sequence"] for item in newest["items"]] == [8, 9, 10]
    assert newest["after"] == 7
    assert newest["hasEarlier"] is True
    assert newest["hasMore"] is False
    assert newest["latestSequence"] == 10
    assert newest["terminal"] is True
    assert newest["terminalEnvelope"]["status"] == "completed"
    assert [item["sequence"] for item in earlier["items"]] == [5, 6, 7]
    assert earlier["hasEarlier"] is True
    assert earlier["hasMore"] is True
    assert earlier["terminal"] is False
    assert earlier["terminalEnvelope"] is None
    assert [item["sequence"] for item in oldest["items"]] == [1]
    assert oldest["hasEarlier"] is False
    assert oldest["retentionGap"] is None


def test_event_tail_page_names_history_expired_before_the_oldest_event() -> None:
    client, _, _ = _build(store=_FakeStore(rows=_sequenced_rows(range(3, 6))))
    route = f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/events"

    newest = client.get(f"{route}?tail=true&limit=2").json()
    oldest = client.get(f"{route}?tail=true&before=4&limit=2").json()
    below_retained = client.get(f"{route}?tail=true&before=3&limit=2").json()

    assert [item["sequence"] for item in newest["items"]] == [4, 5]
    assert newest["hasEarlier"] is True
    assert newest["retentionGap"] is None
    assert [item["sequence"] for item in oldest["items"]] == [3]
    assert oldest["hasEarlier"] is False
    assert oldest["retentionGap"] == {"requestedAfter": 0, "earliestAvailable": 3}
    assert below_retained["items"] == []
    assert below_retained["hasEarlier"] is False
    # The viewer may not have seen the gap yet, so the page names it again.
    assert below_retained["retentionGap"] == {
        "requestedAfter": 0,
        "earliestAvailable": 3,
    }


@pytest.mark.parametrize("retained", [range(251, 401), range(0)])
def test_earlier_page_names_history_that_expired_after_the_viewer_opened(
    retained: range,
) -> None:
    # The viewer opened at 201-400; retention then removed everything below
    # 251, or every event, before it asked for the page below 201.
    client, _, _ = _build(store=_FakeStore(rows=_sequenced_rows(retained)))
    route = f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/events"

    earlier = client.get(f"{route}?tail=true&before=201&limit=200").json()
    first = client.get(f"{route}?tail=true&before=1&limit=200").json()

    assert earlier["items"] == []
    assert earlier["hasEarlier"] is False
    assert earlier["retentionGap"] == {"requestedAfter": 0, "earliestAvailable": 201}
    assert first["items"] == []
    assert first["retentionGap"] is None


def test_forward_event_page_reports_earlier_events() -> None:
    client, _, _ = _build(store=_FakeStore(rows=_sequenced_rows(range(1, 5))))
    route = f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/events"

    assert client.get(f"{route}?after=2").json()["hasEarlier"] is True
    assert client.get(route).json()["hasEarlier"] is False


@pytest.mark.parametrize(
    "query", ["?before=3", "?tail=true&cursor=2", "?tail=true&after=2"]
)
def test_event_page_rejects_contradictory_positions(query: str) -> None:
    client, _, _ = _build(store=_FakeStore(rows=_sequenced_rows(range(1, 5))))
    resp = client.get(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/events{query}"
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == {"code": "invalid_bridge_event_page"}


def test_unknown_and_unadmitted_sessions_have_identical_projection_failure() -> None:
    foreign, _, _ = _build(caller=SimpleNamespace(id=_USER_ID, is_superuser=False))
    unknown, _, _ = _build(store=_FakeStore(owner=None))
    for suffix in ("events", "stream"):
        foreign_response = foreign.get(
            f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/{suffix}"
        )
        unknown_response = unknown.get(
            f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/{suffix}"
        )
        assert foreign_response.status_code == unknown_response.status_code == 404
        assert foreign_response.json() == unknown_response.json()


def test_stream_resumes_from_greatest_cursor_source() -> None:
    rows = [
        SimpleNamespace(
            event_id=f"evt-{sequence}",
            bridge_session_id="brs-1",
            sequence=sequence,
            timestamp=SimpleNamespace(isoformat=lambda: "2026-07-09T00:00:00+00:00"),
            direction="host_to_moonmind",
            event_type="response.delta",
            normalized_status="completed" if sequence == 3 else "running",
            text_preview=str(sequence),
            artifact_ref=None,
            metadata_={},
        )
        for sequence in range(1, 4)
    ]
    client, _, _ = _build(store=_FakeStore(rows=rows))
    resp = client.get(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/stream?cursor=1",
        headers={"Last-Event-ID": "2"},
    )
    assert resp.status_code == 200
    assert "evt-1" not in resp.text
    assert "evt-2" not in resp.text
    assert "evt-3" in resp.text


def test_event_page_projects_unavailable_replay_as_explicit_retention_gap() -> None:
    rows = [
        SimpleNamespace(
            event_id=f"evt-{sequence}",
            bridge_session_id="brs-1",
            sequence=sequence,
            timestamp=SimpleNamespace(
                isoformat=lambda: "2026-07-09T00:00:00+00:00"
            ),
            direction="host_to_moonmind",
            event_type="response.completed" if sequence == 4 else "response.delta",
            normalized_status="completed" if sequence == 4 else "running",
            text_preview=str(sequence),
            artifact_ref=None,
            metadata_={},
        )
        for sequence in (3, 4)
    ]
    client, _, _ = _build(store=_FakeStore(rows=rows))

    response = client.get(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/events?after=0"
    )

    assert response.status_code == 200
    assert response.json()["retentionGap"] == {
        "requestedAfter": 0,
        "earliestAvailable": 3,
    }
    assert [item["sequence"] for item in response.json()["items"]] == [3, 4]
    assert response.json()["terminal"] is True


def test_sse_projects_unavailable_replay_gap_and_stops_before_later_events() -> None:
    rows = [
        SimpleNamespace(
            event_id="evt-3",
            bridge_session_id="brs-1",
            sequence=3,
            timestamp=SimpleNamespace(
                isoformat=lambda: "2026-07-09T00:00:00+00:00"
            ),
            direction="host_to_moonmind",
            event_type="response.delta",
            normalized_status="running",
            text_preview="unavailable history follows",
            artifact_ref=None,
            metadata_={},
        )
    ]
    client, _, _ = _build(store=_FakeStore(rows=rows))

    response = client.get(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/stream?cursor=0"
    )

    assert response.status_code == 200
    assert "event: retention_gap" in response.text
    assert '"requestedAfter":0' in response.text
    assert '"earliestAvailable":3' in response.text
    assert "event: bridge_event" not in response.text


@pytest.fixture
def _quick_sse(monkeypatch):
    module = importlib.import_module("api_service.api.routers.omnigent_bridge")
    monkeypatch.setattr(module, "_BRIDGE_STREAM_POLL_SECONDS", 0)
    monkeypatch.setattr(module, "_BRIDGE_STREAM_MAX_IDLE_POLLS", 3)


def _sse_events(body: str) -> list[str]:
    return [
        line.removeprefix("event: ")
        for line in body.splitlines()
        if line.startswith("event: ") or line == ": keepalive"
    ]


def test_sse_reads_terminal_details_once_after_the_final_event(_quick_sse) -> None:
    """A running session costs one journal read per poll, never its whole row."""

    class _EndingStore(_FakeStore):
        async def list_event_page(self, bridge_session_id, *, after, limit):
            # The session ends with a final event after two quiet polls.
            if len(self.page_reads) == 2:
                self._rows = [*self._rows, *_sequenced_rows([2], terminal_at=2)]
            return await super().list_event_page(
                bridge_session_id, after=after, limit=limit
            )

    store = _EndingStore(rows=_sequenced_rows([1]))
    client, _, _ = _build(store=store)

    response = client.get(f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/stream")

    assert _sse_events(response.text) == [
        "bridge_event",
        ": keepalive",
        ": keepalive",
        "bridge_event",
        "terminal",
    ]
    assert '"status":"completed"' in response.text.split("event: terminal")[1]
    # Three polls, then one confirmation that nothing followed the final event.
    assert store.page_reads == [0, 1, 1, 2]
    assert store.session_reads == 1


def test_sse_delivers_an_event_committed_before_terminal_confirmation(
    _quick_sse,
) -> None:
    class _RaceStore(_FakeStore):
        async def list_event_page(self, bridge_session_id, *, after, limit):
            # The first confirmation finds an event committed after the page.
            if limit == 1 and len(self._rows) == 1:
                self._rows = [*self._rows, *_sequenced_rows([2])]
            return await super().list_event_page(
                bridge_session_id, after=after, limit=limit
            )

    store = _RaceStore(rows=_sequenced_rows([1], terminal_at=1))
    client, _, _ = _build(store=store)

    response = client.get(f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/stream")

    assert _sse_events(response.text) == ["bridge_event", "bridge_event", "terminal"]
    assert response.text.index("id: 2\n") < response.text.index("event: terminal")
    assert store.page_reads == [0, 1, 1, 2]
    assert store.session_reads == 1


def test_sse_idle_stream_closes_without_a_terminal_outcome(_quick_sse) -> None:
    store = _FakeStore(rows=_sequenced_rows([1]))
    client, _, _ = _build(store=store)

    response = client.get(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/stream?cursor=1"
    )

    assert response.status_code == 200
    # The client reconnects from its cursor; the session was never loaded.
    assert response.text == ": keepalive\n\n" * 3
    assert store.page_reads == [1, 1, 1]
    assert store.session_reads == 0


@pytest.mark.asyncio
async def test_sse_stops_reading_once_the_client_disconnects(monkeypatch) -> None:
    module = importlib.import_module("api_service.api.routers.omnigent_bridge")
    monkeypatch.setattr(module, "_BRIDGE_STREAM_POLL_SECONDS", 0)
    store = _FakeStore(rows=_sequenced_rows([1, 2]))
    checks = []

    class _Request:
        async def is_disconnected(self) -> bool:
            checks.append(True)
            return len(checks) > 1

    yielded = [
        (kind, sequence)
        async for kind, sequence, _value in module._iter_bridge_event_journal(
            request=_Request(), store=store, bridge_session_id="brs-1", after=0
        )
    ]

    assert yielded == [("bridge_event", 1), ("bridge_event", 2), ("keepalive", 2)]
    assert store.page_reads == [0]
    assert store.session_reads == 0


def test_terminal_page_falls_back_to_durable_session_evidence_without_events() -> None:
    store = _FakeStore(
        rows=[],
        session_overrides={
            "status": "failed",
            "terminal_refs": {
                "failureClass": "execution_error",
                "failureCode": "provider_failed",
                "summary": "failed before stream",
                "cleanupState": "completed",
                "leaseReleaseState": "released",
            },
            "diagnostics_ref": "artifact://diagnostics",
            "capture_manifest_ref": "artifact://capture",
            "final_snapshot_ref": "artifact://final",
            "external_state_ref": "artifact://external",
        },
    )
    client, _, _ = _build(store=store)
    resp = client.get(f"{OMNIGENT_BRIDGE_MOUNT_PATH}/bridge-sessions/brs-1/events")
    assert resp.status_code == 200
    envelope = resp.json()["terminalEnvelope"]
    assert resp.json()["terminal"] is True
    assert envelope["failureClass"] == "execution_error"
    assert envelope["diagnosticsRef"] == "artifact://diagnostics"
    assert envelope["captureManifestRef"] == "artifact://capture"
    assert envelope["finalSnapshotRef"] == "artifact://final"
    assert envelope["externalStateRef"] == "artifact://external"
    assert envelope["cleanupState"] == "completed"
    assert envelope["leaseReleaseState"] == "released"


def test_routes_registered_under_configured_mount_path() -> None:
    paths = {route.path for route in router.routes}
    assert {
        "/api/agents",
        "/api/hosts",
        "/v1/sessions",
        "/v1/sessions/{session_id}",
        "/v1/sessions/{session_id}/attach",
        "/v1/sessions/{session_id}/events",
        "/v1/sessions/{session_id}/stream",
        "/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        "/v1/sessions/{session_id}/resources/environments/default/changes",
        "/v1/sessions/{session_id}/resources/environments/default/filesystem",
        "/v1/sessions/{session_id}/resources/environments/default/filesystem/{path:path}",
        "/v1/sessions/{session_id}/resources/environments/default/diff/{path:path}",
        "/v1/sessions/{session_id}/resources/files",
        "/v1/sessions/{session_id}/resources/files/{file_id}/content",
        "/bridge-sessions/resolve",
        "/bridge-sessions/{bridge_session_id}/events",
        "/bridge-sessions/{bridge_session_id}/stream",
    } <= paths
    assert OMNIGENT_BRIDGE_MOUNT_PATH == "/api/omnigent"


def test_legacy_administrator_does_not_grant_operator_admission() -> None:
    def _superuser():
        return SimpleNamespace(id=uuid4(), email="admin@example.com", is_superuser=True)

    app = FastAPI()
    app.include_router(router, prefix=OMNIGENT_BRIDGE_MOUNT_PATH)
    proxy = _FakeProxy()
    app.dependency_overrides[get_instance_access] = _superuser
    # A historical administrator flag never establishes operator admission.
    app.dependency_overrides[_get_execution_service] = lambda: _FakeService(uuid4())
    app.dependency_overrides[_get_bridge_proxy] = lambda: proxy
    app.dependency_overrides[_get_bridge_store] = _fake_store_dependency
    app.dependency_overrides[_get_launch_default_agent_selection] = lambda: None
    client = TestClient(app)

    resp = client.post(_CREATE_PATH, json=_create_body())
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "workflow_ownership_denied"
    assert not proxy.created


def test_create_session_rejected_in_retired_embedded_mode() -> None:
    # MoonLadderStudios/MoonMind#3955: the experimental embedded transport no
    # longer admits new sessions. Creation fails with an explicit retired
    # error (never a silent proxy substitution) before any session or
    # credential-consumer side effect.
    app = FastAPI()
    app.include_router(router, prefix=OMNIGENT_BRIDGE_MOUNT_PATH)
    embedded_config = parse_bridge_config(
        {
            "enabled": False,
            "compatibility": {"hostProtocolMode": HOST_PROTOCOL_MODE_EMBEDDED},
            "hostConnection": {
                "embedded": {
                    "proxyConformanceEvidenceRef": "artifact://omnigent/proxy",
                    "liveSmokeEvidenceRef": "artifact://omnigent/smoke",
                    "hostAuthConformanceEvidenceRef": "artifact://omnigent/auth",
                }
            },
        }
    )
    app.dependency_overrides[get_instance_access] = _mock_user
    app.dependency_overrides[_get_execution_service] = lambda: _FakeService(_USER_ID)
    app.dependency_overrides[_require_bridge_enabled] = lambda: embedded_config
    app.dependency_overrides[_get_bridge_proxy] = lambda: None
    app.dependency_overrides[_get_bridge_store] = _fake_store_dependency
    app.dependency_overrides[_get_launch_default_agent_selection] = lambda: None
    client = TestClient(app)

    resp = client.post(
        _CREATE_PATH,
        json=_create_body(host_type="external", host_id="host-1", workspace="/repo"),
    )

    assert resp.status_code == 410
    detail = resp.json()["detail"]
    assert detail["code"] == "omnigent_embedded_transport_retired"
    assert detail["supportedAlternative"] == "upstream_omnigent_server_proxy"
    assert "upstream_omnigent_server_proxy" in detail["message"]


def test_public_openapi_uses_typed_mode_neutral_contracts() -> None:
    app = FastAPI()
    app.include_router(router, prefix=OMNIGENT_BRIDGE_MOUNT_PATH)
    schema = app.openapi()
    paths = schema["paths"]

    expected = {
        _CREATE_PATH: ("post", "OmnigentSessionResponse"),
        f"{_CREATE_PATH}/{{session_id}}": ("get", "OmnigentSessionResponse"),
        f"{_CREATE_PATH}/{{session_id}}/attach": (
            "post",
            "OmnigentSessionResponse",
        ),
        _AGENTS_PATH: ("get", "OmnigentAgentResponse"),
        _HOSTS_PATH: ("get", "OmnigentHostResponse"),
    }
    for path, (method, model_name) in expected.items():
        operation = paths[path][method]
        assert model_name in str(operation["responses"]["200"])
        assert "OmnigentPublicErrorResponse" in str(operation["responses"]["404"])

    stream = paths[f"{_CREATE_PATH}/{{session_id}}/stream"]["get"]
    assert "moonmind.omnigent_bridge.event.v1" in str(stream["responses"]["200"])


def test_proxy_stream_passes_through_untyped_upstream_frames() -> None:
    class _UntypedStreamProxy(_FakeProxy):
        async def stream_events(self, session_id: str, *, after: int = 0):
            yield {"session": {"status": "running"}}
            yield {"type": "response.completed", "session": {"status": "completed"}}

    client, _, _ = _build(proxy=_UntypedStreamProxy())

    response = client.get(
        f"{OMNIGENT_BRIDGE_MOUNT_PATH}/v1/sessions/sess-77/stream"
    )

    assert response.status_code == 200
    assert 'data: {"session":{"status":"running"}}' in response.text
    assert 'data: {"type":"response.completed"' in response.text
    assert "event: error" not in response.text


def test_proxy_answers_unadmitted_callers_as_an_unknown_session() -> None:
    owner = SimpleNamespace(workflow_id="mm:w1", agent_run_id="ar-1")
    errors = []
    for binding, caller in (
        (None, OperatorAdmission(via="loopback")),
        (owner, SimpleNamespace(id=_USER_ID, is_superuser=False)),
    ):
        proxy = _FakeProxy(session_owner=binding)
        store = _FakeStore()
        store.get_session_by_provider_session_id = AsyncMock(return_value=None)
        client, _, _ = _build(proxy=proxy, store=store, caller=caller)
        for suffix, method, body in (
            ("", "get", None),
            ("", "delete", None),
            ("/events", "post", {"type": "message"}),
            ("/stream", "get", None),
        ):
            response = client.request(
                method, f"{_CREATE_PATH}/sess-77{suffix}", json=body
            )
            assert response.status_code == 404
            errors.append(response.json())
    assert all(error == errors[0] for error in errors)


@pytest.mark.parametrize(
    "control",
    [
        "clear_session",
        "reset_session",
        "stop",
        "stop_session",
        "cleanup_session",
        "interrupt",
    ],
)
def test_retired_embedded_controls_preserve_retrieval_authority(control: str) -> None:
    store = _FakeStore(
        session_overrides={
            "metadata_": {"hostProtocolMode": HOST_PROTOCOL_MODE_EMBEDDED},
        }
    )
    registry = SimpleNamespace(
        revoke_scope=Mock(return_value=["cap-1"]),
        has_live_session_authority=Mock(return_value=True),
    )
    client, proxy, _ = _build(store=store, registry=registry)
    proxy.stop_session = AsyncMock(
        side_effect=AssertionError("retired stop was proxied")
    )
    response = client.post(
        _EVENTS_PATH, json={"type": control, "idempotencyKey": "late-1"}
    )
    assert response.status_code == 501
    assert response.json()["detail"]["code"] == "omnigent_bridge_mode_unsupported"
    registry.revoke_scope.assert_not_called()
    assert store.appended_events == []
    assert proxy.posted_events == []
    proxy.stop_session.assert_not_awaited()


def test_proxy_clear_still_revokes_retrieval_authority_before_replacement() -> None:
    """Proxy mode does replace the session, so pre-revocation still applies."""
    registry = SimpleNamespace(
        revoke_scope=Mock(return_value=["cap-1"]),
        has_live_session_authority=Mock(return_value=True),
    )
    client, _proxy, _store = _build(registry=registry)

    response = client.post(
        _EVENTS_PATH, json={"type": "clear_session", "idempotencyKey": "clear-1"}
    )

    assert response.status_code == 200, response.text
    registry.revoke_scope.assert_called_once_with(
        run_id="run-1",
        host_id="host-ref",
        session_id="sess-77",
        step_id="step-1",
    )
