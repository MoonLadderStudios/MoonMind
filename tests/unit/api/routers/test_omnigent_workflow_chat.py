"""Router + primitive tests for the binding-scoped Workflow Chat facade.

MoonLadderStudios/MoonMind#3634: the native Omnigent web application reaches the
provider session only through
``/api/workflow-chat-bindings/{chatBindingId}/omnigent/{path}``. Every request
independently authenticates, resolves the durable binding, authorizes the
caller and operation, rejects identity substitution, strips MoonMind
credentials, and forwards only to the server-resolved provider session.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.datastructures import QueryParams
from starlette.requests import ClientDisconnect, Request
from starlette.websockets import WebSocketDisconnect

from api_service.api.routers.omnigent_bridge import (
    CODE_SESSION_NOT_READY,
    WORKFLOW_CHAT_BINDINGS_MOUNT_PATH,
    _bridge_event_payload,
    _claim_facade_message,
    _get_bridge_proxy,
    _get_bridge_store,
    _get_execution_service,
    _read_bounded_facade_body,
    _read_facade_json_body,
    _require_bridge_enabled,
    _stream_workflow_chat_events,
    _stream_workflow_chat_events_websocket,
    _validate_native_resource_path,
    get_capability_registry,
    workflow_chat_router,
)
from api_service.api.workflow_chat_access import get_workflow_chat_access
from moonmind.omnigent import native_ui_compat
from moonmind.omnigent.bridge_artifacts import LocalOmnigentArtifactGateway
from moonmind.omnigent.bridge_config import (
    HOST_PROTOCOL_MODE_EMBEDDED,
    HOST_PROTOCOL_MODE_PROXY,
    parse_bridge_config,
)
from moonmind.omnigent.bridge_proxy import OmnigentBridgeSessionProxy
from moonmind.omnigent.control_plane.records import ControlPlaneOutcome
from moonmind.omnigent.control_plane.turn_admission import (
    CanonicalTurnAdmissionRejected,
)
from moonmind.omnigent.effective_capabilities import CAPABILITY_NAMES
from moonmind.omnigent.resume_decision import (
    SessionResumeDecision,
    SessionResumeOutcome,
)
from moonmind.omnigent.settings import resolved_proxy_forward_headers
from moonmind.omnigent.workflow_chat_facade import (
    CAP_CONTROL_UNSUPPORTED,
    CAP_INTERRUPT_TURN,
    CAP_SEND_MESSAGE,
    CAP_VIEW_TRANSCRIPT,
    WorkflowChatFacadeError,
    assert_no_identity_substitution,
    match_facade_operation,
    recompute_capabilities,
    required_capability_for_event,
)
from moonmind.workflows.adapters.omnigent_client import OmnigentHttpClient
from tests.helpers.omnigent_children import ChildSessionProvider, child_created
from tests.helpers.omnigent_session_reads import (
    USAGE,
    SessionReadProvider,
    read_session,
)
from tests.helpers.omnigent_transcript import (
    TranscriptProvider,
    capture_finished_session,
)
from tests.helpers.workflow_chat_stream import event_kind

_USER_ID = uuid4()
_UNSET = object()

_PROVIDER_SESSION_ID = "prov-sess-1"
_CHAT_BINDING_ID = "brs-1"
# The durable bridge-session key is server-owned and (once #3633 lands) distinct
# from the browser-facing chatBindingId. Journal reads must use this key.
_BRIDGE_SESSION_ID = "brs-internal-1"


@pytest.mark.parametrize(
    "path",
    [
        "../secret",
        "%2e%2e/secret",
        "%252e%252e/secret",
        "/etc/passwd",
        "C:\\secret",
        "\\\\host\\share",
    ],
)
def test_native_resource_path_rejects_escape_forms(path: str) -> None:
    with pytest.raises(WorkflowChatFacadeError):
        _validate_native_resource_path(path)


def test_native_resource_path_accepts_scoped_relative_path() -> None:
    _validate_native_resource_path("src/package/file name.py")


def test_websocket_stream_is_explicitly_allowlisted() -> None:
    match = match_facade_operation(
        "WEBSOCKET", f"v1/sessions/{_CHAT_BINDING_ID}/stream"
    )

    assert match is not None
    assert match.operation.name == "stream_events_websocket"
    assert match.params["session_id"] == _CHAT_BINDING_ID
    assert match_facade_operation("WEBSOCKET", "v1/sessions/other/control") is None


def _mock_user():
    return SimpleNamespace(id=_USER_ID, email="chat@example.com", is_superuser=False)


class _FakeService:
    def __init__(self, owner_id: Any) -> None:
        self._owner_id = owner_id
        self.calls = 0

    async def describe_execution(self, workflow_id: str):
        self.calls += 1
        return SimpleNamespace(owner_id=self._owner_id)


def _row(**overrides: Any) -> SimpleNamespace:
    grants = {name: True for name in CAPABILITY_NAMES}
    values = dict(
        bridge_session_id=_BRIDGE_SESSION_ID,
        chat_binding_id=_CHAT_BINDING_ID,
        moonmind_workflow_id="mm:w1",
        moonmind_run_id="run-1",
        moonmind_agent_run_id="ar-1",
        step_execution_id="step-1",
        idempotency_key="idem-1",
        status="active",
        omnigent_session_id=_PROVIDER_SESSION_ID,
        omnigent_host_id="host-1",
        compatibility_profile="omnigent.server.v1",
        terminal_refs={},
        provider_profile_id="provider-1",
        credential_generation=4,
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
            "callerAuthorities": {str(_USER_ID): grants},
            "capabilityAuthority": {
                "fresh": True,
                "providerProfileGeneration": 4,
                "upstream": grants,
                "agentProfile": grants,
                "launchPolicy": grants,
                "state": {"sessionEpoch": 2, "capabilities": grants},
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
    values.update(overrides)
    return SimpleNamespace(**values)


def _event(
    sequence: int,
    *,
    metadata: dict[str, Any] | None = None,
    event_type: str = "response.delta",
    normalized_status: str | None = "running",
) -> SimpleNamespace:
    return SimpleNamespace(
        event_id=f"evt-{sequence}",
        bridge_session_id=_BRIDGE_SESSION_ID,
        sequence=sequence,
        timestamp=SimpleNamespace(isoformat=lambda: "2026-08-07T00:00:00+00:00"),
        direction="host_to_moonmind",
        event_type=event_type,
        normalized_status=normalized_status,
        text_preview="hello",
        artifact_ref=None,
        metadata_=metadata if metadata is not None else {},
    )


class _FakeStore:
    def __init__(
        self,
        *,
        row: Any = _UNSET,
        events: list[Any] | None = None,
        rows_by_call: list[Any] | None = None,
    ) -> None:
        self._row = _row() if row is _UNSET else row
        # When provided, successive ``get_bridge_session`` calls return each row
        # in turn (the last is sticky), so a test can simulate the durable state
        # changing between the initial load and the mutation-handoff re-read.
        self._rows_by_call = list(rows_by_call) if rows_by_call else None
        self._get_calls = 0
        self._events = events or []
        self.appended: list[dict[str, Any]] = []
        self.lifecycle: list[dict[str, Any]] = []
        self.claimed: set[str] = set()
        self.event_query_keys: list[str] = []
        self.kind_query_keys: list[str] = []
        self.session_reads = 0

    def _current_row(self):
        if self._rows_by_call is not None:
            return self._rows_by_call[min(self._get_calls, len(self._rows_by_call) - 1)]
        return self._row

    def _next_row(self):
        row = self._current_row()
        if self._rows_by_call is not None:
            self._get_calls += 1
        return row

    async def get_bridge_session(self, bridge_session_id: str):
        self.session_reads += 1
        return self._next_row()

    async def get_session_by_chat_binding_id(self, chat_binding_id: str):
        # #3633 dedicated-column resolution seam used by the facade.
        return self._next_row()

    async def get_session_by_provider_session_id(self, session_id: str):
        if self._row and getattr(self._row, "omnigent_session_id", None) == session_id:
            return self._row
        return None

    async def list_event_page(self, bridge_session_id: str, *, after: int, limit: int):
        self.event_query_keys.append(bridge_session_id)
        rows = [event for event in self._events if event.sequence > after]
        return SimpleNamespace(
            rows=rows[:limit],
            has_more=len(rows) > limit,
            latest_sequence=max((event.sequence for event in self._events), default=0),
            earliest_sequence=min(
                (event.sequence for event in self._events), default=None
            ),
            session_status=getattr(self._current_row(), "status", None),
        )

    async def list_recent_event_kinds(self, bridge_session_id: str, *, limit: int):
        self.kind_query_keys.append(bridge_session_id)
        return [event_kind(event) for event in self._events[-limit:]]

    async def append_events(self, bridge_session_id: str, events: list[dict[str, Any]]):
        self.appended.extend(events)

    async def claim_lifecycle_event(
        self,
        idempotency_key: str,
        *,
        event_type: str,
        event_identity: str,
        summary: str,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        if event_identity in self.claimed:
            return False
        self.claimed.add(event_identity)
        self.lifecycle.append(
            {
                "kind": "claim",
                "event_type": event_type,
                "event_identity": event_identity,
                "metadata": metadata or {},
            }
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
        self.lifecycle.append(
            {
                "kind": "record",
                "event_type": event_type,
                "event_identity": event_identity,
                "metadata": metadata or {},
            }
        )
        return self._row

    async def get_lifecycle_event_metadata(
        self,
        idempotency_key: str,
        *,
        event_identity: str,
    ) -> dict[str, Any] | None:
        # Mirror the durable store: return the metadata of the immutable claim
        # already recorded for this event identity, so a replayed idempotency key
        # can be reconciled against the digest it was first bound to.
        for entry in reversed(self.lifecycle):
            if entry["event_identity"] == event_identity:
                return dict(entry["metadata"])
        return None


class _FakeProxy:
    def __init__(self) -> None:
        self.sessions: list[str] = []
        self.posted: list[dict[str, Any]] = []
        self.stopped: list[str] = []
        self.resolved: list[dict[str, Any]] = []
        self.resources: list[tuple[str, str, str | None]] = []

    async def get_session(self, session_id: str):
        self.sessions.append(session_id)
        return {
            "id": session_id,
            "status": "running",
            "providerSessionField": session_id,
            "host_id": "host-1",
            "moonmind": {"workflowId": "mm:w1", "bridgeSessionId": _CHAT_BINDING_ID},
        }

    async def list_agents(self):
        return [{"id": "agent-1", "name": "codex"}]

    async def session_journal_supported(self) -> bool:
        # The bundled Omnigent keeps no task journal.
        return False

    async def get_resource(self, operation: str, session_id: str, value=None):
        self.resources.append((operation, session_id, value))
        if operation in {"workspace_file", "workspace_diff", "session_file"}:
            return b"RAW-BYTES"
        return {"files": [{"path": "src/main.py", "session": session_id}]}

    async def post_event(self, *, session_id: str, event, actor=None):
        self.posted.append(
            {"session_id": session_id, "type": event.type, "actor": actor}
        )
        return {"ok": True, "type": event.type, "session_id": session_id}

    async def stop_session(self, session_id: str):
        self.stopped.append(session_id)
        return {"ok": True, "status": "stopped", "session_id": session_id}

    async def resolve_elicitation(
        self, *, session_id: str, elicitation_id: str, payload, actor=None
    ):
        self.resolved.append(
            {
                "session_id": session_id,
                "elicitation_id": elicitation_id,
                "payload": payload,
            }
        )
        return {"ok": True, "elicitationId": elicitation_id, "session_id": session_id}


def _fake_registry() -> SimpleNamespace:
    return SimpleNamespace(
        has_live_session_authority=Mock(return_value=False),
        revoke_scope=Mock(return_value=[]),
    )


def _build(
    *,
    owner_id: Any = _USER_ID,
    proxy: _FakeProxy | None = None,
    store: _FakeStore | None = None,
    registry: Any | None = None,
    service: Any | None = None,
    host_protocol_mode: str = HOST_PROTOCOL_MODE_PROXY,
) -> tuple[TestClient, _FakeProxy, _FakeStore]:
    app = FastAPI()
    app.include_router(workflow_chat_router, prefix=WORKFLOW_CHAT_BINDINGS_MOUNT_PATH)
    proxy = proxy or _FakeProxy()
    store = store or _FakeStore()
    registry = registry or _fake_registry()
    config = SimpleNamespace(host_protocol_mode=host_protocol_mode)
    app.dependency_overrides[get_workflow_chat_access] = _mock_user
    app.dependency_overrides[_get_execution_service] = lambda: (
        service or _FakeService(owner_id)
    )
    app.dependency_overrides[_get_bridge_store] = lambda: store
    app.dependency_overrides[_get_bridge_proxy] = lambda: proxy
    app.dependency_overrides[get_capability_registry] = lambda: registry
    app.dependency_overrides[_require_bridge_enabled] = lambda: config
    return TestClient(app), proxy, store


def _path(suffix: str, *, binding: str = _CHAT_BINDING_ID) -> str:
    return f"{WORKFLOW_CHAT_BINDINGS_MOUNT_PATH}/{binding}/omnigent/{suffix}"


# --- Snapshot / bootstrap ----------------------------------------------------


def test_owner_snapshot_virtualizes_provider_identity() -> None:
    client, _proxy, _store = _build()

    response = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}"))

    assert response.status_code == 200
    body = response.json()
    # The provider session id is virtualized to the chatBindingId and never
    # leaks; upstream topology and MoonMind binding metadata are stripped.
    assert body["id"] == _CHAT_BINDING_ID
    assert _PROVIDER_SESSION_ID not in response.text
    assert body["providerSessionField"] == _CHAT_BINDING_ID
    assert "moonmind" not in body
    assert "host_id" not in body
    # Capabilities are recomputed from trusted state on every request.
    assert body["capabilities"][CAP_SEND_MESSAGE] is True
    assert body["readOnly"] is False


def test_native_boot_metadata_is_local_and_safe() -> None:
    client, proxy, _store = _build()

    info = client.get(_path("v1/info"))
    current_user = client.get(_path("v1/me"))
    projects = client.get(_path("v1/sessions/projects"))

    assert info.status_code == 200
    assert info.json()["accounts_enabled"] is False
    assert info.json()["needs_setup"] is False
    assert current_user.status_code == 200
    assert current_user.json() == {
        "user_id": "workflow-owner",
        "is_admin": False,
    }
    assert projects.status_code == 200
    assert projects.json() == []
    # Boot probes never acquire the upstream account or project authority.
    assert proxy.resources == []


def test_session_catalog_contains_only_the_bound_virtual_session() -> None:
    client, _proxy, _store = _build()

    response = client.get(_path("v1/sessions"))

    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "list"
    assert body["has_more"] is False
    assert body["first_id"] == _CHAT_BINDING_ID
    assert body["last_id"] == _CHAT_BINDING_ID
    assert len(body["data"]) == 1
    assert body["data"][0]["id"] == _CHAT_BINDING_ID
    assert body["data"][0]["readOnly"] is False
    assert _PROVIDER_SESSION_ID not in response.text


def test_non_owner_gets_non_enumerating_binding_unknown() -> None:
    metadata = {**_row().metadata_, "callerAuthorities": {}}
    client, _proxy, _store = _build(
        owner_id=uuid4(), store=_FakeStore(row=_row(metadata_=metadata))
    )

    response = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}"))

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "omnigent_chat_binding_unknown"


def test_unknown_binding_is_non_enumerating() -> None:
    client, _proxy, _store = _build(store=_FakeStore(row=None))

    response = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}"))

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "omnigent_chat_binding_unknown"


# --- Allowlist ---------------------------------------------------------------


def test_route_not_allowlisted_is_rejected() -> None:
    client, _proxy, _store = _build()

    # Session creation is never exposed through the browser facade.
    response = client.post(_path("v1/sessions"))

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "omnigent_chat_route_not_allowlisted"


def test_native_file_mutation_uses_effective_workspace_authority() -> None:
    row = _row()
    metadata = dict(row.metadata_)
    caller_authorities = dict(metadata["callerAuthorities"])
    caller_grants = dict(caller_authorities[str(_USER_ID)])
    caller_grants["mutateWorkspace"] = False
    caller_authorities[str(_USER_ID)] = caller_grants
    metadata["callerAuthorities"] = caller_authorities
    client, _proxy, _store = _build(store=_FakeStore(row=_row(metadata_=metadata)))

    response = client.patch(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/resources/environments/default/filesystem/src/main.py"),
        json={"old_text": "before", "new_text": "after"},
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "omnigent_chat_operation_denied"


def test_native_http_mutation_is_scanned_receipted_and_replay_safe(
    monkeypatch,
) -> None:
    _force_high_security(monkeypatch)
    calls: list[dict[str, Any]] = []
    response_body = json.dumps(
        {"ok": True, "session_id": _PROVIDER_SESSION_ID}
    ).encode()

    class _Content:

        async def iter_chunked(self, _limit: int):
            yield response_body

    class _Response:
        status = 307
        headers = {
            "content-type": "application/json",
            "location": f"/v1/sessions/{_PROVIDER_SESSION_ID}/resources/environments/default/filesystem/src/main.py",
        }
        content = _Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def request(self, method: str, url: str, **kwargs):
            calls.append({"method": method, "url": url, **kwargs})
            return _Response()

    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.aiohttp.ClientSession",
        lambda **_kwargs: _Client(),
    )
    client, _proxy, store = _build()
    path = _path(f"v1/sessions/{_CHAT_BINDING_ID}/resources/environments/default/filesystem/src/main.py")
    headers = {"Idempotency-Key": "native-task-1"}

    first = client.patch(
        path,
        json={"old_text": "before", "new_text": "after"},
        headers=headers,
        follow_redirects=False,
    )
    replay = client.patch(
        path,
        json={"old_text": "before", "new_text": "after"},
        headers=headers,
        follow_redirects=False,
    )

    assert first.status_code == 307
    assert replay.status_code == 307
    expected_location = (
        f"{WORKFLOW_CHAT_BINDINGS_MOUNT_PATH}/{_CHAT_BINDING_ID}/omnigent/"
        f"v1/sessions/{_CHAT_BINDING_ID}/resources/environments/default/filesystem/src/main.py"
    )
    assert first.headers["location"] == expected_location
    assert replay.headers["location"] == expected_location
    assert len(calls) == 1
    claim = next(entry for entry in store.lifecycle if entry["kind"] == "claim")
    assert claim["metadata"]["controlOutcome"] == "pending"
    assert claim["metadata"]["scanSurface"] == "native_mutation"
    posted = next(
        entry
        for entry in store.lifecycle
        if entry["metadata"].get("controlOutcome") == "posted"
    )
    assert posted["metadata"]["normalizedResult"]["statusCode"] == 307


_STOCK_NATIVE_MUTATION_CASES = (
    ("POST", "resources/terminals", {"terminal": "shell", "session_key": "main"}, "terminal_create"),
    ("DELETE", "resources/terminals/t-1", None, "terminal_close"),
    (
        "POST",
        "resources/environments/default/shell",
        {"command": "pwd"},
        "terminal_shell",
    ),
    (
        "PUT",
        "resources/environments/default/filesystem/src/main.py",
        {"content": "hello"},
        "workspace_edit",
    ),
    (
        "PATCH",
        "resources/environments/default/filesystem/src/main.py",
        {"old_text": "hello", "new_text": "world"},
        "workspace_edit",
    ),
    (
        "DELETE",
        "resources/environments/default/filesystem/src/main.py",
        None,
        "workspace_delete",
    ),
    ("POST", "resources/files", None, "resource_upload"),
    ("POST", "reconnect", {}, "session_reconnect"),
)


def test_stock_native_mutation_cases_exactly_cover_the_pinned_inventory() -> None:
    base_operation_names = {
        operation.name for operation in native_ui_compat.FACADE_OPERATIONS
    }
    pinned_inventory = {
        (route.name, method)
        for route in native_ui_compat.NATIVE_UI_ROUTES
        if route.transport == native_ui_compat.TRANSPORT_HTTP
        and route.disposition == native_ui_compat.DISPOSITION_SERVED
        and route.mutation
        and route.name not in base_operation_names
        for method in route.methods
    }
    exercised = {
        (operation, method)
        for method, _suffix, _payload, operation in _STOCK_NATIVE_MUTATION_CASES
    }

    assert exercised == pinned_inventory


_STOCK_NATIVE_READ_CASES = (
    ("items", "session_items", "relay"),
    ("resources/terminals", "terminal_view", "relay"),
    ("resources/terminals/t-1", "terminal_status", "relay"),
    (None, "host_liveness", "local"),
    (None, "runner_liveness", "local"),
)


def test_stock_native_read_cases_exactly_cover_the_pinned_inventory() -> None:
    base_operation_names = {
        operation.name for operation in native_ui_compat.FACADE_OPERATIONS
    }
    pinned_inventory = {
        (route.name, method)
        for route in native_ui_compat.NATIVE_UI_ROUTES
        if route.transport == native_ui_compat.TRANSPORT_HTTP
        and not route.mutation
        and route.name not in base_operation_names
        for method in route.methods
    }
    exercised = {
        (operation, "GET")
        for _suffix, operation, _owner in _STOCK_NATIVE_READ_CASES
    }

    assert exercised == pinned_inventory


@pytest.mark.parametrize(
    ("suffix", "operation", "owner"),
    _STOCK_NATIVE_READ_CASES,
)
def test_every_additional_stock_native_read_uses_the_bound_identity(
    monkeypatch,
    suffix: str | None,
    operation: str,
    owner: str,
) -> None:
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.resolved_api_token",
        lambda: "upstream-only",
    )
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.resolved_server_url",
        lambda: "https://stock-omnigent.invalid",
    )
    upstream_calls: list[dict[str, Any]] = []
    client_headers: list[dict[str, str]] = []
    response_body = json.dumps(
        {"ok": True, "session_id": _PROVIDER_SESSION_ID}
    ).encode()

    class _Content:

        async def iter_chunked(self, _limit: int):
            yield response_body

    class _Response:
        status = 200
        headers = {"content-type": "application/json"}
        content = _Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class _Client:
        def __init__(self, *, headers=None, **_kwargs):
            client_headers.append(dict(headers or {}))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def request(self, request_method: str, url: str, **kwargs):
            upstream_calls.append({"method": request_method, "url": url, **kwargs})
            return _Response()

    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.aiohttp.ClientSession", _Client
    )
    client, proxy, _store = _build()
    if operation == "host_liveness":
        path = _path("v1/hosts")
    elif operation == "runner_liveness":
        path = _path(f"v1/runners/{_CHAT_BINDING_ID}/status")
    else:
        path = _path(f"v1/sessions/{_CHAT_BINDING_ID}/{suffix}")
    if operation == "session_items":
        path += "?limit=80&order=desc"

    response = client.get(
        path,
        headers={
            "Authorization": "Bearer moonmind-browser",
            "Cookie": "moonmind=session",
            "X-CSRF-Token": "browser-csrf",
        },
    )

    assert response.status_code == 200
    assert _PROVIDER_SESSION_ID not in response.text
    if owner == "relay":
        assert len(upstream_calls) == 1
        assert _PROVIDER_SESSION_ID in upstream_calls[0]["url"]
        assert _CHAT_BINDING_ID not in upstream_calls[0]["url"]
        if operation == "session_items":
            assert upstream_calls[0]["url"].endswith("?limit=80&order=desc")
        assert client_headers == [
            {"Accept": "*/*", "Authorization": "Bearer upstream-only"}
        ]
        serialized_headers = json.dumps(client_headers).lower()
        assert "moonmind-browser" not in serialized_headers
        assert "cookie" not in serialized_headers
        assert "csrf" not in serialized_headers
    else:
        assert upstream_calls == []
        assert proxy.resources == []


@pytest.mark.parametrize(
    ("method", "suffix", "payload", "operation"),
    _STOCK_NATIVE_MUTATION_CASES,
)
def test_every_stock_native_http_mutation_has_a_complete_durable_receipt(
    monkeypatch,
    method: str,
    suffix: str,
    payload: dict[str, Any] | None,
    operation: str,
) -> None:
    """Exercise the complete pinned mutation inventory at the router boundary.

    This is intentionally parametrized from the stock route families rather
    than merely checking compatibility-map metadata: every request must reach
    the real authorization, capability, scan, idempotency, credential, and
    durable-receipt path required by MoonLadderStudios/MoonMind#3632.
    """

    monkeypatch.setattr(
        "moonmind.omnigent.native_outbound_scan.resolve_high_security_mode",
        lambda *args, **kwargs: False,
    )
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.resolved_api_token",
        lambda: "upstream-only",
    )
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.resolved_server_url",
        lambda: "https://stock-omnigent.invalid",
    )
    upstream_calls: list[dict[str, Any]] = []
    client_headers: list[dict[str, str]] = []
    response_body = json.dumps(
        {"ok": True, "session_id": _PROVIDER_SESSION_ID, "requestId": "up-1"}
    ).encode()

    class _Content:

        async def iter_chunked(self, _limit: int):
            yield response_body

    class _Response:
        status = 200
        headers = {"content-type": "application/json"}
        content = _Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class _Client:
        def __init__(self, *, headers=None, **_kwargs):
            client_headers.append(dict(headers or {}))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def request(self, request_method: str, url: str, **kwargs):
            upstream_calls.append({"method": request_method, "url": url, **kwargs})
            return _Response()

    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.aiohttp.ClientSession", _Client
    )
    client, _proxy, store = _build()
    path = _path(f"v1/sessions/{_CHAT_BINDING_ID}/{suffix}")
    request_kwargs: dict[str, Any] = {
        "headers": {
            "Idempotency-Key": f"native-{method.lower()}-{operation}",
            "Authorization": "Bearer moonmind-browser",
            "Cookie": "moonmind=session",
            "X-CSRF-Token": "browser-csrf",
        }
    }
    if operation == "workspace_edit" and method == "PATCH":
        payload = {**payload, "expectedSessionEpoch": 2, "expectedProviderProfileGeneration": 4}
    if operation == "resource_upload":
        request_kwargs["files"] = {"file": ("note.txt", b"hello", "text/plain")}
    elif payload is not None:
        request_kwargs["json"] = payload

    response = client.request(method, path, **request_kwargs)

    assert response.status_code == 200
    expected_upstream_calls = 0 if operation == "session_reconnect" else 1
    assert len(upstream_calls) == expected_upstream_calls
    replay_kwargs = dict(request_kwargs)
    if operation == "resource_upload":
        replay_kwargs.pop("files")
        replay_kwargs["content"] = response.request.content
        replay_kwargs["headers"] = dict(response.request.headers)
    replay = client.request(method, path, **replay_kwargs)
    assert replay.status_code == response.status_code
    assert replay.content == response.content
    assert len(upstream_calls) == expected_upstream_calls
    if upstream_calls:
        assert _PROVIDER_SESSION_ID in upstream_calls[0]["url"]
        assert _CHAT_BINDING_ID not in upstream_calls[0]["url"]
        if payload is not None:
            forwarded = json.loads(upstream_calls[0]["data"])
            assert forwarded == {
                key: value for key, value in payload.items()
                if key not in native_ui_compat.NATIVE_HTTP_PRECONDITIONS
            }

        assert client_headers == [
            {
                "Accept": "*/*",
                **(
                    {"Content-Type": response.request.headers["content-type"]}
                    if payload is not None or operation == "resource_upload"
                    else {}
                ),
                "Authorization": "Bearer upstream-only",
                "Idempotency-Key": f"native-{method.lower()}-{operation}",
            }
        ]
        serialized_headers = json.dumps(client_headers).lower()
        assert "moonmind-browser" not in serialized_headers
        assert "cookie" not in serialized_headers
        assert "csrf" not in serialized_headers

    claim = next(entry for entry in store.lifecycle if entry["kind"] == "claim")
    posted_records = [
        entry
        for entry in store.lifecycle
        if entry["kind"] == "record"
        and entry["metadata"].get("controlOutcome") == "posted"
    ]
    assert len(posted_records) == 1
    posted = posted_records[0]
    assert claim["metadata"]["controlType"] == operation
    receipt = posted["metadata"]
    assert receipt["receiptSchemaVersion"] == (
        "moonmind.omnigent.mutation-receipt.v1"
    )
    assert receipt["controlType"] == operation
    assert receipt["actor"] == "operator"
    assert receipt["workflowId"] == "mm:w1"
    assert receipt["runId"] == "run-1"
    assert receipt["stepExecutionId"] == "step-1"
    assert receipt["bridgeSessionId"] == _BRIDGE_SESSION_ID
    assert receipt["providerSessionId"] == _PROVIDER_SESSION_ID
    assert receipt["controlIdempotencyKey"]
    assert receipt["requestTime"]
    assert receipt["dispatchTime"]
    assert receipt["completionTime"]
    assert receipt["normalizedResult"]["statusCode"] == 200


def test_native_http_mutation_response_failure_records_delivery_unknown(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "moonmind.omnigent.native_outbound_scan.resolve_high_security_mode",
        lambda *args, **kwargs: False,
    )

    class _Content:

        async def iter_chunked(self, limit: int):
            for _ in range(17):
                yield b"x" * limit

    class _Response:
        status = 200
        headers = {"content-type": "application/octet-stream"}
        content = _Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def request(self, *_args, **_kwargs):
            return _Response()

    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.aiohttp.ClientSession",
        lambda **_kwargs: _Client(),
    )
    client, _proxy, store = _build()

    response = client.patch(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/resources/environments/default/filesystem/src/main.py"),
        json={"old_text": "before", "new_text": "after"},
        headers={"Idempotency-Key": "native-oversized-response"},
    )
    replay = client.patch(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/resources/environments/default/filesystem/src/main.py"),
        json={"old_text": "before", "new_text": "after"},
        headers={"Idempotency-Key": "native-oversized-response"},
    )

    assert response.status_code == 502
    assert replay.status_code == 409
    unknown = next(
        entry
        for entry in store.lifecycle
        if entry["kind"] == "record"
        and entry["metadata"].get("controlOutcome") == "delivery_unknown"
    )
    assert unknown["metadata"]["controlType"] == "workspace_edit"
    assert unknown["metadata"]["completionTime"]


def test_delete_method_not_allowlisted() -> None:
    client, _proxy, _store = _build()

    response = client.request("DELETE", _path(f"v1/sessions/{_CHAT_BINDING_ID}"))

    assert response.status_code in (404, 405)


# --- Identity substitution ---------------------------------------------------


def test_session_substitution_in_path_is_rejected() -> None:
    client, _proxy, _store = _build()

    response = client.get(_path("v1/sessions/some-other-session"))

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "omnigent_chat_session_substitution"


def test_duplicate_query_identity_values_are_all_validated() -> None:
    client, _proxy, _store = _build()

    response = client.get(
        _path("health") + f"?sessionId=other-session&sessionId={_CHAT_BINDING_ID}"
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "omnigent_chat_session_substitution"


def test_native_wildcard_path_rejects_encoded_traversal() -> None:
    client, _proxy, _store = _build()

    response = client.get(
        _path(
            f"v1/sessions/{_CHAT_BINDING_ID}/resources/environments/default/filesystem/" "%252e%252e/%252e%252e/secret"
        )
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "omnigent_chat_operation_denied"


def test_embedded_mode_rejects_proxy_only_native_transport() -> None:
    client, _proxy, _store = _build(host_protocol_mode="embedded")

    response = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}/resources/terminals"))

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "omnigent_bridge_mode_unsupported"


def test_identity_substitution_in_query_is_rejected() -> None:
    client, _proxy, _store = _build()

    response = client.get(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}"),
        params={"endpoint": "http://evil.internal"},
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "omnigent_chat_identity_substitution"


def test_identity_substitution_in_body_is_rejected() -> None:
    client, _proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={"type": "message", "host_id": "evil-host"},
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "omnigent_chat_identity_substitution"


def test_session_id_body_mismatch_is_rejected() -> None:
    client, _proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={"type": "message", "session_id": "other-session"},
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "omnigent_chat_session_substitution"


def test_identity_substitution_header_is_rejected() -> None:
    client, _proxy, _store = _build()

    response = client.get(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}"),
        headers={"X-Omnigent-Endpoint": "http://evil.internal"},
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "omnigent_chat_identity_substitution"


# --- Credential separation ---------------------------------------------------


def test_moonmind_credentials_cannot_cross_to_upstream() -> None:
    """The client the facade forwards through drops MoonMind credentials and
    injects only the server-side upstream token (OB-§16 rule 7)."""

    client = OmnigentHttpClient(
        base_url="https://omnigent.internal",
        api_token="upstream-secret",
        forward_headers={
            "authorization": "Bearer moonmind-jwt",
            "cookie": "session=abc",
            "x-csrf-token": "csrf",
            "x-moonmind-user": "user-1",
            "x-moonmind-authorization": "internal",
            "content-type": "application/json",
        },
        upstream_header_allowlist=resolved_proxy_forward_headers(),
    )

    headers = client._headers()

    assert headers["Authorization"] == "Bearer upstream-secret"
    assert "moonmind-jwt" not in headers["Authorization"]
    assert "Cookie" not in headers and "cookie" not in headers
    assert not any(name.lower().startswith("x-moonmind") for name in headers)
    assert not any(name.lower() == "x-csrf-token" for name in headers)


# --- Capabilities / read-only ------------------------------------------------


def test_terminal_session_snapshot_is_read_only() -> None:
    client, _proxy, _store = _build(store=_FakeStore(row=_row(status="completed")))

    response = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}"))

    assert response.status_code == 200
    body = response.json()
    assert body["readOnly"] is True
    assert body["capabilities"][CAP_SEND_MESSAGE] is False
    assert body["capabilities"][CAP_VIEW_TRANSCRIPT] is True


def test_terminal_session_rejects_message() -> None:
    client, _proxy, _store = _build(store=_FakeStore(row=_row(status="completed")))

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={"type": "message"},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "omnigent_chat_session_read_only"


def test_session_without_provider_session_is_not_ready() -> None:
    client, _proxy, _store = _build(
        store=_FakeStore(row=_row(omnigent_session_id="", status="declared"))
    )

    response = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}"))

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "omnigent_chat_session_not_ready"


# --- Message / control forwarding -------------------------------------------


def test_message_forwarded_to_bound_provider_session() -> None:
    client, proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={"type": "message", "data": {"content": [{"type": "text", "text": "hi"}]}},
    )

    assert response.status_code == 200
    # Forwarded to the server-owned provider session, not the browser-visible id.
    assert proxy.posted == [
        {"session_id": _PROVIDER_SESSION_ID, "type": "message", "actor": None}
    ]
    # Response is virtualized back to the chatBindingId.
    assert response.json()["session_id"] == _CHAT_BINDING_ID
    assert _PROVIDER_SESSION_ID not in response.text


def test_stop_control_uses_distinct_authority() -> None:
    # The browser facade carries message/interrupt authority only. Destructive
    # session controls (stop/clear/cleanup/terminal_cleanup) need their own
    # authority the facade does not grant, so a caller with sendMessage cannot
    # reach them by naming an off-allowlist event type.
    registry = _fake_registry()
    client, proxy, _store = _build(registry=registry)

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={"type": "stop"},
    )

    assert response.status_code == 200
    registry.revoke_scope.assert_called_once()
    assert proxy.posted == []
    assert proxy.stopped == [_PROVIDER_SESSION_ID]


@pytest.mark.parametrize(
    "event_type",
    ["stop", "stop_session", "clear_session", "cleanup_session", "terminal_cleanup"],
)
def test_destructive_controls_denied_without_distinct_grant(
    event_type: str,
) -> None:
    grants = {name: True for name in CAPABILITY_NAMES}
    grants[required_capability_for_event(event_type)] = False
    row = _row(
        metadata_={
            **_row().metadata_,
            "callerAuthorities": {str(_USER_ID): grants},
        }
    )
    client, proxy, _store = _build(store=_FakeStore(row=row))

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={"type": event_type},
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "omnigent_chat_operation_denied"
    assert proxy.posted == []


def test_resolve_elicitation_persists_scan_evidence_in_mutation_audit(
    monkeypatch,
) -> None:
    # A successful elicitation resolution must persist the bounded native-scan
    # evidence in the durable mutation audit, not discard it, so the exact
    # approval payload's scan is provable after process logs rotate.
    _force_high_security(monkeypatch)
    client, proxy, store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/elicitations/el-9/resolve"),
        json={"decision": "approve", "note": "looks good"},
    )

    assert response.status_code == 200
    posted = next(
        entry
        for entry in store.lifecycle
        if entry["metadata"].get("controlOutcome") == "posted"
        and entry["metadata"].get("controlType") == "resolve_elicitation"
    )
    metadata = posted["metadata"]
    assert metadata.get("scanOutcome") == "allow"
    assert metadata.get("payloadDigest")
    assert metadata.get("scanContractVersion")
    assert metadata.get("scannerPolicyRef")
    assert metadata.get("highSecurityMode") is True
    assert metadata["receiptSchemaVersion"] == "moonmind.omnigent.mutation-receipt.v1"
    assert metadata["actor"] == "operator"
    assert metadata["workflowId"] == "mm:w1"
    assert metadata["runId"] == "run-1"
    assert metadata["stepExecutionId"] == "step-1"
    assert metadata["agentRunId"] == "ar-1"
    assert metadata["bridgeSessionId"] == _BRIDGE_SESSION_ID
    assert metadata["providerSessionId"] == _PROVIDER_SESSION_ID
    assert metadata["moonmindRequestId"]
    assert metadata["requestTime"]
    assert metadata["dispatchTime"]
    assert metadata["completionTime"]
    assert metadata["durableAuditRef"].startswith("omnigent-bridge-event://")


def test_resolve_elicitation_forwarded_to_bound_session() -> None:
    client, proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/elicitations/el-9/resolve"),
        json={"decision": "approve"},
    )

    assert response.status_code == 200
    assert proxy.resolved == [
        {
            "session_id": _PROVIDER_SESSION_ID,
            "elicitation_id": "el-9",
            "payload": {"decision": "approve"},
        }
    ]


def test_message_requires_json_content_type() -> None:
    client, _proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        content="type=message",
        headers={"content-type": "text/plain"},
    )

    assert response.status_code == 415
    assert response.json()["detail"]["code"] == "omnigent_chat_unsupported_media_type"


def test_malformed_json_body_is_rejected() -> None:
    client, _proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        content="{not-json",
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "omnigent_chat_malformed_payload"


def test_oversized_body_is_rejected() -> None:
    client, _proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        content=b"x" * (1 * 1024 * 1024 + 16),
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "omnigent_chat_payload_too_large"


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", [_read_bounded_facade_body, _read_facade_json_body])
async def test_interrupted_chat_body_is_a_client_error(reader) -> None:
    messages = iter(
        [
            {
                "type": "http.request",
                "body": b'{"message":"private partial text',
                "more_body": True,
            },
            {"type": "http.disconnect"},
        ]
    )

    async def receive():
        return next(messages)

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "headers": [(b"content-type", b"application/json")],
        },
        receive=receive,
    )
    with pytest.raises(WorkflowChatFacadeError) as raised:
        await reader(request)

    assert raised.value.status_code == 400
    assert raised.value.code == "omnigent_chat_malformed_payload"
    assert "interrupted" in str(raised.value)
    assert "private partial text" not in str(raised.value)


@pytest.mark.parametrize(
    "suffix", ["events", "resources/environments/default/shell"]
)
def test_interrupted_chat_request_does_not_dispatch(monkeypatch, suffix) -> None:
    async def interrupted_stream(_request):
        yield b'{"message":"private partial text'
        raise ClientDisconnect()

    def forbidden_client(**_kwargs):
        pytest.fail("incomplete request reached upstream transport")

    monkeypatch.setattr(Request, "stream", interrupted_stream)
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.aiohttp.ClientSession", forbidden_client
    )
    client, proxy, store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/{suffix}"), json={"message": "hello"}
    )

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "omnigent_chat_malformed_payload"
    assert "private partial text" not in response.text
    assert proxy.posted == []
    assert not any(entry["kind"] == "claim" for entry in store.lifecycle)


# --- Resources ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("suffix", "operation", "value", "binary"),
    [
        ("resources/environments/default/changes", "changed_files", None, False),
        ("resources/environments/default/filesystem", "workspace_files", None, False),
        (
            "resources/environments/default/filesystem/src/main.py",
            "workspace_file",
            "src/main.py",
            True,
        ),
        (
            "resources/environments/default/diff/src/main.py",
            "workspace_diff",
            "src/main.py",
            True,
        ),
        ("resources/files", "session_files", None, False),
        ("resources/files/file-1/content", "session_file", "file-1", True),
    ],
)
def test_every_stock_resource_read_is_bound_and_authorized(
    suffix: str,
    operation: str,
    value: str | None,
    binary: bool,
) -> None:
    client, proxy, _store = _build()

    response = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}/{suffix}"))

    assert response.status_code == 200
    assert proxy.resources == [(operation, _PROVIDER_SESSION_ID, value)]
    assert _PROVIDER_SESSION_ID not in response.text
    if binary:
        assert response.content == b"RAW-BYTES"


def test_resource_index_delegated_to_bound_session() -> None:
    client, proxy, _store = _build()

    response = client.get(
        _path(
            f"v1/sessions/{_CHAT_BINDING_ID}" "/resources/environments/default/changes"
        )
    )

    assert response.status_code == 200
    assert proxy.resources == [("changed_files", _PROVIDER_SESSION_ID, None)]


def test_resource_file_returns_bytes() -> None:
    client, proxy, _store = _build()

    response = client.get(
        _path(
            f"v1/sessions/{_CHAT_BINDING_ID}"
            "/resources/environments/default/filesystem/src/main.py"
        )
    )

    assert response.status_code == 200
    assert response.content == b"RAW-BYTES"
    assert response.headers["content-type"].startswith("application/octet-stream")
    assert proxy.resources == [("workspace_file", _PROVIDER_SESSION_ID, "src/main.py")]


def test_workspace_diff_media_type() -> None:
    client, proxy, _store = _build()

    response = client.get(
        _path(
            f"v1/sessions/{_CHAT_BINDING_ID}"
            "/resources/environments/default/diff/src/main.py"
        )
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/x-diff")


def test_list_agents_metadata() -> None:
    client, _proxy, _store = _build()

    response = client.get(_path("v1/agents"))

    assert response.status_code == 200
    assert response.json() == [{"id": "agent-1", "name": "codex"}]


def test_liveness_probe_is_local() -> None:
    client, proxy, _store = _build()

    response = client.get(_path("health"))

    assert response.status_code == 200
    body = response.json()
    assert body["chatBindingId"] == _CHAT_BINDING_ID
    assert body["state"] == "available"
    assert body["readOnly"] is False
    assert proxy.resources == []  # never touched upstream


# --- SSE/WebSocket replay, reconnect, and revocation -------------------------


def _websocket_headers(*, origin: str = "http://testserver") -> dict[str, str]:
    return {"Origin": origin}


@pytest.mark.parametrize("cleaned", [False, True])
def test_websocket_stream_delivers_virtualized_events_and_terminal_close(
    cleaned,
) -> None:
    event = _event(
        1,
        metadata={
            "providerSession": _PROVIDER_SESSION_ID,
            "nested": {"session_id": _PROVIDER_SESSION_ID},
        },
    )
    row = _row(status="completed")
    if cleaned:
        row.omnigent_session_id = ""
        row.final_snapshot_ref = "artifact:art_captured"
        row.metadata_["capabilityAuthority"]["providerSessionId"] = _PROVIDER_SESSION_ID
    store = _FakeStore(row=row, events=[event])
    client, _proxy, _store = _build(store=store)

    with client.websocket_connect(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/stream"),
        headers=_websocket_headers(),
    ) as websocket:
        delivered = websocket.receive_json()
        terminal = websocket.receive_json()
        with pytest.raises(WebSocketDisconnect) as closed:
            websocket.receive_json()

    assert delivered["type"] == "bridge_event"
    assert delivered["sequence"] == 1
    assert delivered["data"]["bridgeSessionId"] == _CHAT_BINDING_ID
    assert delivered["data"]["sessionId"] == _CHAT_BINDING_ID
    assert delivered["data"]["session_id"] == _CHAT_BINDING_ID
    assert _PROVIDER_SESSION_ID not in str(delivered)
    assert terminal["type"] == "terminal"
    assert terminal["data"]["status"] == "completed"
    assert closed.value.code == 1000
    # A second read confirms that no final event committed between the page read
    # and terminal-state observation.
    assert store.event_query_keys == [_BRIDGE_SESSION_ID, _BRIDGE_SESSION_ID]


def test_websocket_reconnect_resumes_after_cursor() -> None:
    store = _FakeStore(row=_row(status="completed"), events=[_event(1), _event(2)])
    client, _proxy, _store = _build(store=store)

    with client.websocket_connect(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/stream?cursor=1"),
        headers=_websocket_headers(),
    ) as websocket:
        delivered = websocket.receive_json()
        terminal = websocket.receive_json()

    assert delivered["sequence"] == 2
    assert terminal["type"] == "terminal"


def test_websocket_drains_backlog_without_waiting_for_browser_input(
    monkeypatch,
) -> None:
    # A slow idle poll must never delay pages already present in the journal.
    # Failing instead of sleeping makes this deterministic without timing tests.
    async def no_idle_wait(*_args, **_kwargs):
        raise AssertionError("Replay waited before draining its backlog")

    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.asyncio.wait_for", no_idle_wait
    )
    store = _FakeStore(
        row=_row(status="completed"), events=[_event(n) for n in range(1, 206)]
    )
    client, _proxy, _store = _build(store=store)
    with client.websocket_connect(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/stream"), headers=_websocket_headers()
    ) as websocket:
        delivered = [websocket.receive_json()["sequence"] for _ in range(205)]
        assert websocket.receive_json()["type"] == "terminal"
    assert delivered == list(range(1, 206))


def test_websocket_reports_retention_gap_before_replay() -> None:
    store = _FakeStore(row=_row(status="active"), events=[_event(5), _event(6)])
    client, _proxy, _store = _build(store=store)

    with client.websocket_connect(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/stream"),
        headers=_websocket_headers(),
    ) as websocket:
        gap = websocket.receive_json()
        with pytest.raises(WebSocketDisconnect) as closed:
            websocket.receive_json()

    assert gap == {
        "type": "retention_gap",
        "data": {"requestedAfter": 0, "earliestAvailable": 5},
    }
    assert closed.value.code == 1000


def test_websocket_confirms_terminal_drain_before_closing() -> None:
    class _TerminalRaceStore(_FakeStore):
        async def list_event_page(
            self, bridge_session_id: str, *, after: int, limit: int
        ):
            # An event commits after the page read, before terminal confirmation.
            if limit == 1 and not self._events:
                self._events = [_event(1)]
            return await super().list_event_page(
                bridge_session_id, after=after, limit=limit
            )

    store = _TerminalRaceStore(row=_row(status="completed"))
    client, _proxy, _store = _build(store=store)

    with client.websocket_connect(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/stream"),
        headers=_websocket_headers(),
    ) as websocket:
        delivered = websocket.receive_json()
        terminal = websocket.receive_json()
        with pytest.raises(WebSocketDisconnect) as closed:
            websocket.receive_json()

    assert delivered["type"] == "bridge_event"
    assert delivered["sequence"] == 1
    assert terminal["type"] == "terminal"
    assert closed.value.code == 1000
    # Page, confirmation that finds the event, page, final confirmation.
    assert len(store.event_query_keys) == 4
    assert store.session_reads == 1


@pytest.mark.asyncio
async def test_websocket_stops_reading_once_the_client_disconnects(
    monkeypatch,
) -> None:
    async def authorized(**_kwargs: Any) -> Any:
        return _row()

    async def transcript_grant(_row: Any, _user: Any) -> Any:
        return SimpleNamespace(capabilities={"viewTranscript": True})

    module = "api_service.api.routers.omnigent_bridge"
    monkeypatch.setattr(f"{module}._resolve_and_authorize_chat_binding", authorized)
    monkeypatch.setattr(f"{module}._effective_capabilities", transcript_grant)
    store = _FakeStore(row=_row(status="active"), events=[_event(1)])
    sent: list[dict[str, Any]] = []
    closes: list[int] = []

    class _Socket:
        headers = {"origin": "http://testserver", "host": "testserver"}
        query_params = QueryParams("")
        state = SimpleNamespace()

        async def accept(self) -> None:
            pass

        async def send_json(self, message: dict[str, Any]) -> None:
            sent.append(message)

        async def receive_text(self) -> str:
            raise WebSocketDisconnect(code=1001)

        async def close(self, code: int = 1000, reason: str | None = None) -> None:
            closes.append(code)

    await _stream_workflow_chat_events_websocket(
        websocket=_Socket(),
        chat_binding_id=_CHAT_BINDING_ID,
        match=SimpleNamespace(
            operation=SimpleNamespace(name="stream_events"),
            params={"session_id": _CHAT_BINDING_ID},
        ),
        user=_mock_user(),
        service=_FakeService(_USER_ID),
        store=store,
    )

    assert [message["type"] for message in sent] == ["bridge_event"]
    assert closes == []
    assert store.event_query_keys == [_BRIDGE_SESSION_ID]
    assert store.session_reads == 0


def test_websocket_closes_when_transcript_capability_is_revoked(monkeypatch) -> None:
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge._FACADE_STREAM_REAUTH_EVERY_POLLS",
        1,
    )
    revoked = _row()
    metadata = dict(revoked.metadata_)
    authorities = dict(metadata["callerAuthorities"])
    grants = dict(authorities[str(_USER_ID)])
    grants["viewTranscript"] = False
    authorities[str(_USER_ID)] = grants
    metadata["callerAuthorities"] = authorities
    revoked = _row(metadata_=metadata)
    store = _FakeStore(rows_by_call=[_row(), revoked])
    client, _proxy, _store = _build(store=store)

    with client.websocket_connect(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/stream"),
        headers=_websocket_headers(),
    ) as websocket:
        with pytest.raises(WebSocketDisconnect) as closed:
            websocket.receive_json()

    assert closed.value.code == 4403
    assert closed.value.reason == "omnigent_chat_operation_denied"


@pytest.mark.parametrize("origin", ["", "https://foreign.example"])
def test_websocket_rejects_missing_or_foreign_origin(origin: str) -> None:
    client, _proxy, _store = _build()
    headers = {} if not origin else _websocket_headers(origin=origin)

    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect(
            _path(f"v1/sessions/{_CHAT_BINDING_ID}/stream"), headers=headers
        ):
            pass

    assert closed.value.code == 4403
    assert closed.value.reason == "omnigent_chat_origin_denied"


@pytest.mark.parametrize(
    ("owner_id", "suffix"),
    [
        (uuid4(), f"v1/sessions/{_CHAT_BINDING_ID}/stream"),
        (_USER_ID, "v1/sessions/other-binding/stream"),
        (
            _USER_ID,
            f"v1/sessions/{_CHAT_BINDING_ID}/stream?endpoint=https://upstream.invalid",
        ),
    ],
)
def test_websocket_rejects_unauthorized_or_substituted_identity(
    owner_id: Any, suffix: str
) -> None:
    store = None
    if owner_id != _USER_ID:
        metadata = {**_row().metadata_, "callerAuthorities": {}}
        store = _FakeStore(row=_row(metadata_=metadata))
    client, _proxy, _store = _build(owner_id=owner_id, store=store)

    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect(_path(suffix), headers=_websocket_headers()):
            pass

    assert closed.value.code == 4404


def test_websocket_closes_when_authority_is_revoked_midstream(monkeypatch) -> None:
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge._FACADE_STREAM_REAUTH_EVERY_POLLS",
        1,
    )
    metadata = {**_row().metadata_, "callerAuthorities": {}}
    store = _FakeStore(rows_by_call=[_row(), _row(metadata_=metadata)])
    client, _proxy, _store = _build(store=store)

    with client.websocket_connect(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/stream"),
        headers=_websocket_headers(),
    ) as websocket:
        with pytest.raises(WebSocketDisconnect) as closed:
            websocket.receive_json()

    assert closed.value.code == 4403
    assert closed.value.reason == "omnigent_chat_binding_unknown"
    assert store.event_query_keys == []


def _native(
    sequence: int,
    event_type: str,
    frame: dict[str, Any],
    *,
    normalized_status: str | None = "running",
    visible: bool = True,
) -> SimpleNamespace:
    """A journal row carrying the native frame recorded at normalization."""

    metadata: dict[str, Any] = {"nativeFrame": frame}
    if not visible:
        metadata["moonmind"] = {"workflowChatVisible": False}
    return _event(
        sequence,
        metadata=metadata,
        event_type=event_type,
        normalized_status=normalized_status,
    )


def _status(sequence: int, status: str) -> SimpleNamespace:
    return _native(
        sequence,
        "session.status",
        {"conversation_id": _PROVIDER_SESSION_ID, "status": status},
        normalized_status=status,
    )


def _delta(sequence: int, text: str) -> SimpleNamespace:
    return _native(sequence, "response.output_text.delta", {"delta": text})


def _item_done(sequence: int, text: str) -> SimpleNamespace:
    item = {
        "id": f"msg-{sequence}",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }
    return _native(sequence, "response.output_item.done", {"item": item})


def _frame(event_type: str, payload: dict[str, Any], *, sequence: int | None) -> str:
    data = json.dumps({"type": event_type, **payload}, separators=(",", ":"))
    prefix = "" if sequence is None else f"id: {sequence}\n"
    return f"{prefix}event: {event_type}\ndata: {data}\n\n"


def _session_status(status: str, *, sequence: int | None = None, **extra: Any) -> str:
    payload = {"conversation_id": _CHAT_BINDING_ID, "status": status, **extra}
    return _frame("session.status", payload, sequence=sequence)


def _stream(client: TestClient, query: str = "", **kwargs: Any):
    return client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}/stream{query}"), **kwargs)


@pytest.fixture
def _quick_stream(monkeypatch):
    """Poll without sleeping and give up after one idle poll."""

    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge._BRIDGE_STREAM_POLL_SECONDS", 0
    )
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge._BRIDGE_STREAM_MAX_IDLE_POLLS", 1
    )


def test_stream_replays_from_cursor_and_terminates() -> None:
    store = _FakeStore(
        row=_row(status="completed"),
        events=[_status(1, "running"), _delta(2, "hello")],
    )
    client, _proxy, _store = _build(store=store)

    response = _stream(client)

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.text == (
        _session_status("running", sequence=1)
        + _frame("response.output_text.delta", {"delta": "hello"}, sequence=2)
        + _session_status("idle")
        + "data: [DONE]\n\n"
    )


def test_stream_failed_session_ends_with_its_failure() -> None:
    row = _row(status="failed", terminal_refs={"failureCode": "host_lost"})
    client, _proxy, _store = _build(store=_FakeStore(row=row, events=[]))

    response = _stream(client)

    assert response.text == (
        _session_status(
            "failed",
            error={"code": "host_lost", "message": "The agent session ended: failed."},
        )
        + "data: [DONE]\n\n"
    )


def test_stream_idle_expiry_is_not_a_completion(_quick_stream) -> None:
    store = _FakeStore(row=_row(status="active"), events=[_status(1, "running")])
    client, _proxy, _store = _build(store=store)

    response = _stream(client)

    assert response.text == _session_status("running", sequence=1) + ": keepalive\n\n"
    # A running session is known from the journal read; its row is not loaded.
    assert store.session_reads == 0


def test_stream_confirms_terminal_drain_before_done() -> None:
    class _RaceStore(_FakeStore):
        async def list_event_page(
            self, bridge_session_id: str, *, after: int, limit: int
        ):
            # An event commits after the page read, before terminal confirmation.
            if limit == 1 and not self._events:
                self._events = [_delta(1, "late")]
            return await super().list_event_page(
                bridge_session_id, after=after, limit=limit
            )

    store = _RaceStore(row=_row(status="completed"))
    client, _proxy, _store = _build(store=store)

    response = _stream(client)

    assert response.text == (
        _frame("response.output_text.delta", {"delta": "late"}, sequence=1)
        + _session_status("idle")
        + "data: [DONE]\n\n"
    )
    # Page, confirmation that finds the event, page, final confirmation.
    assert len(store.event_query_keys) == 4
    assert store.session_reads == 1


@pytest.mark.asyncio
async def test_stream_stops_reading_once_the_client_disconnects(monkeypatch) -> None:
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge._BRIDGE_STREAM_POLL_SECONDS", 0
    )
    store = _FakeStore(row=_row(status="active"), events=[_delta(1, "a")])
    checks = []

    class _Request:
        async def is_disconnected(self) -> bool:
            checks.append(True)
            return len(checks) > 1

    frames = [
        frame
        async for frame in _stream_workflow_chat_events(
            request=_Request(),
            chat_binding_id=_CHAT_BINDING_ID,
            bridge_session_id=_BRIDGE_SESSION_ID,
            provider_session_id=_PROVIDER_SESSION_ID,
            response_provider_session_id=_PROVIDER_SESSION_ID,
            initial_cursor=0,
            user=object(),
            service=None,
            store=store,
        )
    ]

    assert frames == [
        _frame("response.output_text.delta", {"delta": "a"}, sequence=1),
        ": keepalive\n\n",
    ]
    assert store.event_query_keys == [_BRIDGE_SESSION_ID]
    assert store.session_reads == 0


def test_cleaned_terminal_sse_replay_redacts_retained_provider_identity() -> None:
    row = _row(
        status="completed",
        omnigent_session_id="",
        final_snapshot_ref="artifact:art_captured",
    )
    row.metadata_["capabilityAuthority"]["providerSessionId"] = _PROVIDER_SESSION_ID
    event = _native(
        1,
        "response.created",
        {
            "response": {
                "id": "resp-1",
                "conversation_id": _PROVIDER_SESSION_ID,
                "nested": {"session_id": _PROVIDER_SESSION_ID},
            }
        },
    )
    client, _proxy, _store = _build(store=_FakeStore(row=row, events=[event]))

    response = _stream(client)

    assert response.status_code == 200
    assert response.text.endswith("data: [DONE]\n\n")
    assert _PROVIDER_SESSION_ID not in response.text
    assert f'"conversation_id":"{_CHAT_BINDING_ID}"' in response.text
    assert f'"session_id":"{_CHAT_BINDING_ID}"' in response.text
    # A response keeps its own id; only the session identity is virtual.
    assert '"id":"resp-1"' in response.text


def test_stream_skips_hidden_rows_and_other_sessions_frames(_quick_stream) -> None:
    hidden = _native(1, "response.output_text.delta", {"delta": "lease"}, visible=False)
    child = _native(
        2,
        "session.status",
        {"conversation_id": "child-session", "status": "running"},
    )
    store = _FakeStore(
        row=_row(status="active"), events=[hidden, child, _delta(3, "hi")]
    )
    client, _proxy, _store = _build(store=store)

    response = _stream(client)

    assert response.text == (
        _frame("response.output_text.delta", {"delta": "hi"}, sequence=3)
        + ": keepalive\n\n"
    )


def _child_status(sequence: int, status: str) -> SimpleNamespace:
    return _native(
        sequence,
        "session.status",
        {"conversation_id": "child-session", "status": status},
        normalized_status=status,
    )


def test_stream_without_cursor_ignores_other_sessions_turn_ends(_quick_stream) -> None:
    hidden_end = _native(
        4, "response.completed", {}, normalized_status="completed", visible=False
    )
    events = [
        _status(1, "running"),
        _delta(2, "Hello "),
        _child_status(3, "idle"),
        hidden_end,
        _delta(5, "world"),
    ]
    client, _proxy, _store = _build(
        store=_FakeStore(row=_row(status="active"), events=events)
    )

    response = _stream(client)

    # A sub-agent's idle status or a hidden row does not end the bound turn.
    assert response.text == (
        _session_status("running", sequence=1)
        + _frame("response.output_text.delta", {"delta": "Hello "}, sequence=2)
        + _frame("response.output_text.delta", {"delta": "world"}, sequence=5)
        + ": keepalive\n\n"
    )


def test_stream_turn_tracking_ignores_other_sessions_statuses(_quick_stream) -> None:
    events = [
        _event(1, event_type="session.status", normalized_status="running"),
        _event(2, event_type="response.output_text.delta"),
        _child_status(3, "idle"),
        _child_status(4, "running"),
        _delta(5, "tail of a message missing its start"),
    ]
    client, _proxy, _store = _build(
        store=_FakeStore(row=_row(status="active"), events=events)
    )

    response = _stream(client, "?cursor=0")

    # A sub-agent's new turn does not close the bound turn's content gap.
    assert response.text == _session_status("running", sequence=1) + ": keepalive\n\n"


def test_stream_without_cursor_replays_only_the_open_turn(_quick_stream) -> None:
    events = [
        _status(1, "running"),
        _delta(2, "old"),
        _item_done(3, "old"),
        _status(4, "idle"),
        _status(5, "running"),
        _delta(6, "new"),
    ]
    client, _proxy, store = _build(
        store=_FakeStore(row=_row(status="active"), events=events)
    )

    response = _stream(client)

    assert response.text == (
        _session_status("running", sequence=5)
        + _frame("response.output_text.delta", {"delta": "new"}, sequence=6)
        + ": keepalive\n\n"
    )
    assert store.kind_query_keys == [_BRIDGE_SESSION_ID]


def test_stream_without_cursor_leaves_committed_text_to_its_item(_quick_stream) -> None:
    events = [
        _status(1, "running"),
        _delta(2, "done"),
        _item_done(3, "done"),
        _delta(4, "more"),
    ]
    client, _proxy, _store = _build(
        store=_FakeStore(row=_row(status="active"), events=events)
    )

    response = _stream(client)

    assert '"delta":"done"' not in response.text
    assert "id: 3\n" in response.text
    assert '"delta":"more"' in response.text


def test_stream_without_cursor_joins_a_long_turn_at_its_next_row(
    _quick_stream, monkeypatch
) -> None:
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge._CHAT_STREAM_CATCH_UP_ROWS", 2
    )
    events = [_status(1, "running"), _delta(2, "a"), _delta(3, "b")]
    client, _proxy, _store = _build(
        store=_FakeStore(row=_row(status="active"), events=events)
    )

    response = _stream(client)

    assert response.text == ": keepalive\n\n"


def test_stream_settles_turns_recorded_without_frames(_quick_stream) -> None:
    events = [
        _event(1, event_type="session.status", normalized_status="running"),
        _event(2, event_type="response.output_text.delta"),
        _delta(3, "after a gap"),
        _event(4, event_type="response.completed", normalized_status="completed"),
        _status(5, "running"),
        _delta(6, "next turn"),
    ]
    client, _proxy, _store = _build(
        store=_FakeStore(row=_row(status="active"), events=events)
    )

    response = _stream(client, "?cursor=0")

    # Text missing its start is not shown; the turn still settles, and the
    # next turn streams.
    assert response.text == (
        _session_status("running", sequence=1)
        + _session_status("idle", sequence=4)
        + _session_status("running", sequence=5)
        + _frame("response.output_text.delta", {"delta": "next turn"}, sequence=6)
        + ": keepalive\n\n"
    )


def test_stream_last_event_id_resumes_after_delivered() -> None:
    store = _FakeStore(
        row=_row(status="completed"), events=[_delta(1, "a"), _delta(2, "b")]
    )
    client, _proxy, _store = _build(store=store)

    response = _stream(client, headers={"Last-Event-ID": "1"})

    assert response.status_code == 200
    assert "id: 2\n" in response.text
    assert "id: 1\n" not in response.text
    assert store.kind_query_keys == []


def test_stream_reports_retention_gap() -> None:
    store = _FakeStore(
        row=_row(status="completed"), events=[_delta(5, "a"), _delta(6, "b")]
    )
    client, _proxy, _store = _build(store=store)

    response = _stream(client, "?cursor=1")

    # Not a completion: the client reconnects and rereads the session.
    assert response.status_code == 200
    assert response.text == ": retention_gap requested_after=1 earliest_available=5\n\n"


def test_stream_stops_when_authority_revoked_midstream(monkeypatch) -> None:
    # Force reauthorization on the first poll so the revoked authority is
    # observed immediately rather than after the default cadence. The setattr
    # target is addressed by dotted path so the module is not imported twice.
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge._FACADE_STREAM_REAUTH_EVERY_POLLS",
        1,
    )
    metadata = {**_row().metadata_, "callerAuthorities": {}}
    store = _FakeStore(
        rows_by_call=[_row(), _row(metadata_=metadata)], events=[_delta(1, "a")]
    )
    # Revoke the durable sharing grant after the connection is admitted.
    client, _proxy, _store = _build(store=store)

    response = _stream(client)

    # Ending without [DONE] makes the client reconnect, which is refused.
    assert response.status_code == 200
    assert response.text == ": omnigent_chat_binding_unknown\n\n"
    assert store.event_query_keys == []


def test_observability_payloads_leave_out_the_native_frame() -> None:
    event = _native(1, "response.output_text.delta", {"delta": "a"})
    event.metadata_["moonmind"] = {"workflowChatVisible": True}

    payload = _bridge_event_payload(event)

    assert "nativeFrame" not in payload["metadata"]
    assert payload["metadata"]["moonmind"] == {"workflowChatVisible": True}
    assert event.metadata_["nativeFrame"] == {"delta": "a"}


# --- Primitive-level coverage ------------------------------------------------


def test_match_facade_operation_allowlist() -> None:
    assert match_facade_operation("GET", "v1/agents").operation.name == "list_agents"
    assert match_facade_operation("GET", "health").operation.name == "liveness"
    match = match_facade_operation("POST", "v1/sessions/abc/events")
    assert match.operation.name == "post_event"
    assert match.params["session_id"] == "abc"
    # Not allowlisted: generic reverse-proxy targets and wrong methods.
    assert match_facade_operation("POST", "v1/sessions") is None
    assert match_facade_operation("GET", "v1/sessions/abc/events") is None
    assert match_facade_operation("DELETE", "v1/sessions/abc") is None
    assert match_facade_operation("GET", "../../etc/passwd") is None


def test_recompute_capabilities_read_only_when_terminal() -> None:
    active = recompute_capabilities("active")
    terminal = recompute_capabilities("completed")

    assert active[CAP_SEND_MESSAGE] is True
    assert terminal[CAP_SEND_MESSAGE] is False
    assert terminal[CAP_VIEW_TRANSCRIPT] is True
    # Authority-boundary capabilities are never granted through the facade.
    assert active["changeModel"] is False
    assert active["mutateWorkspace"] is False


@pytest.mark.parametrize(
    "kwargs",
    [
        {"path_session_id": "other"},
        {"path_session_id": None, "query": {"host_id": "x"}},
        {"path_session_id": None, "body": {"type": "message", "endpoint": "x"}},
        {"path_session_id": None, "body": {"metadata": {"model": "gpt"}}},
        {"path_session_id": None, "headers": {"x-provider-session-id": "x"}},
    ],
)
def test_identity_guard_fails_closed(kwargs) -> None:
    with pytest.raises(WorkflowChatFacadeError):
        assert_no_identity_substitution(chat_binding_id=_CHAT_BINDING_ID, **kwargs)


def test_identity_guard_allows_bound_session_echo() -> None:
    # The bound id may legitimately be echoed in the body/query.
    assert_no_identity_substitution(
        chat_binding_id=_CHAT_BINDING_ID,
        path_session_id=_CHAT_BINDING_ID,
        query={"since": "3"},
        body={"type": "message", "session_id": _CHAT_BINDING_ID},
        headers={"content-type": "application/json"},
    )


# --- Capability policy intersection ------------------------------------------


def test_recompute_capabilities_intersects_binding_policy() -> None:
    # A stored policy that disables sendMessage must remove it even on a live,
    # non-terminal session; it can never re-grant a status-denied capability.
    caps = recompute_capabilities("active", policy_capabilities={"sendMessage": False})
    assert caps[CAP_SEND_MESSAGE] is False
    assert caps[CAP_INTERRUPT_TURN] is True
    assert caps[CAP_VIEW_TRANSCRIPT] is True

    # A policy cannot grant a mutation on a terminal (read-only) session.
    terminal = recompute_capabilities(
        "completed", policy_capabilities={"sendMessage": True}
    )
    assert terminal[CAP_SEND_MESSAGE] is False


def test_message_denied_when_policy_disables_send() -> None:
    row = _row()
    authority = row.metadata_["capabilityAuthority"]
    authority["launchPolicy"] = {**authority["launchPolicy"], "sendMessage": False}
    client, proxy, _store = _build(store=_FakeStore(row=row))

    snapshot = client.get(_path("health"))
    assert snapshot.status_code == 200
    assert snapshot.json()["capabilities"][CAP_SEND_MESSAGE] is False
    assert snapshot.json()["disabledReasons"][CAP_SEND_MESSAGE] == "launch_policy_denied"

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={"type": "message", "data": {"content": [{"type": "text", "text": "hi"}]}},
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "omnigent_chat_operation_denied"
    assert proxy.posted == []


# --- Composer event allowlist ------------------------------------------------


def test_required_capability_for_event_allowlist() -> None:
    assert required_capability_for_event("message") == CAP_SEND_MESSAGE
    assert required_capability_for_event("user.message") == CAP_SEND_MESSAGE
    assert required_capability_for_event("interrupt") == CAP_INTERRUPT_TURN
    assert required_capability_for_event("stop_session") == "stopSession"
    assert required_capability_for_event("clear_session") == "replaceSession"
    assert required_capability_for_event("harvest_session") == "harvestEvidence"
    assert required_capability_for_event("cleanup_session") == "cleanupSession"
    assert required_capability_for_event("weird") == CAP_CONTROL_UNSUPPORTED


def test_interrupt_is_forwarded() -> None:
    client, proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={"type": "interrupt"},
    )

    assert response.status_code == 200
    assert proxy.posted == [
        {"session_id": _PROVIDER_SESSION_ID, "type": "interrupt", "actor": None}
    ]


# --- Recursive identity guard ------------------------------------------------


def test_identity_guard_scans_nested_body_and_lists() -> None:
    # A forbidden identity hidden inside nested event data or a list item is
    # rejected, not only the body root and one metadata mapping.
    with pytest.raises(WorkflowChatFacadeError):
        assert_no_identity_substitution(
            chat_binding_id=_CHAT_BINDING_ID,
            path_session_id=None,
            body={"type": "message", "data": {"endpoint": "http://evil"}},
        )
    with pytest.raises(WorkflowChatFacadeError):
        assert_no_identity_substitution(
            chat_binding_id=_CHAT_BINDING_ID,
            path_session_id=None,
            body={"type": "message", "items": [{"provider_session_id": "other"}]},
        )
    with pytest.raises(WorkflowChatFacadeError):
        assert_no_identity_substitution(
            chat_binding_id=_CHAT_BINDING_ID,
            path_session_id=None,
            body={"data": {"session_id": "other-session"}},
        )


def test_nested_identity_substitution_rejected_via_router() -> None:
    client, _proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={"type": "message", "data": {"provider_session_id": "other"}},
    )

    assert response.status_code == 403
    # ``provider_session_id`` is a forbidden server-owned identity key, hidden a
    # level deep inside event ``data`` — the recursive scan still rejects it.
    assert response.json()["detail"]["code"] == "omnigent_chat_identity_substitution"


# --- Recursive topology redaction --------------------------------------------


def test_list_response_topology_redacted_recursively() -> None:
    class _TopoProxy(_FakeProxy):
        async def list_agents(self):
            return [
                {
                    "id": "agent-1",
                    "endpoint": "http://internal",
                    "host_id": "host-1",
                    "runner_id": "runner-1",
                    "nested": {"moonmind": {"secret": True}, "keep": "ok"},
                }
            ]

    client, _proxy, _store = _build(proxy=_TopoProxy())

    response = client.get(_path("v1/agents"))

    assert response.status_code == 200
    body = response.json()
    assert body[0]["id"] == "agent-1"
    # Topology keys are dropped at every mapping depth, not only the root.
    assert "endpoint" not in body[0]
    assert "host_id" not in body[0]
    assert "runner_id" not in body[0]
    assert body[0]["nested"] == {"keep": "ok"}
    assert "internal" not in response.text


# --- Outbound secret scan (fail-closed high-security mode) -------------------


def _force_high_security(monkeypatch) -> None:
    # The native-scan contract resolves the effective mode through the function
    # bound in its own namespace, so patch it there to force high-security mode
    # for the whole outbound-scan path under test.
    monkeypatch.setattr(
        "moonmind.omnigent.native_outbound_scan.resolve_high_security_mode",
        lambda *a, **k: True,
    )


def test_high_security_blocks_secret_bearing_message(monkeypatch) -> None:
    _force_high_security(monkeypatch)
    client, proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={
            "type": "message",
            "data": {"content": [{"type": "text", "text": "ghp_" + "a" * 36}]},
        },
    )

    assert response.status_code == 403
    detail = response.json()["detail"]
    assert detail["code"] == "omnigent_chat_content_blocked"
    # Only the redacted finding category + safe location are surfaced, never the
    # detected value or the message body.
    assert detail["findings"] == [
        {"category": "token", "location": "body.data.content[0].text"}
    ]
    assert "ghp_" not in response.text
    # The blocked content never reached the provider.
    assert proxy.posted == []


def test_high_security_allows_clean_message_and_forwards(monkeypatch) -> None:
    _force_high_security(monkeypatch)
    client, proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={"type": "message", "data": {"content": [{"type": "text", "text": "hi"}]}},
    )

    assert response.status_code == 200
    # A clean message is forwarded unchanged after an allow result.
    assert len(proxy.posted) == 1


def test_high_security_disabled_forwards_original_unchanged(monkeypatch) -> None:
    # Default (disabled) mode: the scan returns allow and the payload forwards
    # unchanged even when it would look secret-like under high-security mode.
    monkeypatch.setattr(
        "moonmind.omnigent.native_outbound_scan.resolve_high_security_mode",
        lambda *a, **k: False,
    )
    client, proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={
            "type": "message",
            "data": {"content": [{"type": "text", "text": "ghp_" + "a" * 36}]},
        },
    )

    assert response.status_code == 200
    assert len(proxy.posted) == 1


def test_high_security_fails_closed_on_uninspectable_binary_part(monkeypatch) -> None:
    _force_high_security(monkeypatch)
    client, proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={
            "type": "message",
            "data": {"content": [{"type": "input_image", "image_url": "blob://x"}]},
        },
    )

    # A binary/opaque part is outside the text-scan contract: enforcement is
    # unavailable, distinct from a content block, and nothing is forwarded.
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "omnigent_chat_enforcement_unavailable"
    assert proxy.posted == []


def test_high_security_scanner_error_fails_closed(monkeypatch) -> None:
    _force_high_security(monkeypatch)

    def _boom(*_a, **_k):
        raise RuntimeError("scanner down")

    monkeypatch.setattr(
        "moonmind.omnigent.native_outbound_scan.scan_outbound_bundle", _boom
    )
    client, proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={"type": "message", "data": {"content": [{"type": "text", "text": "hi"}]}},
    )

    # An unavailable/erroring scanner fails closed rather than forwarding.
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "omnigent_chat_enforcement_unavailable"
    assert proxy.posted == []


def test_high_security_scans_elicitation_response(monkeypatch) -> None:
    _force_high_security(monkeypatch)
    client, proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/elicitations/el-9/resolve"),
        json={"decision": "approve", "note": "token=" + "z" * 24},
    )

    # Approval-response text is a scanned outbound surface and blocks on a secret.
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "omnigent_chat_content_blocked"
    assert proxy.resolved == []


def test_message_claim_records_scanned_payload_digest(monkeypatch) -> None:
    _force_high_security(monkeypatch)
    client, proxy, store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={"type": "message", "data": {"content": [{"type": "text", "text": "hi"}]}},
    )

    assert response.status_code == 200
    # The idempotency claim durably names the exact payload that passed the scan,
    # so an allow result cannot be reused after the content changes.
    claim = next(entry for entry in store.lifecycle if entry["kind"] == "claim")
    assert claim["metadata"].get("scannedPayloadDigest")
    assert claim["metadata"]["receiptSchemaVersion"] == (
        "moonmind.omnigent.mutation-receipt.v1"
    )
    assert claim["metadata"]["controlOutcome"] == "pending"
    assert claim["metadata"]["requestTime"]
    assert not any(
        entry["kind"] == "record"
        and entry["metadata"].get("controlOutcome") == "pending"
        for entry in store.lifecycle
    )


@pytest.mark.asyncio
async def test_canonical_settlement_suppresses_facade_ledger_redelivery() -> None:
    store = _FakeStore()

    async def claim_canonical_turn_command(**_kwargs: Any) -> Any:
        return SimpleNamespace(outcome=ControlPlaneOutcome.ALREADY_APPLIED)

    store.claim_canonical_turn_command = claim_canonical_turn_command  # type: ignore[attr-defined]

    claimed = await _claim_facade_message(
        store=store,  # type: ignore[arg-type]
        row=_row(),
        event_type="message",
        actor="operator",
        idempotency_key="canonical-replay-1",
        payload_digest="sha256:" + "a" * 64,
    )

    assert claimed is False
    assert store.lifecycle == []


@pytest.mark.asyncio
async def test_canonical_admission_rejection_is_a_session_not_ready_conflict() -> None:
    """A refused admission is actionable, not a Workflow Chat server error.

    The canonical claim raises ``CanonicalTurnAdmissionRejected`` when the
    session cannot accept the turn -- notably once cleanup has completed. Only
    ``CanonicalTurnAuthorityUnavailable`` was translated, so chat messages,
    steering frames, and facade approvals surfaced a 500 instead of the typed
    409 the provider-session endpoint already returns.
    """

    store = _FakeStore()

    async def claim_canonical_turn_command(**_kwargs: Any) -> Any:
        raise CanonicalTurnAdmissionRejected(
            SessionResumeOutcome(
                decision=SessionResumeDecision.COLD_RESTORE,
                reason_codes=("cleanup_complete",),
            )
        )

    store.claim_canonical_turn_command = claim_canonical_turn_command  # type: ignore[attr-defined]

    with pytest.raises(WorkflowChatFacadeError) as excinfo:
        await _claim_facade_message(
            store=store,  # type: ignore[arg-type]
            row=_row(),
            event_type="message",
            actor="operator",
            idempotency_key="cleanup-complete-1",
            payload_digest="sha256:" + "a" * 64,
        )

    assert excinfo.value.status_code == 409
    assert excinfo.value.code == CODE_SESSION_NOT_READY
    assert "cold_restore" in str(excinfo.value)
    assert store.lifecycle == []


# --- Approval authority ------------------------------------------------------


def test_resolve_elicitation_denied_when_policy_disables_approval() -> None:
    row = _row()
    authority = row.metadata_["capabilityAuthority"]
    authority["launchPolicy"] = {
        **authority["launchPolicy"],
        "resolveElicitation": False,
    }
    client, proxy, _store = _build(store=_FakeStore(row=row))

    snapshot = client.get(_path("health"))
    assert snapshot.status_code == 200
    assert snapshot.json()["capabilities"]["resolveElicitation"] is False
    assert (
        snapshot.json()["disabledReasons"]["resolveElicitation"] == "launch_policy_denied"
    )

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/elicitations/el-9/resolve"),
        json={"decision": "approve"},
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "omnigent_chat_operation_denied"
    assert proxy.resolved == []


# --- Idempotent message submission -------------------------------------------


def test_message_idempotency_key_dedupes_replay() -> None:
    client, proxy, store = _build()
    headers = {"Idempotency-Key": "browser-retry-1"}
    payload = {"type": "message", "data": {"content": [{"type": "text", "text": "hi"}]}}

    first = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"), json=payload, headers=headers
    )
    second = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"), json=payload, headers=headers
    )

    assert first.status_code == 200
    assert second.status_code == 200
    # Exactly one provider turn was issued despite the retry.
    assert len(proxy.posted) == 1
    # A duplicate receives the canonical persisted prior result, not a newly
    # synthesized acknowledgement with different semantics.
    assert second.json() == first.json()


def test_message_idempotency_key_reuse_with_different_payload_conflicts() -> None:
    # Reusing an accepted key for a *different* message must not be reported as a
    # benign deduplication (which would silently drop the changed message); it
    # fails closed so the changed content is never forwarded unacknowledged.
    client, proxy, store = _build()
    headers = {"Idempotency-Key": "browser-retry-1"}
    first = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={"type": "message", "data": {"content": [{"type": "text", "text": "hi"}]}},
        headers=headers,
    )
    second = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={
            "type": "message",
            "data": {"content": [{"type": "text", "text": "changed"}]},
        },
        headers=headers,
    )

    assert first.status_code == 200
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "omnigent_chat_idempotency_conflict"
    # The conflicting second message was never forwarded to the provider.
    assert len(proxy.posted) == 1


def test_message_records_durable_control_audit() -> None:
    client, proxy, store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={"type": "message", "data": {"content": [{"type": "text", "text": "hi"}]}},
    )

    assert response.status_code == 200
    # A durable claim (idempotency) and a durable "posted" control audit exist.
    kinds = {entry["kind"] for entry in store.lifecycle}
    assert "claim" in kinds
    assert any(
        entry["metadata"].get("controlOutcome") == "posted" for entry in store.lifecycle
    )


def test_message_receipt_retains_caller_compare_and_set_values() -> None:
    client, _proxy, store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={
            "type": "message",
            "expectedSessionEpoch": 2,
            "expectedTerminalState": "active",
            "expectedAgentProfileDigest": "sha256:agent",
            "expectedProviderProfileGeneration": 4,
            "expectedLaunchSnapshotRef": "artifact://launch",
            "expectedPolicyDigest": "sha256:policy",
            "data": {"content": [{"type": "text", "text": "hi"}]},
        },
    )

    assert response.status_code == 200
    receipts = [
        entry["metadata"]
        for entry in store.lifecycle
        if entry["metadata"].get("receiptSchemaVersion")
    ]
    assert receipts
    assert all(item["expectedSessionEpoch"] == 2 for item in receipts)
    assert all(item["expectedTerminalState"] == "active" for item in receipts)
    assert all(
        item["expectedAgentProfileDigest"] == "sha256:agent" for item in receipts
    )
    assert all(item["expectedProviderProfileGeneration"] == 4 for item in receipts)
    assert all(
        item["expectedLaunchSnapshotRef"] == "artifact://launch" for item in receipts
    )
    assert all(item["expectedPolicyDigest"] == "sha256:policy" for item in receipts)


# --- Mutation-handoff revalidation (compare-and-set) -------------------------


def test_message_rejected_when_session_terminalizes_midrequest() -> None:
    # The row is active when first loaded, then terminal on the handoff re-read.
    store = _FakeStore(rows_by_call=[_row(status="active"), _row(status="completed")])
    client, proxy, _store = _build(store=store)

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={"type": "message", "data": {"content": [{"type": "text", "text": "hi"}]}},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "omnigent_chat_session_read_only"
    assert proxy.posted == []


def test_message_rejects_caller_supplied_stale_session_epoch() -> None:
    client, proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={
            "type": "message",
            "expectedSessionEpoch": 1,
            "data": {"content": [{"type": "text", "text": "hi"}]},
        },
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "omnigent_chat_session_not_ready"
    assert proxy.posted == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("expectedAgentProfileDigest", "sha256:stale"),
        ("expectedProviderProfileGeneration", 3),
        ("expectedLaunchSnapshotRef", "artifact://stale-launch"),
        ("expectedPolicyDigest", "sha256:stale-policy"),
    ],
)
def test_message_rejects_stale_immutable_authority(field: str, value: Any) -> None:
    client, proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
        json={
            "type": "message",
            field: value,
            "data": {"content": [{"type": "text", "text": "hi"}]},
        },
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "omnigent_chat_session_not_ready"
    assert proxy.posted == []


def test_elicitation_rejects_caller_supplied_wrong_elicitation() -> None:
    client, proxy, _store = _build()

    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/elicitations/el-9/resolve"),
        json={"decision": "approve", "expectedElicitation": "el-other"},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "omnigent_chat_session_not_ready"
    assert proxy.resolved == []


# --- Terminal durable read after provider cleanup ----------------------------


def test_terminal_binding_serves_durable_snapshot_without_provider_session() -> None:
    store = _FakeStore(
        row=_row(
            status="completed",
            omnigent_session_id="",
            terminal_refs={"summary": "done"},
            diagnostics_ref="art://diag",
        )
    )
    client, proxy, _store = _build(store=store)

    response = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}"))

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == _CHAT_BINDING_ID
    assert body["readOnly"] is True
    assert body["providerSessionAvailable"] is False
    # Served from the durable projection; no upstream get_session call was made.
    assert proxy.sessions == []


def test_terminal_catalog_contains_durable_session_without_provider_session() -> None:
    store = _FakeStore(
        row=_row(
            status="completed",
            omnigent_session_id="",
            terminal_refs={"summary": "done"},
            diagnostics_ref="art://diag",
        )
    )
    client, proxy, _store = _build(store=store)

    response = client.get(_path("v1/sessions"))

    assert response.status_code == 200
    body = response.json()
    assert [item["id"] for item in body["data"]] == [_CHAT_BINDING_ID]
    assert body["data"][0]["readOnly"] is True
    assert body["has_more"] is False
    assert proxy.sessions == []


@pytest.mark.parametrize(
    "retained_embedded", [False, True], ids=["shared", "retired-embedded"]
)
@pytest.mark.parametrize(
    "provider_present", [False, True], ids=["cleaned", "recorded-id"]
)
def test_terminal_items_page_uses_captured_snapshot_after_provider_cleanup(
    monkeypatch,
    retained_embedded: bool,
    provider_present: bool,
) -> None:
    metadata = dict(_row().metadata_)
    if retained_embedded:
        metadata["hostProtocolMode"] = HOST_PROTOCOL_MODE_EMBEDDED
    authority = dict(metadata["capabilityAuthority"])
    authority["providerSessionId"] = _PROVIDER_SESSION_ID
    metadata["capabilityAuthority"] = authority
    store = _FakeStore(
        row=_row(
            status="completed",
            omnigent_session_id=_PROVIDER_SESSION_ID if provider_present else "",
            final_snapshot_ref="artifact://omnigent/captured-final",
            metadata_=metadata,
        )
    )

    class _Gateway:
        async def read_text(self, artifact_ref: str) -> str:
            assert artifact_ref == "artifact://omnigent/captured-final"
            return json.dumps(
                {
                    "items": [
                        {"id": "item-1", "session_id": _PROVIDER_SESSION_ID},
                        {"id": "item-2", "session_id": _PROVIDER_SESSION_ID},
                    ]
                }
            )

    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.LocalOmnigentArtifactGateway",
        _Gateway,
    )
    client, proxy, _store = _build(store=store)

    response = client.get(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/items"),
        params={"limit": "1", "order": "desc"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["has_more"] is True
    assert body["first_id"] == "item-2"
    assert body["last_id"] == "item-2"
    assert body["data"] == [{"id": "item-2", "session_id": _CHAT_BINDING_ID}]
    assert _PROVIDER_SESSION_ID not in response.text
    assert proxy.sessions == []

    # Metadata and the scoped catalog must redact captured item identities even
    # after cleanup cleared the live provider id on the bridge row.
    for path in ("v1/sessions", f"v1/sessions/{_CHAT_BINDING_ID}"):
        metadata_response = client.get(_path(path))
        assert metadata_response.status_code == 200
        assert _PROVIDER_SESSION_ID not in metadata_response.text


@pytest.mark.parametrize("storage_envelopes", [True, False], ids=["stored", "native"])
def test_terminal_transcript_preserves_native_item_shape_after_cleanup(
    monkeypatch, storage_envelopes: bool
) -> None:
    metadata = dict(_row().metadata_)
    metadata["capabilityAuthority"] = {
        **metadata["capabilityAuthority"],
        "providerSessionId": _PROVIDER_SESSION_ID,
    }
    native_items = [
        {
            "id": "saved-message",
            "type": "message",
            "response_id": "saved-response",
            "status": "completed",
            "created_at": 100,
            "session_id": _PROVIDER_SESSION_ID,
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Saved progress."}],
        },
        {
            "id": "saved-call",
            "type": "function_call",
            "response_id": "saved-response",
            "status": "completed",
            "created_at": 101,
            "name": "sys_os_shell",
            "arguments": '{"command":"printf verified"}',
            "call_id": "call-1",
        },
        {
            "id": "saved-output",
            "type": "function_call_output",
            "response_id": "saved-response",
            "status": "completed",
            "created_at": 102,
            "call_id": "call-1",
            "output": "verified",
        },
    ]
    captured_items = native_items
    if storage_envelopes:
        common = {"id", "type", "response_id", "status", "created_at", "session_id"}
        captured_items = [
            {
                **{key: value for key, value in item.items() if key in common},
                "created_by": None,
                "data": {
                    key: value for key, value in item.items() if key not in common
                },
            }
            for item in native_items
        ]
    captured = {"id": _PROVIDER_SESSION_ID, "items": captured_items}

    class _Gateway:
        async def read_text(self, artifact_ref: str) -> str:
            assert artifact_ref == "artifact://omnigent/captured-final"
            return json.dumps(captured)

    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.LocalOmnigentArtifactGateway",
        _Gateway,
    )
    store = _FakeStore(
        row=_row(
            status="completed",
            omnigent_session_id="",
            final_snapshot_ref="artifact://omnigent/captured-final",
            metadata_=metadata,
        )
    )
    client, proxy, _store = _build(store=store)
    expected = [dict(item) for item in native_items]
    expected[0]["session_id"] = _CHAT_BINDING_ID

    first = client.get(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/items"),
        params={"limit": "2", "order": "asc"},
    )
    assert first.status_code == 200
    page = first.json()
    assert page["data"][0]["content"][0]["text"] == "Saved progress."
    assert page["data"][1]["name"] == "sys_os_shell"
    assert page["data"] == expected[:2]
    assert page["last_id"] == "saved-call"
    assert page["has_more"] is True

    following = client.get(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/items"),
        params={"limit": "2", "order": "asc", "after": page["last_id"]},
    )
    assert following.status_code == 200
    assert following.json()["data"] == expected[2:]
    assert following.json()["has_more"] is False

    for path in (f"v1/sessions/{_CHAT_BINDING_ID}", "v1/sessions"):
        response = client.get(_path(path))
        assert response.status_code == 200
        snapshot = response.json()
        if path == "v1/sessions":
            snapshot = snapshot["data"][0]
        assert snapshot["items"] == expected
        assert snapshot["readOnly"] is True
        assert _PROVIDER_SESSION_ID not in response.text
    assert proxy.sessions == []


# --- Transcripts longer than one session snapshot ----------------------------


def _saved_row(final_snapshot_ref: str | None, **overrides: Any) -> SimpleNamespace:
    """A finished binding whose provider session is gone unless overridden."""

    row = _row(
        **{
            "status": "completed",
            "omnigent_session_id": "",
            "final_snapshot_ref": final_snapshot_ref,
            **overrides,
        }
    )
    row.metadata_["capabilityAuthority"]["providerSessionId"] = _PROVIDER_SESSION_ID
    return row


def _save_transcript(provider: TranscriptProvider, root: Path) -> str:
    """Run the ordinary terminal capture and return its final snapshot ref."""

    bundle = asyncio.run(capture_finished_session(provider, root))
    return bundle.metadata_refs["finalSnapshotRef"]


def _production_proxy(
    transport: httpx.AsyncBaseTransport,
) -> OmnigentBridgeSessionProxy:
    return OmnigentBridgeSessionProxy(
        run_store=AsyncMock(),
        client=OmnigentHttpClient(
            base_url="https://omnigent.test",
            transport=transport,
            connect_outage_grace_seconds=0,
        ),
        artifact_gateway=AsyncMock(),
        default_agent_name="codex",
        config=parse_bridge_config({}),
    )


def _live_chat(
    monkeypatch,
    provider: TranscriptProvider,
    *,
    owner_id: Any = _USER_ID,
    **row: Any,
) -> TestClient:
    """Open the chat of a running session, relayed to ``provider``."""

    class _Response:
        def __init__(self, status: int, body: dict[str, Any]) -> None:
            self.status = status
            self.headers = {"content-type": "application/json"}
            self.content = self
            self._body = json.dumps(body).encode()

        async def iter_chunked(self, _limit: int):
            yield self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class _Upstream:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def request(self, _method: str, url: str, **_kwargs: Any) -> _Response:
            return _Response(*provider.answer(url))

    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.aiohttp.ClientSession", _Upstream
    )
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.resolved_server_url",
        lambda: "https://stock-omnigent.invalid",
    )
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.resolved_api_token",
        lambda: "upstream-only",
    )
    return _build(
        owner_id=owner_id,
        proxy=_production_proxy(provider.transport()),
        store=_FakeStore(row=_row(status="active", **row)),
    )[0]


def _saved_chat(monkeypatch, root: Path, row: SimpleNamespace) -> TestClient:
    """Open the chat of a finished session, with no provider to ask."""

    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.LocalOmnigentArtifactGateway",
        lambda: LocalOmnigentArtifactGateway(root=root),
    )
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.aiohttp.ClientSession",
        Mock(side_effect=AssertionError("saved history must not ask the provider")),
    )
    return _build(store=_FakeStore(row=row))[0]


def _items_page(client: TestClient, **params: Any) -> Any:
    return client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}/items"), params=params)


def _read_every_page(client: TestClient, *, order: str, limit: int) -> list[Any]:
    """Follow each cursor to the end, as the native UI and its export do."""

    items: list[Any] = []
    params: dict[str, Any] = {"order": order, "limit": limit}
    for _page in range(200):
        response = _items_page(client, **params)
        assert response.status_code == 200, response.text
        assert _PROVIDER_SESSION_ID not in response.text
        page = response.json()
        assert len(page["data"]) <= limit
        assert page["first_id"] == (page["data"][0]["id"] if page["data"] else None)
        assert page["last_id"] == (page["data"][-1]["id"] if page["data"] else None)
        items += page["data"]
        if not page["has_more"]:
            return items
        params["after"] = page["last_id"]
    raise AssertionError("pagination did not end")


_GAP_CODE = "moonmind_transcript_incomplete"


@pytest.mark.parametrize("count", [0, 99, 100, 101, 250, 2500])
def test_saved_transcript_pages_like_the_live_session(
    monkeypatch, tmp_path, count: int
) -> None:
    provider = TranscriptProvider(_PROVIDER_SESSION_ID, count)
    walks = [("desc", 100), ("desc", 20), ("asc", 500), ("asc", 37)]
    if count > 1000:
        walks = walks[:1]
    live_chat = _live_chat(monkeypatch, provider)
    live = [_read_every_page(live_chat, order=o, limit=n) for o, n in walks]
    ids = [f"item-{index}" for index in range(count)]
    assert [item["id"] for item in live[0]] == ids[::-1]

    ref = _save_transcript(provider, tmp_path)
    provider.removed = True
    # The saved copy serves a finished chat even before the provider is cleaned.
    for session_id in (_PROVIDER_SESSION_ID, ""):
        row = _saved_row(ref, omnigent_session_id=session_id)
        chat = _saved_chat(monkeypatch, tmp_path, row)
        saved = [_read_every_page(chat, order=o, limit=n) for o, n in walks]
        assert saved == live


def test_saved_session_metadata_keeps_the_live_snapshot_bound(
    monkeypatch, tmp_path
) -> None:
    ref = _save_transcript(TranscriptProvider(_PROVIDER_SESSION_ID, 250), tmp_path)
    chat = _saved_chat(monkeypatch, tmp_path, _saved_row(ref))

    session = chat.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}")).json()
    listed = chat.get(_path("v1/sessions")).json()["data"][0]

    newest = [f"item-{index}" for index in range(150, 250)]
    assert [item["id"] for item in session["items"]] == newest
    assert [item["id"] for item in listed["items"]] == newest


def _assert_gap(items: list[Any], *, oldest_saved: str) -> dict[str, Any]:
    """Require a visible native notice exactly where the saved items stop."""

    *saved, notice = items
    assert saved[-1]["id"] == oldest_saved
    assert not [item for item in saved if item.get("code") == _GAP_CODE]
    assert notice["type"] == "error"
    assert notice["code"] == _GAP_CODE
    # A neutral notice in the native UI, which skips items without a response id.
    assert notice["level"] == "info"
    assert notice["source"] in {"llm", "execution", "tool", "harness"}
    assert notice["id"] and notice["response_id"]
    assert notice["response_id"] not in {item["response_id"] for item in saved}
    assert notice["created_at"] == saved[-1]["created_at"]
    assert notice["title"] and notice["message"]
    return notice


@pytest.mark.parametrize(
    ("pages_before_failure", "oldest_saved"),
    [(0, "item-2400"), (1, "item-1500")],
    ids=["first-page", "middle-page"],
)
def test_failed_transcript_page_keeps_the_newer_items_and_shows_a_gap(
    monkeypatch, tmp_path, pages_before_failure: int, oldest_saved: str
) -> None:
    provider = TranscriptProvider(_PROVIDER_SESSION_ID, 2500)
    provider.pages_before_failure = pages_before_failure
    ref = _save_transcript(provider, tmp_path)
    chat = _saved_chat(monkeypatch, tmp_path, _saved_row(ref))

    newest_first = _read_every_page(chat, order="desc", limit=100)
    notice = _assert_gap(newest_first, oldest_saved=oldest_saved)
    first = int(oldest_saved.removeprefix("item-"))
    assert [item["id"] for item in newest_first[:-1]] == [
        f"item-{index}" for index in range(2499, first - 1, -1)
    ]
    # The notice is an ordinary item: it can be paged from in either direction.
    assert _read_every_page(chat, order="asc", limit=100) == newest_first[::-1]
    after_notice = _items_page(chat, order="asc", limit=1, after=notice["id"])
    assert [item["id"] for item in after_notice.json()["data"]] == [oldest_saved]


@pytest.mark.parametrize("order", ["asc", "desc"])
@pytest.mark.parametrize("cursor", ["after", "before"])
@pytest.mark.parametrize("value", ["item-deleted", _PROVIDER_SESSION_ID])
def test_unknown_saved_cursor_is_refused_like_the_live_route(
    monkeypatch, tmp_path, order: str, cursor: str, value: str
) -> None:
    provider = TranscriptProvider(_PROVIDER_SESSION_ID, 3)
    query = {"order": order, cursor: value}
    live = _items_page(_live_chat(monkeypatch, provider), **query)
    ref = _save_transcript(provider, tmp_path)

    saved = _items_page(_saved_chat(monkeypatch, tmp_path, _saved_row(ref)), **query)

    assert saved.status_code == live.status_code == 400
    # The native UI reads the code from this body, not from ``detail``.
    assert saved.json()["error"]["code"] == live.json()["error"]["code"]
    assert saved.json()["error"]["code"] == "stale_cursor"
    assert saved.json()["error"]["message"]
    assert _PROVIDER_SESSION_ID not in saved.text


@pytest.mark.parametrize("count", [0, 99, 100, 150])
def test_snapshot_only_capture_shows_a_gap_when_it_may_be_cut(
    monkeypatch, tmp_path, count: int
) -> None:
    """Captures from before full transcripts were saved carry no verdict."""

    provider = TranscriptProvider(_PROVIDER_SESSION_ID, count)
    old_capture = tmp_path / "corr-old" / "final.json"
    old_capture.parent.mkdir()
    old_capture.write_text(json.dumps(provider.snapshot()))
    row = _saved_row("artifact://omnigent/corr-old/final.json")

    items = _read_every_page(
        _saved_chat(monkeypatch, tmp_path, row), order="desc", limit=100
    )

    if count < 100:
        assert len(items) == count
        assert not [item for item in items if item.get("code") == _GAP_CODE]
    else:
        assert len(items) == 101
        notice = _assert_gap(items, oldest_saved=f"item-{count - 100}")
        # Exactly 100 items may be the whole conversation, so this only warns.
        assert "may" in notice["title"]


def test_denied_transcript_read_is_not_replaced_by_the_provider(
    monkeypatch, tmp_path
) -> None:
    from moonmind.workflows.temporal.artifacts import TemporalArtifactAuthorizationError

    chat = _saved_chat(
        monkeypatch,
        tmp_path,
        _saved_row("artifact:art_final", omnigent_session_id=_PROVIDER_SESSION_ID),
    )
    read = AsyncMock(side_effect=TemporalArtifactAuthorizationError("denied"))
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.TemporalOmnigentArtifactGateway",
        Mock(return_value=SimpleNamespace(read_text=read)),
    )

    response = _items_page(chat, order="desc", limit=100)

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == (
        "omnigent_bridge_terminal_evidence_unavailable"
    )
    read.assert_awaited_once_with("artifact:art_final")


# --- Session read options ----------------------------------------------------

# What the pinned native UI asks for when it opens or reloads a conversation, and
# then for the cost it left out (``getSessionSlim`` and ``getSessionUsage``).
_OPEN_READ = {
    "include_items": "false",
    "include_liveness": "false",
    "include_usage": "false",
}
_RELOAD_READ = {**_OPEN_READ, "refresh_state": "true"}
_USAGE_READ = {**_OPEN_READ, "include_usage": "true", "refresh_state": "false"}


def _session_read(client: TestClient, query: Any = None) -> Any:
    return client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}"), params=query)


def _usage_fields(session: dict[str, Any]) -> dict[str, Any]:
    return {name: session[name] for name in USAGE}


def test_hosted_conversation_reads_each_field_from_one_request(monkeypatch) -> None:
    provider = SessionReadProvider(_PROVIDER_SESSION_ID, 250)
    chat = _live_chat(monkeypatch, provider)

    opened = _session_read(chat, _OPEN_READ)
    reloaded = _session_read(chat, _RELOAD_READ)
    usage = _session_read(chat, _USAGE_READ).json()
    newest = _items_page(chat, order="desc", limit=100).json()
    older = _items_page(chat, order="desc", limit=20, after=newest["last_id"]).json()

    for response in (opened, reloaded):
        assert response.status_code == 200, response.text
        session = response.json()
        assert session["id"] == _CHAT_BINDING_ID
        assert session["status"] == "idle"
        assert session["capabilities"][CAP_VIEW_TRANSCRIPT] is True
        assert session["items"] == []
        assert session["runner_online"] is session["host_online"] is None
        # Unknown here, so the native UI asks for it on its own.
        assert session["usage_included"] is False
        assert set(_usage_fields(session).values()) == {None}
    assert _usage_fields(usage) == USAGE
    assert usage["usage_included"] is True
    assert usage["items"] == []
    assert [item["id"] for item in newest["data"] + older["data"]] == [
        f"item-{index}" for index in range(249, 129, -1)
    ]
    assert provider.session_reads == [_OPEN_READ, _RELOAD_READ, _USAGE_READ]
    assert provider.item_reads == 2


def test_session_read_without_options_stays_complete(monkeypatch) -> None:
    provider = SessionReadProvider(_PROVIDER_SESSION_ID, 250)

    session = _session_read(_live_chat(monkeypatch, provider)).json()

    assert len(session["items"]) == 100
    assert session["runner_online"] is True
    assert _usage_fields(session) == USAGE
    assert provider.session_reads == [{}]


def test_server_that_ignores_the_options_still_opens_the_conversation(
    monkeypatch,
) -> None:
    provider = SessionReadProvider(_PROVIDER_SESSION_ID, 250, honors_options=False)

    session = _session_read(_live_chat(monkeypatch, provider), _RELOAD_READ).json()

    # The native UI takes a missing marker to mean that usage is already here.
    assert "usage_included" not in session
    assert _usage_fields(session) == USAGE
    assert provider.session_reads == [_RELOAD_READ]


def test_unreviewed_read_options_never_reach_the_provider(monkeypatch) -> None:
    provider = SessionReadProvider(_PROVIDER_SESSION_ID, 3)
    chat = _live_chat(monkeypatch, provider)

    response = _session_read(
        chat, {**_OPEN_READ, "include_live_status": "false", "unreviewed": "value"}
    )

    assert response.status_code == 200, response.text
    assert provider.session_reads == [_OPEN_READ]


@pytest.mark.parametrize("phase", ["live", "saved"])
@pytest.mark.parametrize(
    "query",
    [
        "include_items=private-value",
        "include_liveness=",
        "include_usage=0",
        "refresh_state=true&refresh_state=false",
    ],
)
def test_malformed_read_option_is_refused_before_any_read(
    monkeypatch, tmp_path, phase: str, query: str
) -> None:
    provider = SessionReadProvider(_PROVIDER_SESSION_ID, 3)
    if phase == "live":
        chat = _live_chat(monkeypatch, provider)
    else:
        ref = _save_transcript(provider, tmp_path)
        chat = _saved_chat(monkeypatch, tmp_path, _saved_row(ref))

    response = _session_read(chat, query)

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "omnigent_chat_malformed_payload"
    assert "private-value" not in response.text
    assert provider.session_reads == []


def test_read_options_do_not_weaken_the_binding(monkeypatch) -> None:
    provider = SessionReadProvider(_PROVIDER_SESSION_ID, 3)
    metadata = {**_row().metadata_, "callerAuthorities": {}}
    not_owned = _live_chat(monkeypatch, provider, owner_id=uuid4(), metadata_=metadata)
    owned = _live_chat(monkeypatch, provider)

    refused = _session_read(not_owned, _RELOAD_READ)
    substituted = _session_read(owned, {**_RELOAD_READ, "session_id": "another"})

    assert refused.status_code == 404
    assert refused.json()["detail"]["code"] == "omnigent_chat_binding_unknown"
    assert substituted.status_code == 403
    assert provider.session_reads == []


def test_saved_conversation_answers_the_same_requests_without_the_provider(
    monkeypatch, tmp_path
) -> None:
    provider = SessionReadProvider(_PROVIDER_SESSION_ID, 250)
    # The turn was judged by an observation read, which leaves usage out.
    observed = read_session(provider.snapshot(), {"include_usage": False})
    bundle = asyncio.run(
        capture_finished_session(provider, tmp_path, final_snapshot=observed)
    )
    assert provider.session_reads == [_USAGE_READ]
    provider.removed = True
    ref = bundle.metadata_refs["finalSnapshotRef"]
    chat = _saved_chat(monkeypatch, tmp_path, _saved_row(ref))

    reloaded = _session_read(chat, _RELOAD_READ).json()
    usage = _session_read(chat, _USAGE_READ).json()
    complete = _session_read(chat).json()
    newest = _items_page(chat, order="desc", limit=100).json()

    assert reloaded["readOnly"] is True
    assert reloaded["items"] == usage["items"] == []
    # The saved copy already holds the cost, so one request is enough.
    for session in (reloaded, usage, complete):
        assert session["usage_included"] is True
        assert _usage_fields(session) == USAGE
    assert [item["id"] for item in complete["items"]] == [
        item["id"] for item in reversed(newest["data"])
    ]
    assert len(newest["data"]) == 100
    assert provider.session_reads == [_USAGE_READ]


# --- Strict stream cursors ---------------------------------------------------


@pytest.mark.parametrize("param", ["cursor", "since"])
def test_stream_rejects_malformed_cursor(param: str) -> None:
    store = _FakeStore(row=_row(status="active"), events=[_event(1)])
    client, _proxy, _store = _build(store=store)

    response = client.get(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/stream"), params={param: "-3"}
    )

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "omnigent_chat_malformed_payload"

    non_numeric = client.get(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/stream"), params={param: "abc"}
    )
    assert non_numeric.status_code == 400


# --- SSE journal key + visibility filter -------------------------------------


def test_stream_uses_resolved_bridge_session_key() -> None:
    store = _FakeStore(
        row=_row(status="completed", bridge_session_id=_BRIDGE_SESSION_ID),
        events=[_event(1)],
    )
    client, _proxy, _store = _build(store=store)

    response = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}/stream"))

    assert response.status_code == 200
    # Journal reads used the durable bridge-session key, not the chatBindingId.
    assert _store.event_query_keys
    assert all(key == _BRIDGE_SESSION_ID for key in _store.event_query_keys)
    # The browser transcript exposes only the opaque chatBindingId.
    assert _BRIDGE_SESSION_ID not in response.text
    assert _CHAT_BINDING_ID in response.text


def test_facade_resolves_via_chat_binding_column() -> None:
    # #3633: the browser id is the dedicated chat_binding_id column, distinct
    # from bridge_session_id. Resolving it as a bridge_session_id must not work.
    class _ColumnOnlyStore(_FakeStore):
        async def get_bridge_session(self, bridge_session_id: str):
            return None

    client, _proxy, _store = _build(store=_ColumnOnlyStore())

    response = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}"))

    assert response.status_code == 200
    assert response.json()["id"] == _CHAT_BINDING_ID


def test_stream_excludes_non_visible_lifecycle_rows() -> None:
    visible = _delta(1, "hello")
    hidden = _event(
        2,
        event_type="session.status",
        normalized_status="running",
        metadata={
            "moonmind": {"workflowChatVisible": False, "source": "lifecycle"},
            "nativeFrame": {
                "conversation_id": _PROVIDER_SESSION_ID,
                "status": "running",
            },
        },
    )
    store = _FakeStore(row=_row(status="completed"), events=[visible, hidden])
    client, _proxy, _store = _build(store=store)

    response = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}/stream"))

    assert response.status_code == 200
    # The visible row is streamed; the internal lifecycle row is not.
    assert "id: 1" in response.text
    assert "id: 2" not in response.text


def test_stream_shows_informational_frames_without_the_side_chat() -> None:
    from moonmind.omnigent.bridge_events import build_omnigent_bridge_event
    from moonmind.omnigent.bridge_store import _build_event_rows
    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
    from tests.helpers.omnigent_informational_frames import (
        PRIVATE_TEXT,
        informational_frames,
    )

    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="mm:w1",
        idempotencyKey="idem-1",
    )
    events = [
        build_omnigent_bridge_event(
            payload={**frame, "conversation_id": _PROVIDER_SESSION_ID},
            sequence=sequence,
            request=request,
            omnigent_session_id=_PROVIDER_SESSION_ID,
            bridge_session_id=_BRIDGE_SESSION_ID,
        ).event
        for sequence, frame in enumerate(informational_frames(), start=1)
    ]
    rows = _build_event_rows(_BRIDGE_SESSION_ID, events)
    store = _FakeStore(row=_row(status="completed"), events=rows)
    client, _proxy, _store = _build(store=store)

    response = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}/stream"))

    assert response.status_code == 200
    assert "event: session.title\n" in response.text
    assert '"background_task_count":0' in response.text
    # The client reads the task journal from its own route.
    assert "session.journal.appended" not in response.text
    assert "btw_sidechat" not in response.text
    assert not [text for text in PRIVATE_TEXT if text in response.text]


# --- Retained embedded transport history -------------------------------------


def _retained_embedded_row(**overrides: Any) -> SimpleNamespace:
    row = _row(**overrides)
    row.metadata_["hostProtocolMode"] = HOST_PROTOCOL_MODE_EMBEDDED
    return row


def test_retained_embedded_snapshot_is_read_only_and_binding_scoped() -> None:
    store = _FakeStore(row=_retained_embedded_row(status="completed"))
    client, proxy, _ = _build(store=store)
    response = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}"))
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == _CHAT_BINDING_ID
    assert body["readOnly"] is True
    assert body["capabilities"][CAP_SEND_MESSAGE] is False
    assert "host_id" not in body
    assert "moonmind" not in body
    assert _PROVIDER_SESSION_ID not in response.text
    assert proxy.sessions == []


@pytest.mark.parametrize("catalog", [False, True], ids=["bootstrap", "catalog"])
@pytest.mark.parametrize(
    "capture_state", ["diagnostics", "denied", "corrupt", "foreign", "invalid_items"]
)
def test_retained_embedded_diagnostic_capture_keeps_authorized_metadata(
    monkeypatch, catalog: bool, capture_state: str
) -> None:
    from moonmind.workflows.temporal.artifacts import TemporalArtifactAuthorizationError

    row = _retained_embedded_row(
        status="failed", final_snapshot_ref="artifact:art_legacy_final"
    )
    captured = {"id": _PROVIDER_SESSION_ID, "status": "failed", "summary": None}
    if capture_state == "foreign":
        captured["id"] = "foreign-session"
    elif capture_state == "invalid_items":
        captured["items"] = {}
    read = AsyncMock(return_value=json.dumps(captured))
    if capture_state == "denied":
        read.side_effect = TemporalArtifactAuthorizationError("capture access denied")
    elif capture_state == "corrupt":
        read.return_value = "{"
    gateway = Mock(return_value=SimpleNamespace(read_text=read))
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.TemporalOmnigentArtifactGateway",
        gateway,
    )
    client, proxy, store = _build(store=_FakeStore(row=row))

    path = "v1/sessions" if catalog else f"v1/sessions/{_CHAT_BINDING_ID}"
    response = client.get(_path(path))

    if capture_state == "diagnostics":
        assert response.status_code == 200
        body = response.json()["data"][0] if catalog else response.json()
        assert body["id"] == _CHAT_BINDING_ID
        assert body["status"] == "failed"
        assert body["readOnly"] is True
        assert body["providerSessionAvailable"] is False
        assert body["capabilities"][CAP_SEND_MESSAGE] is False
        assert "items" not in body
    else:
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == (
            "omnigent_bridge_terminal_evidence_unavailable"
        )
    assert _PROVIDER_SESSION_ID not in response.text
    assert proxy.sessions == []
    assert store.lifecycle == []
    read.assert_awaited_once_with(row.final_snapshot_ref)
    assert gateway.call_args.kwargs["principal"] == (
        f"workflow:{row.moonmind_workflow_id}"
    )
    assert gateway.call_args.kwargs["access"].execution_principal == (
        f"workflow:{row.moonmind_workflow_id}"
    )


def test_retained_embedded_diagnostic_capture_has_no_live_transcript(
    monkeypatch,
) -> None:
    row = _retained_embedded_row(
        status="failed", final_snapshot_ref="artifact:art_legacy_final"
    )
    read = AsyncMock(
        return_value=json.dumps({"id": _PROVIDER_SESSION_ID, "status": "failed"})
    )
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.TemporalOmnigentArtifactGateway",
        Mock(return_value=SimpleNamespace(read_text=read)),
    )
    upstream = Mock(side_effect=AssertionError("retired history cannot use the proxy"))
    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.aiohttp.ClientSession", upstream
    )
    client, proxy, _ = _build(store=_FakeStore(row=row))

    response = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}/items"))

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == (
        "omnigent_bridge_terminal_evidence_unavailable"
    )
    read.assert_awaited_once_with(row.final_snapshot_ref)
    upstream.assert_not_called()
    assert proxy.sessions == []


@pytest.mark.parametrize(
    "suffix,body",
    [
        (
            "events",
            {"type": "message", "data": {"content": [{"type": "text", "text": "hi"}]}},
        ),
        ("elicitations/el-9/resolve", {"decision": "approve"}),
    ],
)
def test_retired_embedded_mutations_do_not_claim_or_forward(
    suffix: str, body: dict
) -> None:
    store = _FakeStore(row=_retained_embedded_row())
    client, proxy, _ = _build(store=store)
    response = client.post(_path(f"v1/sessions/{_CHAT_BINDING_ID}/{suffix}"), json=body)
    assert response.status_code == 501
    assert store.lifecycle == []
    assert proxy.posted == []
    assert proxy.resolved == []


def test_retired_embedded_live_resources_are_unavailable_without_proxying() -> None:
    client, proxy, _ = _build(store=_FakeStore(row=_retained_embedded_row()))
    response = client.get(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/resources/environments/default/changes")
    )
    assert response.status_code == 501
    assert proxy.resources == []


def test_retired_embedded_catalog_does_not_advertise_launch_agents() -> None:
    client, proxy, _ = _build(
        store=_FakeStore(row=_retained_embedded_row(status="completed"))
    )
    response = client.get(_path("v1/agents"))
    assert response.status_code == 200
    assert response.json() == []
    assert proxy.sessions == []


@pytest.mark.parametrize(
    ("method", "suffix", "payload", "operation"), _STOCK_NATIVE_MUTATION_CASES,
)
def test_native_unknown_query_is_rejected_before_any_mutation(
    monkeypatch, method, suffix, payload, operation,
) -> None:
    def forbidden_client(**_kwargs):
        pytest.fail("unreviewed request reached upstream transport")

    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.aiohttp.ClientSession", forbidden_client,
    )
    client, _proxy, store = _build()
    kwargs = {"json": payload} if payload is not None else {}
    if operation == "resource_upload":
        kwargs = {"files": {"file": ("a.txt", b"hello", "text/plain")}}
    response = client.request(
        method, _path(f"v1/sessions/{_CHAT_BINDING_ID}/{suffix}"),
        params={"unreviewed_field": "private-value"}, **kwargs,
    )
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "omnigent_chat_malformed_payload"
    assert "private-value" not in response.text
    assert not any(entry["kind"] == "claim" for entry in store.lifecycle)


@pytest.mark.parametrize(
    ("suffix", "payload"),
    [
        ("resources/terminals", {"terminal": "shell", "session_key": "main", "spec": {"command": "override"}}),
        ("resources/terminals", {"terminal": "codex", "session_key": "main", "ensure_native_terminal": True}),
        ("resources/terminals", {"terminal": "shell", "session_key": "main", "cwd": "/tmp"}),
        ("resources/terminals", {"terminal": "shell", "session_key": "main", "bridge_inject_dir": True}),
        ("resources/environments/default/shell", {"command": "pwd", "unknown": {"nested": "private-value"}}),
        ("resources/environments/default/shell", {"command": {"text": "pwd"}}),
        ("resources/environments/default/shell", {"command": "pwd", "timeout": True}),
        ("resources/environments/default/shell", {"command": "pwd", "timeout": 1.5}),
        ("resources/environments/default/shell", {"command": "pwd", "timeout": -1}),
        ("reconnect", {"unreviewed": True}),
        ("resources/files", {"name": "a.txt"}),
    ],
)
def test_native_unknown_body_fields_and_shapes_never_claim_or_dispatch(
    monkeypatch, suffix, payload,
) -> None:
    def forbidden_client(**_kwargs):
        pytest.fail("unreviewed request reached upstream transport")

    monkeypatch.setattr(
        "api_service.api.routers.omnigent_bridge.aiohttp.ClientSession", forbidden_client,
    )
    client, _proxy, store = _build()
    response = client.post(_path(f"v1/sessions/{_CHAT_BINDING_ID}/{suffix}"), json=payload)
    assert response.status_code == 400
    assert "private-value" not in response.text
    assert not any(entry["kind"] == "claim" for entry in store.lifecycle)


@pytest.mark.parametrize("query", ["new=field", "limit=1&limit=2", "limit=0", "limit=1001", "order=sideways"])
@pytest.mark.parametrize("suffix", ["items", "resources/terminals"])
def test_native_pagination_fails_closed_on_schema_drift(query, suffix) -> None:
    client, _proxy, store = _build()
    response = client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}/{suffix}?{query}"))
    assert response.status_code == 400
    assert not any(entry["kind"] == "claim" for entry in store.lifecycle)


@pytest.mark.parametrize(
    ("method", "suffix", "content", "media_type"),
    [
        ("POST", "resources/terminals", b'{"terminal":"shell","terminal":"other","session_key":"main"}', "application/json"),
        ("POST", "resources/terminals", b'{"terminal":"shell","session_key":"main"}', "text/plain"),
        ("GET", "items", b'{"unknown":true}', "application/json"),
        ("GET", "items", b'null', "application/json"),
        ("DELETE", "resources/terminals/t1", b'{"unknown":true}', "application/json"),
        ("PATCH", "resources/environments/default/filesystem/a.py", b'{"content":"hello"}', "application/json"),
    ],
)
def test_native_http_rejects_transport_shape_bypasses(method, suffix, content, media_type) -> None:
    client, _proxy, store = _build()
    response = client.request(
        method, _path(f"v1/sessions/{_CHAT_BINDING_ID}/{suffix}"),
        content=content, headers={"Content-Type": media_type},
    )
    assert response.status_code in {400, 415}
    assert not any(entry["kind"] == "claim" for entry in store.lifecycle)


@pytest.mark.parametrize("suffix", [
    "tasks/task-1", "tasks/new/route", "subagents/agent-1/interrupt",
    "resources/terminals/t1/logs", "resources/files/f1/attach", "browser/open",
    "browser/action_request/unreviewed",
])
def test_unverified_pinned_routes_do_not_forward(suffix) -> None:
    client, _proxy, store = _build()
    for method in ("GET", "POST", "PATCH", "DELETE"):
        response = client.request(method, _path(f"v1/sessions/{_CHAT_BINDING_ID}/{suffix}"))
        assert response.status_code == 404
    assert not any(entry["kind"] == "claim" for entry in store.lifecycle)


def test_native_browser_actions_require_a_reviewed_field_contract() -> None:
    client, _proxy, store = _build()
    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/browser/action_request"),
        json={"action": "navigate", "args": {"url": "about:blank"}},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "omnigent_chat_compat_review_required"
    assert not any(entry["kind"] == "claim" for entry in store.lifecycle)


@pytest.mark.parametrize("parts", [
    [("file", ("a.txt", b"hello")), ("extra", (None, "private-value"))],
    [("file", ("a.txt", b"hello")), ("file", ("b.txt", b"world"))],
    [("unknown", ("a.txt", b"hello"))],
])
def test_native_upload_rejects_unreviewed_multipart_fields(parts) -> None:
    client, _proxy, store = _build()
    response = client.post(
        _path(f"v1/sessions/{_CHAT_BINDING_ID}/resources/files"), files=parts,
    )
    assert response.status_code == 400
    assert "private-value" not in response.text
    assert not any(entry["kind"] == "claim" for entry in store.lifecycle)


# --- Child sessions ----------------------------------------------------------


_CHILD_LIST = f"v1/sessions/{_CHAT_BINDING_ID}/child_sessions"


def _children(*names: str) -> ChildSessionProvider:
    return ChildSessionProvider(*names, parent=_PROVIDER_SESSION_ID)


def _live_children_chat(
    provider: ChildSessionProvider,
    *,
    row: SimpleNamespace | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> TestClient:
    """Open the chat of a running session through the production proxy."""

    return _build(
        proxy=_production_proxy(transport or provider.transport()),
        store=_FakeStore(row=row or _row()),
    )[0]


def _saved_children_chat(
    monkeypatch,
    root: Path,
    provider: ChildSessionProvider,
    *raw_events: dict[str, Any],
    **row: Any,
) -> TestClient:
    """Capture ``provider``'s finished session, then open its saved chat."""

    bundle = asyncio.run(
        capture_finished_session(
            provider, root, raw_events=list(raw_events), harvest_resources=True
        )
    )
    saved = {
        "capture_manifest_ref": bundle.capture_manifest_ref,
        **row,
    }
    final_snapshot_ref = bundle.metadata_refs["finalSnapshotRef"]
    return _saved_chat(monkeypatch, root, _saved_row(final_snapshot_ref, **saved))


def _without(capability: str, row: SimpleNamespace) -> SimpleNamespace:
    """Return ``row`` with one capability withdrawn from its caller only."""

    grants = {name: name != capability for name in CAPABILITY_NAMES}
    row.metadata_["callerAuthorities"] = {str(_USER_ID): grants}
    return row


@pytest.mark.parametrize("phase", ["live", "saved"])
def test_child_view_names_children_by_opaque_binding_local_ids(
    phase, monkeypatch, tmp_path
) -> None:
    provider = _children("conv_a", "conv_b")
    client = (
        _live_children_chat(provider)
        if phase == "live"
        else _saved_children_chat(monkeypatch, tmp_path, provider)
    )

    response = client.get(_path(_CHILD_LIST))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["object"] == "list"
    assert body["has_more"] is False
    assert len({row["id"] for row in body["data"]}) == 2
    for row in body["data"]:
        # The provider's id is replaced inside a name too.
        assert row["session_name"] == f"{row['id']}-task"
        assert row["parent_session_id"] == _CHAT_BINDING_ID
        assert row["tool"] == "researcher"
        assert row["current_task_status"] == "completed"
    for private in ("conv_a", "conv_b", _PROVIDER_SESSION_ID, "private words"):
        assert private not in response.text
    assert "runner-secret" not in response.text
    # Every request named the bound parent; no child was opened for the view.
    assert phase == "saved" or provider.fetched() == []


def test_child_ids_stay_the_same_when_the_session_ends_and_differ_by_binding(
    monkeypatch, tmp_path
) -> None:
    provider = _children("conv_a")
    live = _live_children_chat(provider).get(_path(_CHILD_LIST)).json()
    saved = (
        _saved_children_chat(monkeypatch, tmp_path, provider)
        .get(_path(_CHILD_LIST))
        .json()
    )
    other = (
        _live_children_chat(provider, row=_row(chat_binding_id="brs-2"))
        .get(_path("v1/sessions/brs-2/child_sessions", binding="brs-2"))
        .json()
    )

    assert live["data"][0]["id"] == saved["data"][0]["id"]
    assert live["data"][0]["id"] != other["data"][0]["id"]


@pytest.mark.parametrize("phase", ["live", "saved"])
def test_verified_empty_child_list_is_an_empty_list(
    phase, monkeypatch, tmp_path
) -> None:
    client = (
        _live_children_chat(_children())
        if phase == "live"
        else _saved_children_chat(monkeypatch, tmp_path, _children())
    )

    response = client.get(_path(_CHILD_LIST))

    assert response.status_code == 200, response.text
    assert response.json()["data"] == []
    assert response.json()["has_more"] is False


@pytest.mark.parametrize(
    ("upstream", "status", "code"),
    [
        (503, 503, "omnigent_chat_child_sessions_unavailable"),
        (403, 503, "omnigent_chat_child_sessions_unavailable"),
        (404, 501, "omnigent_chat_child_sessions_unsupported"),
    ],
)
def test_live_child_view_that_cannot_be_read_is_not_an_empty_list(
    upstream, status, code
) -> None:
    provider = _children("conv_a")
    provider.listing_status = upstream

    response = _live_children_chat(provider).get(_path(_CHILD_LIST))

    assert response.status_code == status, response.text
    assert response.json()["detail"]["code"] == code
    assert _PROVIDER_SESSION_ID not in response.text


def test_live_child_view_gives_up_on_a_stalled_listing(monkeypatch) -> None:
    monkeypatch.setattr(
        "moonmind.omnigent.bridge_proxy.CHILD_LISTING_TIMEOUT_SECONDS", 0.05
    )

    async def stall(_request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    client = _live_children_chat(_children(), transport=httpx.MockTransport(stall))
    response = client.get(_path(_CHILD_LIST))

    assert response.status_code == 503
    assert (
        response.json()["detail"]["code"] == "omnigent_chat_child_sessions_unavailable"
    )


def test_live_child_view_marks_a_partial_list() -> None:
    provider = _children("conv_a")
    provider.more_children = True

    body = _live_children_chat(provider).get(_path(_CHILD_LIST)).json()

    assert len(body["data"]) == 1
    assert body["has_more"] is True


def test_child_view_before_the_session_starts_is_not_an_empty_list() -> None:
    provider = _children()
    client = _live_children_chat(provider, row=_row(omnigent_session_id=""))

    response = client.get(_path(_CHILD_LIST))

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "omnigent_chat_session_not_ready"
    assert provider.requests == []


def test_saved_child_view_lists_a_child_known_only_from_its_creation(
    monkeypatch, tmp_path
) -> None:
    """The child was archived, and it was still working when last heard from."""

    provider = _children("conv_a")
    provider.archived = {"conv_a"}
    client = _saved_children_chat(
        monkeypatch,
        tmp_path,
        provider,
        child_created("conv_a", parent=_PROVIDER_SESSION_ID),
        {
            "type": "session.child_session.updated",
            "conversation_id": _PROVIDER_SESSION_ID,
            "child_session_id": "conv_a",
            "child": {"busy": True, "current_task_status": "in_progress"},
        },
    )

    [row] = client.get(_path(_CHILD_LIST)).json()["data"]

    assert row["tool"] == "researcher"
    assert row["session_name"] == f"{row['id']}-task"
    # An ended session has no working agents, and their outcome is not known.
    assert row["busy"] is False
    assert row["current_task_status"] is None


@pytest.mark.parametrize("known_children", [True, False])
def test_saved_child_view_after_a_failed_lookup(
    known_children, monkeypatch, tmp_path
) -> None:
    provider = _children("conv_a", "conv_b")
    provider.listing_status = 503
    events = (
        [child_created("conv_a", parent=_PROVIDER_SESSION_ID)] if known_children else []
    )
    client = _saved_children_chat(monkeypatch, tmp_path, provider, *events)

    response = client.get(_path(_CHILD_LIST))

    if known_children:
        assert response.status_code == 200
        assert len(response.json()["data"]) == 1
        assert response.json()["has_more"] is True
    else:
        assert response.status_code == 503
        assert (
            response.json()["detail"]["code"]
            == "omnigent_chat_child_sessions_unavailable"
        )


@pytest.mark.parametrize(
    "problem", ["no_manifest", "lost", "older", "left_out", "foreign"]
)
def test_saved_child_view_without_usable_evidence_is_unavailable(
    problem, monkeypatch, tmp_path
) -> None:
    provider = _children()
    client = _saved_children_chat(
        monkeypatch,
        tmp_path,
        provider,
        **({"capture_manifest_ref": None} if problem == "no_manifest" else {}),
    )
    [path] = tmp_path.rglob("output.omnigent.capture_manifest.json")
    manifest = json.loads(path.read_text())
    if problem == "lost":
        path.unlink()
    elif problem == "older":
        # Captures made before the listing was read cannot vouch for "none",
        # and they also saved ids that no event had announced as children.
        del manifest["childSessionsListed"]
        manifest["childSessionEvidence"] = [{"childSessionId": "conv_x"}]
        path.write_text(json.dumps(manifest))
    elif problem == "left_out":
        # The run's settings turned child capture off; only the count is kept.
        manifest["childSessions"] = 2
        path.write_text(json.dumps(manifest))
    elif problem == "foreign":
        manifest["omnigentSessionId"] = "conv_other"
        path.write_text(json.dumps(manifest))

    response = client.get(_path(_CHILD_LIST))

    assert response.status_code == 503, response.text
    assert (
        response.json()["detail"]["code"] == "omnigent_chat_child_sessions_unavailable"
    )


def test_saved_child_view_omits_children_of_children(monkeypatch, tmp_path) -> None:
    """A capture before deletion saves the whole subtree; this view is one level."""

    provider = _children("conv_a")
    client = _saved_children_chat(monkeypatch, tmp_path, provider)
    [path] = tmp_path.rglob("output.omnigent.capture_manifest.json")
    manifest = json.loads(path.read_text())
    manifest["childSessionEvidence"].append(
        {
            "childSessionId": "conv_nested",
            "parentSessionId": "conv_a",
            "observedIn": ["transcript"],
            "summary": {},
        }
    )
    manifest["childSessions"] = 2
    path.write_text(json.dumps(manifest))

    body = client.get(_path(_CHILD_LIST)).json()
    assert len(body["data"]) == 1
    assert body["has_more"] is False


@pytest.mark.parametrize("phase", ["live", "saved"])
def test_child_view_needs_its_own_permission(phase, monkeypatch, tmp_path) -> None:
    """Reading the parent's transcript does not include its children."""

    provider = _children("conv_a")
    if phase == "live":
        client = _live_children_chat(provider, row=_without("viewSubagents", _row()))
    else:
        metadata = _without("viewSubagents", _row()).metadata_
        client = _saved_children_chat(
            monkeypatch, tmp_path, provider, metadata_=metadata
        )
    asked_before = len(provider.requests)

    response = client.get(_path(_CHILD_LIST))

    assert response.status_code == 403, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "omnigent_chat_operation_denied"
    assert detail["requiredCapability"] == "viewSubagents"
    assert detail["disabledReason"] == "caller_not_authorized"
    assert "conv_a" not in response.text
    assert len(provider.requests) == asked_before
    # The parent's own transcript stays readable.
    assert client.get(_path(f"v1/sessions/{_CHAT_BINDING_ID}")).status_code == 200


@pytest.mark.parametrize("phase", ["live", "saved"])
@pytest.mark.parametrize("named_by", ["shown_id", "provider_id"])
def test_seeing_a_child_never_grants_access_to_it(
    phase, named_by, monkeypatch, tmp_path
) -> None:
    provider = _children("conv_a")
    client = (
        _live_children_chat(provider)
        if phase == "live"
        else _saved_children_chat(monkeypatch, tmp_path, provider)
    )
    [row] = client.get(_path(_CHILD_LIST)).json()["data"]
    child = row["id"] if named_by == "shown_id" else "conv_a"
    asked_before = len(provider.requests)

    attempts = [
        client.get(_path(f"v1/sessions/{child}")),
        client.get(_path(f"v1/sessions/{child}/items")),
        client.get(_path(f"v1/sessions/{child}/stream")),
        client.get(_path(f"v1/sessions/{child}/child_sessions")),
        client.post(
            _path(f"v1/sessions/{child}/events"),
            json={"type": "message", "data": {"text": "hello"}},
        ),
        client.post(
            _path(f"v1/sessions/{child}/events"), json={"type": "stop_session"}
        ),
        client.post(
            _path(f"v1/sessions/{_CHAT_BINDING_ID}/events"),
            json={"type": "stop_session", "session_id": child},
        ),
    ]

    assert [attempt.status_code for attempt in attempts] == [403] * len(attempts)
    assert {attempt.json()["detail"]["code"] for attempt in attempts} == {
        "omnigent_chat_session_substitution"
    }
    assert len(provider.requests) == asked_before
