"""Omnigent Bridge Host Protocol Facade / Proxy (proxy mode).

MM-1155 (source: MM-1140): expose/proxy the Omnigent session routes via the
bridge facade. In proxy mode (``docs/Omnigent/OmnigentBridge.md`` §3.1, §5.2,
§8), this module is the Host Protocol Facade/Proxy: it validates the
Omnigent-shaped session-create request (§8.3 managed/external host rules),
reuses the STORY-002 durable store to create/reuse a row by idempotency key,
resolves the endpoint + target agent, forwards to the stock Omnigent Server,
persists ``omnigent_session_id`` before any first-message prepare/post, emits
``session.created`` into the durable bridge event journal, and returns an
Omnigent-shaped session snapshot.

The proxy deliberately reuses the existing MoonMind Omnigent primitives
(``build_omnigent_selection`` / ``resolve_omnigent_target`` /
``build_omnigent_session_create_payload`` and ``OmnigentBridgeSessionStore``) so
the create/attach/validate behavior has one canonical path rather than a
parallel implementation.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, AsyncIterator, Protocol

from pydantic import BaseModel, ConfigDict, Field

from moonmind.omnigent.bridge_artifacts import (
    OmnigentArtifactError,
    OmnigentArtifactGateway,
    _build_capture_bundle,
)
from moonmind.omnigent.bridge_config import (
    EMBEDDED_TRANSPORT_RETIRED_CODE,
    EMBEDDED_TRANSPORT_RETIRED_MESSAGE,
    HOST_PROTOCOL_MODE_EMBEDDED,
    HOST_PROTOCOL_MODE_PROXY,
    OmnigentBridgeConfig,
)
from moonmind.omnigent.bridge_security import BridgeSessionBinding
from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore
from moonmind.omnigent.child_sessions import (
    CHILD_LISTING_LIMIT,
    CHILD_LISTING_TIMEOUT_SECONDS,
)
from moonmind.omnigent.control_plane import metrics as control_plane_metrics
from moonmind.omnigent.control_plane import spans as control_plane_spans
from moonmind.omnigent.session_deletion import (
    SessionDeletionRefused,
    build_capture_receipt,
    delete_captured_session,
)
from moonmind.omnigent.session_breakdowns import BREAKDOWN_READ_TIMEOUT_SECONDS
from moonmind.omnigent.session_journal import JOURNAL_READ_TIMEOUT_SECONDS
from moonmind.schemas.agent_runtime_models import (
    AgentExecutionRequest,
    AgentRuntimeStepExecutionLaunch,
)
from moonmind.workflows.adapters.omnigent_agent_adapter import (
    OmnigentAgentSelection,
    OmnigentAdapterError,
    OmnigentExecutionSelection,
    _is_git_url_with_optional_branch,
    build_omnigent_selection,
    build_omnigent_session_create_payload,
    resolve_omnigent_target,
)
from moonmind.workflows.adapters.omnigent_client import (
    OmnigentClientError,
    OmnigentHttpClient,
    OmnigentResourceTooLargeError,
)
from moonmind.workflows.temporal.artifacts import TemporalArtifactError

SOURCE_ISSUE = "MoonLadderStudios/MoonMind#3361"
_MAX_FACADE_RESOURCE_ITEMS = 250
_MAX_FACADE_RESOURCE_BYTES = 4 * 1024 * 1024
_MAX_STREAM_RECONNECTS = 3
_TERMINAL_SESSION_STATUSES = {
    "completed",
    "failed",
    "cancelled",
    "canceled",
    "stopped",
    "timed_out",
}


def _metric_increment(name: str, **labels: str) -> None:
    try:
        control_plane_metrics.increment(name, **labels)
    except Exception:
        pass  # Telemetry failures are auxiliary; ignore outside lifecycle


def _metric_observe(name: str, value: float) -> None:
    try:
        control_plane_metrics.observe(name, max(0.0, value))
    except Exception:
        pass  # Telemetry failures are auxiliary; ignore outside lifecycle


class OmnigentBridgeError(RuntimeError):
    """Bridge facade error carrying a MoonMind failure class + optional status."""

    def __init__(
        self,
        message: str,
        *,
        failure_class: str = "integration_error",
        status_code: int | None = None,
        code: str | None = None,
        public_details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.failure_class = failure_class
        self.status_code = status_code
        self.code = code or _stable_error_code(failure_class, status_code)
        self.public_details: dict[str, Any] = dict(public_details or {})


class BridgeSessionCreateRequest(BaseModel):
    """Omnigent-shaped ``POST /v1/sessions`` request body (OB-§8.1)."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    agent_id: str | None = None
    title: str | None = None
    labels: dict[str, Any] = Field(default_factory=dict)
    host_type: str = "managed"
    host_id: str | None = None
    workspace: str | None = None
    model_override: str | None = None
    reasoning_effort: str | None = None
    terminal_launch_args: list[str] = Field(default_factory=list)
    endpoint_ref: str | None = None


class BridgeSessionEventRequest(BaseModel):
    """Omnigent-shaped ``POST /v1/sessions/{id}/events`` request body."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    type: str = Field(..., min_length=1)


@dataclass(frozen=True, slots=True)
class BridgePrincipalBinding:
    """Verified MoonMind identity for one bridge session-create request."""

    workflow_id: str
    correlation_id: str
    idempotency_key: str
    agent_run_id: str | None = None

    @property
    def effective_agent_run_id(self) -> str:
        """Return the durable AgentRun owner used by the bridge store."""

        return str(self.agent_run_id or "").strip() or self.correlation_id


class OmnigentSessionFacade(Protocol):
    """Mode-neutral public Session API contract for issue #3421."""

    async def list_agents(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def list_hosts(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def import_agent_bundle(
        self, *, filename: str, content: bytes, content_type: str
    ) -> dict[str, Any]:
        raise NotImplementedError

    async def create_session(
        self, *, request: BridgeSessionCreateRequest, binding: BridgePrincipalBinding
    ) -> dict[str, Any]:
        raise NotImplementedError

    async def get_session(self, session_id: str, **options: bool) -> dict[str, Any]:
        raise NotImplementedError

    async def get_session_owner(
        self, session_id: str
    ) -> BridgeSessionBinding | None:
        raise NotImplementedError

    async def attach_session(
        self, *, session_id: str, binding: BridgePrincipalBinding
    ) -> dict[str, Any]:
        raise NotImplementedError

    async def delete_session(self, session_id: str) -> dict[str, Any]:
        raise NotImplementedError

    async def stop_session(self, session_id: str) -> dict[str, Any]:
        raise NotImplementedError

    async def post_event(
        self, *, session_id: str, event: BridgeSessionEventRequest
    ) -> dict[str, Any]:
        raise NotImplementedError

    async def resolve_elicitation(
        self, *, session_id: str, elicitation_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        raise NotImplementedError

    async def read_review_workspace_file(
        self, session_id: str, path: str, max_bytes: int
    ) -> bytes:
        raise NotImplementedError

    async def get_resource(
        self, operation: str, session_id: str, value: str | None = None
    ) -> Any:
        raise NotImplementedError

    def stream_events(
        self, session_id: str, *, after: int = 0
    ) -> AsyncIterator[dict[str, Any]]:
        raise NotImplementedError


def validate_bridge_host_fields(
    *,
    host_type: str,
    host_id: str | None,
    workspace: str | None,
) -> None:
    """Enforce the OB-§8.3 managed/external host rules at the facade boundary.

    Violations raise :class:`OmnigentBridgeError` with ``user_error`` so the
    router returns a 400 rather than forwarding an invalid request upstream.
    """

    normalized_type = (host_type or "").strip().lower()
    host_id = (host_id or "").strip() or None
    workspace = (workspace or "").strip() or None

    if normalized_type not in {"managed", "external"}:
        raise OmnigentBridgeError(
            "host_type must be 'managed' or 'external'",
            failure_class="user_error",
        )

    if normalized_type == "managed":
        if host_id:
            raise OmnigentBridgeError(
                "Managed Omnigent sessions must not provide host_id",
                failure_class="user_error",
            )
        if workspace and not _is_git_url_with_optional_branch(workspace):
            raise OmnigentBridgeError(
                "Managed Omnigent session workspace must be a repository URL "
                "with optional #branch; local absolute paths are invalid",
                failure_class="user_error",
            )
        return

    # external
    if not host_id:
        raise OmnigentBridgeError(
            "External Omnigent sessions require host_id",
            failure_class="user_error",
        )
    if not workspace:
        raise OmnigentBridgeError(
            "External Omnigent sessions require an absolute host workspace path",
            failure_class="user_error",
        )
    if _is_git_url_with_optional_branch(workspace):
        raise OmnigentBridgeError(
            "External Omnigent session workspace must be an absolute host path, "
            "not a repository URL",
            failure_class="user_error",
        )
    if not workspace.startswith("/"):
        raise OmnigentBridgeError(
            "External Omnigent session workspace must be an absolute host path",
            failure_class="user_error",
        )


class OmnigentBridgeSessionProxy:
    """Proxy-mode Session/Host Protocol facade over the stock Omnigent Server."""

    def __init__(
        self,
        *,
        run_store: OmnigentBridgeSessionStore,
        client: OmnigentHttpClient,
        artifact_gateway: OmnigentArtifactGateway,
        config: OmnigentBridgeConfig | None = None,
        default_agent_name: str = "",
    ) -> None:
        self._run_store = run_store
        self._client = client
        self._artifact_gateway = artifact_gateway
        self._config = config or OmnigentBridgeConfig()
        default_name = (default_agent_name or "").strip()
        self._default_agent = (
            OmnigentAgentSelection(agent_name=default_name)
            if default_name
            else None
        )

    @property
    def config(self) -> OmnigentBridgeConfig:
        return self._config

    async def create_session(
        self,
        *,
        request: BridgeSessionCreateRequest,
        binding: BridgePrincipalBinding,
        default_agent_override: OmnigentAgentSelection | None = None,
    ) -> dict[str, Any]:
        """Create or reuse a proxy-mode Omnigent session (OB-§8.2).

        ``default_agent_override`` lets the launch boundary supply the typed,
        durable default agent ID resolved from an active default agent profile
        (MoonLadderStudios/MoonMind#3517 §8); when unset the configured
        name-based environment fallback is used.
        """

        self._require_proxy_mode()
        # OB-§8.3 host validation exposed through the facade.
        validate_bridge_host_fields(
            host_type=request.host_type,
            host_id=request.host_id,
            workspace=request.workspace,
        )

        exec_request = _build_execution_request(request, binding)

        # OB-§8.2 step 2 / §16 rule 1: read the durable row up front so an
        # idempotency key that is already bound to another MoonMind workflow is
        # rejected before any provider call, and so a durable retry that already
        # has a provider session can be served without re-resolving the target.
        existing = await self._run_store.get_existing(exec_request.idempotency_key)
        if existing is not None:
            self._assert_row_owner(existing, binding)
            reused_session_id = str(
                getattr(existing, "omnigent_session_id", None) or ""
            ).strip()
            if reused_session_id:
                return await self._reuse_attached_session(
                    exec_request=exec_request,
                    binding=binding,
                    row=existing,
                    session_id=reused_session_id,
                )

        selection = _selection(exec_request)
        endpoint_ref = str(selection.endpoint_ref or "default")

        async def _list_agents() -> list[dict[str, Any]]:
            return await self._list_agents_raw()

        effective_default_agent = default_agent_override or self._default_agent
        try:
            target = await resolve_omnigent_target(
                selection,
                list_agents=_list_agents,
                upload_agent_bundle=_unsupported_bundle_upload,
                default_agent=effective_default_agent,
            )
        except OmnigentAdapterError as exc:
            raise OmnigentBridgeError(
                str(exc), failure_class=exc.failure_class
            ) from exc

        payload = build_omnigent_session_create_payload(
            request=exec_request, selection=selection, target=target
        )
        payload["idempotency_key"] = exec_request.idempotency_key
        labels = payload.setdefault("labels", {})
        if isinstance(labels, dict):
            labels.setdefault("moonmind.issue", SOURCE_ISSUE)

        # Create or reuse the durable row by idempotency key (OB-§8.2 step 2),
        # persisting the *verified* MoonMind owner so later workflow-scoped
        # lookup/authorization binds to the workflow, not the correlation id.
        row = await self._run_store.get_or_create(
            request=exec_request,
            endpoint_ref=endpoint_ref,
            agent_id=target.agent_id,
            agent_name=target.agent_name,
            target_metadata={
                "hostType": selection.session.host_type,
                "workspace": selection.session.workspace,
                "hostProtocolMode": self._config.host_protocol_mode,
            },
            workflow_id=binding.workflow_id,
            agent_run_id=binding.effective_agent_run_id,
        )
        # Re-assert ownership after get_or_create closes the concurrent-create
        # race: a row created by another workflow under the same key must not be
        # reused under this caller's binding.
        self._assert_row_owner(row, binding)

        session_id = str(getattr(row, "omnigent_session_id", None) or "").strip()
        reused = bool(session_id)
        if not session_id:
            create_response = await self._forward_create(payload)
            session_id = _session_id(create_response)
            # Persist provider session id BEFORE any first-message prepare/post
            # (OB-§8.2 step 5).
            await self._run_store.attach_session(
                exec_request.idempotency_key, session_id
            )
        # Emit session.created (OB-§8.2 step 6) idempotently on both the create
        # and reuse paths. If a prior attempt attached the session id but crashed
        # before the journal write landed, a retry finds the session already
        # attached; re-emitting here (the store append is idempotent) prevents the
        # session.created event from being permanently lost on partial failure.
        snapshot = await self._best_effort_snapshot(session_id)
        raw_capabilities = snapshot.get("interventionCapabilities")
        if not isinstance(raw_capabilities, dict):
            raw_capabilities = snapshot.get("capabilities")
        capabilities = (
            {
                key: value
                for key, value in raw_capabilities.items()
                if isinstance(key, str) and isinstance(value, bool)
            }
            if isinstance(raw_capabilities, dict)
            else None
        )
        await self._run_store.record_session_created(
            exec_request.idempotency_key,
            session_id=session_id,
            agent_id=target.agent_id,
            endpoint_ref=endpoint_ref,
            capabilities=capabilities,
        )
        return self._session_response(
            snapshot=snapshot,
            session_id=session_id,
            binding=binding,
            reused=reused,
        )

    async def _reuse_attached_session(
        self,
        *,
        exec_request: AgentExecutionRequest,
        binding: BridgePrincipalBinding,
        row: Any,
        session_id: str,
    ) -> dict[str, Any]:
        """Serve a durable retry whose provider session is already attached.

        Skips target resolution and the upstream create entirely (OB-§8.2): a
        default-agent request must not fail an otherwise-safe idempotent retry
        just because ``/v1/agents`` is momentarily down or the default agent
        renamed. ``session.created`` is still re-emitted idempotently so a prior
        partial failure (attach landed, journal write did not) recovers.
        """

        endpoint_ref = str(getattr(row, "omnigent_endpoint_ref", None) or "default")
        agent_id = getattr(row, "omnigent_agent_id", None)
        snapshot = await self._best_effort_snapshot(session_id)
        raw_capabilities = snapshot.get("interventionCapabilities")
        if not isinstance(raw_capabilities, dict):
            raw_capabilities = snapshot.get("capabilities")
        capabilities = (
            {
                key: value
                for key, value in raw_capabilities.items()
                if isinstance(key, str) and isinstance(value, bool)
            }
            if isinstance(raw_capabilities, dict)
            else None
        )
        await self._run_store.record_session_created(
            exec_request.idempotency_key,
            session_id=session_id,
            agent_id=agent_id,
            endpoint_ref=endpoint_ref,
            capabilities=capabilities,
        )
        return self._session_response(
            snapshot=snapshot,
            session_id=session_id,
            binding=binding,
            reused=True,
        )

    def _assert_row_owner(self, row: Any, binding: BridgePrincipalBinding) -> None:
        """Refuse cross-owner reuse of a bridge idempotency key (§16 rule 1).

        A durable bridge row (idempotency key) may only be reused by the
        MoonMind workflow that created it. Idempotency keys are caller-supplied
        labels on this public API, so a key already bound to another workflow
        fails fast instead of leaking that workflow's session snapshot.
        """

        stored_workflow_id = str(
            getattr(row, "moonmind_workflow_id", None) or ""
        ).strip()
        if stored_workflow_id and stored_workflow_id != binding.workflow_id:
            raise OmnigentBridgeError(
                "Omnigent bridge idempotency key is bound to a different MoonMind "
                "workflow; refusing cross-owner reuse",
                failure_class="user_error",
                status_code=409,
            )
        metadata = getattr(row, "metadata_", None)
        if (
            isinstance(metadata, dict)
            and metadata.get("hostProtocolMode") == HOST_PROTOCOL_MODE_EMBEDDED
        ):
            # An old key may arrive after the deployment has selected proxy
            # mode. It retains its recorded identity and must never be reused
            # against the current upstream or turned into a fresh session.
            raise OmnigentBridgeError(
                EMBEDDED_TRANSPORT_RETIRED_MESSAGE,
                failure_class="user_error",
                status_code=410,
                code=EMBEDDED_TRANSPORT_RETIRED_CODE,
            )

    async def get_session(self, session_id: str, **options: bool) -> dict[str, Any]:
        """Return an Omnigent-shaped session snapshot (OB-§8.2 / §4.1).

        ``options`` are the read options of ``OmnigentHttpClient.get_session``.
        """

        self._require_proxy_mode()
        started = time.monotonic()
        with control_plane_spans.omnigent_span(
            control_plane_spans.PROVIDER_OBSERVE_SNAPSHOT,
            observation_source="upstream_proxy",
        ):
            try:
                snapshot = await self._client.get_session(session_id, **options)
            except OmnigentClientError as exc:
                _metric_increment(control_plane_metrics.SNAPSHOT_ERRORS)
                raise OmnigentBridgeError(
                    str(exc),
                    failure_class=exc.failure_class,
                    status_code=exc.status_code,
                ) from exc
            finally:
                _metric_observe(
                    control_plane_metrics.SNAPSHOT_LATENCY,
                    time.monotonic() - started,
                )
        if not isinstance(snapshot, dict):
            snapshot = {}
        snapshot.setdefault("id", session_id)
        return snapshot

    async def list_child_sessions(self, session_id: str) -> Any:
        """Return one page of a session's direct, unarchived children."""

        self._require_proxy_mode()
        try:
            async with asyncio.timeout(CHILD_LISTING_TIMEOUT_SECONDS):
                return await self._client.list_session_child_sessions(
                    session_id, limit=CHILD_LISTING_LIMIT
                )
        except TimeoutError as exc:
            raise OmnigentBridgeError(
                "Omnigent did not list the child sessions in time",
                failure_class="integration_error",
                status_code=504,
                code="omnigent_bridge_upstream_timeout",
            ) from exc
        except OmnigentClientError as exc:
            raise _bridge_client_error(exc, optional=True) from exc

    async def session_journal_supported(self) -> bool:
        """Whether the server keeps task journals: ``session_journal`` in ``/v1/info``.

        A server that answers without the flag, or with anything but ``true``,
        does not. A failed or late read raises, because it says nothing either way.
        """

        self._require_proxy_mode()
        try:
            async with asyncio.timeout(JOURNAL_READ_TIMEOUT_SECONDS):
                info = await self._client.get_server_info()
        except TimeoutError as exc:
            raise OmnigentBridgeError(
                "Omnigent did not describe its features in time",
                failure_class="integration_error",
                status_code=504,
                code="omnigent_bridge_upstream_timeout",
            ) from exc
        except OmnigentClientError as exc:
            raise _bridge_client_error(exc) from exc
        return isinstance(info, dict) and info.get("session_journal") is True

    async def list_session_journal(self, session_id: str, query: dict[str, Any]) -> Any:
        """Return one page of a session's task journal."""

        self._require_proxy_mode()
        try:
            async with asyncio.timeout(JOURNAL_READ_TIMEOUT_SECONDS):
                return await self._client.list_session_journal(session_id, **query)
        except TimeoutError as exc:
            raise OmnigentBridgeError(
                "Omnigent did not read the session journal in time",
                failure_class="integration_error",
                status_code=504,
                code="omnigent_bridge_upstream_timeout",
            ) from exc
        except OmnigentClientError as exc:
            if _is_stale_cursor(exc):
                raise _stale_cursor_error("a journal entry") from exc
            raise _bridge_client_error(exc) from exc

    async def list_session_agent_costs(
        self, session_id: str, *, limit: int, after: str | None = None
    ) -> Any:
        """Return one page of display costs for a session's agent tree."""

        return await self._read_breakdown(
            "agent costs",
            lambda: self._client.list_session_agent_costs(
                session_id, limit=limit, after=after
            ),
        )

    async def get_session_context_breakdown(self, session_id: str) -> Any:
        """Return Omnigent's estimate of what fills a session's context window."""

        return await self._read_breakdown(
            "context breakdown",
            lambda: self._client.get_session_context_breakdown(session_id),
        )

    async def _read_breakdown(
        self, what: str, read: Callable[[], Awaitable[Any]]
    ) -> Any:
        """Make one bounded read of a route that older servers lack (404)."""

        self._require_proxy_mode()
        try:
            async with asyncio.timeout(BREAKDOWN_READ_TIMEOUT_SECONDS):
                return await read()
        except TimeoutError as exc:
            raise OmnigentBridgeError(
                f"Omnigent did not read the {what} in time",
                failure_class="integration_error",
                status_code=504,
                code="omnigent_bridge_upstream_timeout",
            ) from exc
        except OmnigentClientError as exc:
            if _is_stale_cursor(exc):
                raise _stale_cursor_error("an agent") from exc
            raise _bridge_client_error(exc, optional=True) from exc

    async def get_session_owner(self, session_id: str) -> BridgeSessionBinding | None:
        """Return the MoonMind identity bound to a provider ``session_id``.

        Read-only durable lookup so the Session API Facade can authorize a
        direct session read (OB-§16 rule 1) before proxying it upstream with
        the service credential. Returns ``None`` when the bridge has no row
        bound to the provider session id.
        """

        return await self._run_store.get_session_owner(session_id)

    async def attach_session(
        self, *, session_id: str, binding: BridgePrincipalBinding
    ) -> dict[str, Any]:
        """Reconcile a provider session only into an existing owned binding."""

        self._require_proxy_mode()
        row = await self._run_store.get_existing(binding.idempotency_key)
        if row is None:
            raise OmnigentBridgeError(
                "No durable MoonMind binding exists for this idempotency key",
                failure_class="user_error",
                status_code=404,
                code="omnigent_bridge_session_unknown",
            )
        self._assert_row_owner(row, binding)
        attached = str(getattr(row, "omnigent_session_id", None) or "").strip()
        if attached and attached != session_id:
            raise OmnigentBridgeError(
                "The durable binding is already attached to another provider session",
                failure_class="user_error",
                status_code=409,
                code="omnigent_bridge_session_conflict",
            )
        owner = await self._run_store.get_session_owner(session_id)
        if owner is not None and (
            owner.workflow_id != binding.workflow_id
            or owner.agent_run_id != binding.effective_agent_run_id
        ):
            raise OmnigentBridgeError(
                "Provider session is already attached to another MoonMind owner",
                failure_class="user_error",
                status_code=409,
                code="omnigent_bridge_session_conflict",
            )
        # Verify provider identity before persisting the attachment.
        snapshot = await self.get_session(session_id)
        labels = snapshot.get("labels")
        if labels is not None and not isinstance(labels, dict):
            raise OmnigentBridgeError(
                "Omnigent session labels have an unsupported response shape",
                failure_class="integration_error",
                status_code=502,
                code="omnigent_bridge_upstream_payload",
            )
        provider_key = str(
            snapshot.get("idempotency_key")
            or snapshot.get("idempotencyKey")
            or (labels or {}).get("moonmind.idempotency_key")
            or ""
        ).strip()
        # Stock Omnigent snapshots do not guarantee that the create request's
        # idempotency key is echoed back.  An already-attached durable row is
        # authoritative evidence for reconciliation after the session id and
        # owner checks above.  A previously unattached row still requires the
        # provider marker so callers cannot claim an arbitrary session.
        if provider_key != binding.idempotency_key and not (
            attached and not provider_key
        ):
            raise OmnigentBridgeError(
                "Provider session ownership metadata does not match this binding",
                failure_class="user_error",
                status_code=409,
                code="omnigent_bridge_session_conflict",
            )
        if not attached:
            await self._run_store.attach_session(binding.idempotency_key, session_id)
        await self._run_store.record_session_created(
            binding.idempotency_key,
            session_id=session_id,
            agent_id=getattr(row, "omnigent_agent_id", None),
            endpoint_ref=getattr(row, "omnigent_endpoint_ref", None),
        )
        return self._session_response(
            snapshot=snapshot, session_id=session_id, binding=binding, reused=True
        )

    async def list_hosts(self) -> list[dict[str, Any]]:
        """Return bounded readiness metadata; host identity is never an input."""

        self._require_proxy_mode()
        try:
            hosts = await self._client.list_hosts()
        except OmnigentClientError as exc:
            raise _bridge_client_error(exc) from exc
        if not isinstance(hosts, list):
            raise OmnigentBridgeError(
                "Omnigent host catalog has an unsupported response shape",
                failure_class="integration_error",
                status_code=502,
                code="omnigent_bridge_upstream_payload",
            )
        return [
            {
                key: host[key]
                for key in ("id", "name", "status", "ready", "capabilities")
                if key in host
            }
            for host in hosts[:_MAX_FACADE_RESOURCE_ITEMS]
            if isinstance(host, dict)
        ]

    async def stream_events(self, session_id: str, *, after: int = 0):
        self._require_proxy_mode()
        if after:
            raise OmnigentBridgeError(
                "The upstream proxy does not support durable event cursors",
                failure_class="user_error",
                status_code=409,
                code="omnigent_bridge_capability_unavailable",
            )
        for attempt in range(_MAX_STREAM_RECONNECTS + 1):
            try:
                event_stream = self._client.stream_events(session_id).__aiter__()
                connected = False
                while True:
                    try:
                        with control_plane_spans.omnigent_span(
                            control_plane_spans.PROVIDER_READ_EVENT_BATCH,
                            observation_source="upstream_sse",
                            retry_outcome="initial" if attempt == 0 else "retry",
                        ):
                            event = await anext(event_stream)
                    except StopAsyncIteration:
                        break
                    if not connected:
                        connected = True
                        _metric_increment(
                            control_plane_metrics.TRANSPORT_READINESS,
                            transport="sse",
                            readiness="ready",
                        )
                    yield event
            except OmnigentClientError as exc:
                _metric_increment(
                    control_plane_metrics.TRANSPORT_EVENTS,
                    transport="sse",
                    transport_outcome="disconnect",
                )
                if attempt >= _MAX_STREAM_RECONNECTS:
                    _metric_increment(
                        control_plane_metrics.TRANSPORT_EVENTS,
                        transport="sse",
                        transport_outcome="failure",
                    )
                    raise _bridge_client_error(exc) from exc
            else:
                # A clean EOF still disconnects the event transport. The
                # authoritative snapshot below decides whether that is normal
                # terminal closure or requires a bounded reconnect.
                _metric_increment(
                    control_plane_metrics.TRANSPORT_EVENTS,
                    transport="sse",
                    transport_outcome="disconnect",
                )
            snapshot = await self.get_session(session_id)
            status = str(snapshot.get("status") or "").strip().lower()
            if status in _TERMINAL_SESSION_STATUSES:
                return
            if attempt < _MAX_STREAM_RECONNECTS:
                _metric_increment(
                    control_plane_metrics.TRANSPORT_EVENTS,
                    transport="sse",
                    transport_outcome="reconnect",
                )
                await asyncio.sleep(min(2**attempt, 4))
        raise OmnigentBridgeError(
            "Omnigent event stream disconnected while the session remained active",
            failure_class="integration_error",
            status_code=502,
            code="omnigent_bridge_upstream_transport",
        )

    async def stop_session(self, session_id: str) -> dict[str, Any]:
        """Stop a provider session through the common lifecycle contract."""

        return await self.post_event(
            session_id=session_id,
            event=BridgeSessionEventRequest(type="stop_session"),
        )

    async def delete_session(self, session_id: str) -> dict[str, Any]:
        self._require_proxy_mode()
        if not self._config.session_defaults.delete_provider_session_after_harvest:
            raise OmnigentBridgeError(
                "Provider session deletion is disabled by bridge policy",
                failure_class="user_error",
                status_code=409,
                code="omnigent_bridge_capability_unavailable",
            )
        try:
            return await delete_captured_session(
                store=self._run_store,
                client=self._client,
                artifact_gateway=self._artifact_gateway,
                session_id=session_id,
            )
        except SessionDeletionRefused as exc:
            raise OmnigentBridgeError(
                "Provider session cannot be deleted before resource harvest "
                f"completes. {exc}",
                failure_class="user_error",
                status_code=409,
                code="omnigent_bridge_harvest_required",
                public_details={"reason": exc.reason},
            ) from exc
        except OmnigentClientError as exc:
            raise _bridge_client_error(exc) from exc

    async def read_review_workspace_file(
        self, session_id: str, path: str, max_bytes: int
    ) -> bytes:
        """Read exact workspace-confined bytes, not owner-scope browser previews."""
        from moonmind.workflows.review_sets import (
            MAX_REVIEW_FILE_BYTES,
            workspace_file_path,
        )

        self._require_proxy_mode()
        if not 0 < max_bytes <= MAX_REVIEW_FILE_BYTES:
            raise ValueError("invalid review file read limit")
        return await self._client.get_workspace_file(
            _safe_resource_identifier(session_id),
            workspace_file_path(path),
            max_bytes=max_bytes,
            workspace_only=True,
        )

    async def get_resource(
        self, operation: str, session_id: str, value: str | None = None
    ):
        """Execute one bounded resource operation through the owned proxy."""

        self._require_proxy_mode()
        if value is not None:
            value = _safe_resource_identifier(value)
        # An index keeps the client's own limit: it is cut to its first entries
        # below, so a long one is usable although it exceeds what is returned.
        limit = _MAX_FACADE_RESOURCE_BYTES
        operations = {
            "changed_files": lambda: self._client.list_changed_files(session_id),
            "workspace_files": lambda: self._client.list_workspace_files(session_id),
            "workspace_file": lambda: self._client.get_workspace_file(
                session_id, value or "", max_bytes=limit
            ),
            "workspace_diff": lambda: self._client.get_workspace_diff(
                session_id, value or "", max_bytes=limit
            ),
            "session_files": lambda: self._client.list_session_files(session_id),
            "session_file": lambda: self._client.get_session_file_content(
                session_id, value or "", max_bytes=limit
            ),
        }
        try:
            result = await operations[operation]()
        except OmnigentResourceTooLargeError as exc:
            raise OmnigentBridgeError(
                "Upstream resource exceeds the bridge response limit",
                failure_class="integration_error",
                status_code=502,
                code="omnigent_bridge_response_too_large",
            ) from exc
        except OmnigentClientError as exc:
            raise _bridge_client_error(exc, optional=True) from exc
        if isinstance(result, bytes):
            return result
        bounded = _bound_resource_lists(result)
        try:
            encoded = json.dumps(bounded, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError, RecursionError) as exc:
            raise OmnigentBridgeError(
                "Upstream resource index is malformed",
                failure_class="integration_error",
                status_code=502,
                code="omnigent_bridge_upstream_payload",
            ) from exc
        if len(encoded) > _MAX_FACADE_RESOURCE_BYTES:
            raise OmnigentBridgeError(
                "Upstream resource index exceeds the bridge response limit",
                failure_class="integration_error",
                status_code=502,
                code="omnigent_bridge_response_too_large",
            )
        return bounded

    async def post_event(
        self,
        *,
        session_id: str,
        event: BridgeSessionEventRequest,
    ) -> dict[str, Any]:
        """Apply an Omnigent control event at the bridge boundary (OB-§11)."""

        self._require_proxy_mode()
        event_payload = event.model_dump(by_alias=True, exclude_none=True)
        event_type = str(event_payload.get("type") or "").strip()
        if event_type == "harvest_session":
            return await self.harvest_session(session_id)
        if event_type in {"clear_session", "reset_session"}:
            return self.clear_session_policy(session_id)
        try:
            return await self._client.post_event(session_id, event_payload)
        except OmnigentClientError as exc:
            raise OmnigentBridgeError(
                str(exc),
                failure_class=exc.failure_class,
                status_code=exc.status_code,
            ) from exc

    async def resolve_elicitation(
        self,
        *,
        session_id: str,
        elicitation_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Resolve a pending Omnigent elicitation through the compatibility API."""

        self._require_proxy_mode()
        try:
            return await self._client.resolve_elicitation(
                session_id,
                elicitation_id,
                payload,
            )
        except OmnigentClientError as exc:
            raise OmnigentBridgeError(
                str(exc),
                failure_class=exc.failure_class,
                status_code=exc.status_code,
            ) from exc

    async def harvest_session(self, session_id: str) -> dict[str, Any]:
        """Save the session's evidence as artifacts and commit its receipt.

        This is a bridge-local action over the host's resource APIs, not a
        native host control. The receipt is what later permits a deletion.
        """

        self._require_proxy_mode()
        row = await self._run_store.get_session_by_provider_session_id(session_id)
        if row is None:
            raise OmnigentBridgeError(
                "No durable MoonMind binding exists for this provider session",
                failure_class="user_error",
                status_code=404,
                code="omnigent_bridge_session_unknown",
            )
        try:
            snapshot = await self._client.get_session(session_id)
            bundle = await _build_capture_bundle(
                client=self._client,
                artifact_gateway=self._artifact_gateway,
                request=_harvest_request(row),
                session_id=session_id,
                agent_id=row.omnigent_agent_id,
                initial_snapshot=None,
                final_snapshot=snapshot,
                first_message_request=None,
                first_message_response=None,
                first_message_posted=False,
                first_message_response_identifiers=None,
                journal=None,
                terminal_status=row.status,
                diagnostics={"bridgeHarvest": True},
                harvest_resources=True,
                capture_policy=self._config.session_defaults.capture.harvest_settings(),
                before_deletion=True,
            )
        except OmnigentClientError as exc:
            raise _bridge_client_error(exc) from exc
        except (OmnigentArtifactError, TemporalArtifactError) as exc:
            raise OmnigentBridgeError(
                "Session evidence could not be saved",
                failure_class="system_error",
                status_code=503,
                code="omnigent_bridge_evidence_unavailable",
            ) from exc
        receipt = build_capture_receipt(session_id, bundle)
        await self._run_store.record_capture_receipt(
            row.bridge_session_id,
            receipt,
            diagnostics_ref=bundle.diagnostics_ref,
            resource_projection=bundle.resource_projection,
        )
        unavailable = bundle.resource_projection["unavailableReasons"]
        diagnostics = [
            {"code": code, "requiredForDeletion": True}
            for code in receipt.missing_evidence
        ]
        if "workspaceDiffsUnavailable" in unavailable and receipt.complete:
            diagnostics.append(
                {
                    "code": "workspaceDiffs_unavailable",
                    "message": unavailable["workspaceDiffsUnavailable"],
                    "requiredForDeletion": False,
                }
            )
        if not receipt.complete:
            status = "incomplete"
        else:
            status = "completed_with_diagnostics" if diagnostics else "completed"
        return {
            "type": "harvest_session",
            "status": status,
            "moonmind": {
                "bridgeLocal": True,
                "hostNativeEquivalent": False,
                "policy": (
                    "Resource harvest is a MoonMind bridge-local artifact action; "
                    "the unchanged host is queried through resource APIs rather "
                    "than sent a fake native control."
                ),
                "diagnostics": diagnostics,
            },
            "captureManifestRef": bundle.capture_manifest_ref,
            "resources": bundle.resource_projection,
        }

    def clear_session_policy(self, session_id: str) -> dict[str, Any]:
        """Return the explicit clear/reset policy for unchanged Omnigent hosts."""

        self._require_proxy_mode()
        return {
            "type": "clear_session",
            "status": "requires_new_session",
            "sessionId": session_id,
            "moonmind": {
                "bridgeLocal": True,
                "hostNativeEquivalent": False,
                "policy": (
                    "The compatibility profile does not expose a Codex-like "
                    "clear_session control for an unchanged host. Clear/reset "
                    "must be represented by creating a new Omnigent session with "
                    "a new idempotency key and carrying forward MoonMind evidence "
                    "refs as needed."
                ),
                "diagnostics": [
                    {
                        "code": "host_native_clear_session_unavailable",
                        "failureClass": "user_error",
                        "recommendedAction": "create_new_session",
                    }
                ],
            },
        }

    async def list_agents(self) -> list[dict[str, Any]]:
        """Serve the bridge catalog from stock ``GET /v1/agents`` (OB-§4.1)."""

        self._require_proxy_mode()
        return await self._list_agents_raw()

    async def import_agent_bundle(
        self, *, filename: str, content: bytes, content_type: str
    ) -> dict[str, Any]:
        """Publish a prevalidated immutable bundle to the configured endpoint."""

        self._require_proxy_mode()
        try:
            return await self._client.create_agent_bundle(
                filename=filename, content=content, content_type=content_type
            )
        except OmnigentClientError as exc:
            raise OmnigentBridgeError(
                str(exc),
                failure_class=exc.failure_class,
                status_code=exc.status_code,
            ) from exc

    async def _list_agents_raw(self) -> list[dict[str, Any]]:
        try:
            agents = await self._client.list_agents()
        except OmnigentClientError as exc:
            raise OmnigentBridgeError(
                str(exc),
                failure_class=exc.failure_class,
                status_code=exc.status_code,
            ) from exc
        if isinstance(agents, list):
            return [item for item in agents if isinstance(item, dict)]
        return []

    async def _forward_create(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self._client.create_session(payload)
        except OmnigentClientError as exc:
            raise OmnigentBridgeError(
                str(exc),
                failure_class=exc.failure_class,
                status_code=exc.status_code,
            ) from exc

    async def _best_effort_snapshot(self, session_id: str) -> dict[str, Any]:
        try:
            snapshot = await self._client.get_session(session_id)
        except OmnigentClientError:
            snapshot = {}
        if not isinstance(snapshot, dict):
            snapshot = {}
        return snapshot

    def _session_response(
        self,
        *,
        snapshot: dict[str, Any],
        session_id: str,
        binding: BridgePrincipalBinding,
        reused: bool,
    ) -> dict[str, Any]:
        response = dict(snapshot)
        response["id"] = session_id
        response["moonmind"] = {
            "workflowId": binding.workflow_id,
            "agentRunId": binding.effective_agent_run_id,
            "idempotencyKey": binding.idempotency_key,
            "reused": reused,
            "hostProtocolMode": self._config.host_protocol_mode,
            "sourceIssue": SOURCE_ISSUE,
        }
        return response

    def _require_proxy_mode(self) -> None:
        if self._config.host_protocol_mode != HOST_PROTOCOL_MODE_PROXY:
            raise OmnigentBridgeError(
                "Omnigent bridge only implements upstream_omnigent_server_proxy "
                f"mode; got '{self._config.host_protocol_mode}'",
                failure_class="system_error",
                status_code=501,
            )


def _build_execution_request(
    request: BridgeSessionCreateRequest,
    binding: BridgePrincipalBinding,
) -> AgentExecutionRequest:
    """Translate an Omnigent-shaped request into an ``AgentExecutionRequest``."""

    session_params: dict[str, Any] = {
        "hostType": request.host_type,
        "workspace": (request.workspace or "").strip() or None,
        "hostId": (request.host_id or "").strip() or None,
        "title": request.title,
        "labels": dict(request.labels or {}),
        "modelOverride": request.model_override,
        "reasoningEffort": request.reasoning_effort,
        "terminalLaunchArgs": list(request.terminal_launch_args or []),
        # The facade does not force a managed workspace; OB-§8.3 workspace
        # requirements are validated by validate_bridge_host_fields.
        "allowEmptyWorkspace": True,
    }
    omnigent_params: dict[str, Any] = {
        "endpointRef": (request.endpoint_ref or "").strip() or "default",
        "session": {
            key: value for key, value in session_params.items() if value is not None
        },
    }
    agent_id = (request.agent_id or "").strip()
    if agent_id:
        omnigent_params["agent"] = {"agentId": agent_id}

    return AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId=binding.correlation_id,
        idempotencyKey=binding.idempotency_key,
        parameters={"omnigent": omnigent_params},
    )


def _harvest_request(row: Any) -> AgentExecutionRequest:
    """Attribute harvested artifacts to the execution that owns the session.

    Saved history is read with that execution's access, so evidence without
    this link would be unreadable once the provider session is gone.
    """

    workflow_id = row.moonmind_workflow_id
    run_id = row.moonmind_run_id or row.moonmind_agent_run_id
    step_id = "bridge-harvest"
    return AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId=row.moonmind_agent_run_id,
        idempotencyKey=row.idempotency_key,
        stepExecution=AgentRuntimeStepExecutionLaunch(
            workflowId=workflow_id,
            runId=run_id,
            logicalStepId=step_id,
            executionOrdinal=1,
            stepExecutionId=f"{workflow_id}:{run_id}:{step_id}:execution:1",
            runtimeContextPolicy="fresh_agent_run",
        ),
    )


def _selection(exec_request: AgentExecutionRequest) -> OmnigentExecutionSelection:
    try:
        return build_omnigent_selection(exec_request)
    except OmnigentAdapterError as exc:
        raise OmnigentBridgeError(str(exc), failure_class=exc.failure_class) from exc


def _safe_resource_identifier(value: str) -> str:
    candidate = str(value or "").strip()
    # A remaining percent escape means the request may be double encoded. The
    # upstream client performs the one and only encoding step.
    if (
        not candidate
        or candidate.startswith(("/", "\\"))
        or "\\" in candidate
        or "%" in candidate
        or "\x00" in candidate
        or any(part in {"", ".", ".."} for part in PurePosixPath(candidate).parts)
    ):
        raise OmnigentBridgeError(
            "Invalid or traversal-unsafe resource identifier",
            failure_class="user_error",
            status_code=400,
            code="omnigent_bridge_resource_path_invalid",
        )
    return candidate


def _bound_resource_lists(value: Any) -> Any:
    if isinstance(value, list):
        return [
            _bound_resource_lists(item) for item in value[:_MAX_FACADE_RESOURCE_ITEMS]
        ]
    if isinstance(value, dict):
        return {key: _bound_resource_lists(item) for key, item in value.items()}
    return value


def _stable_error_code(failure_class: str, status_code: int | None) -> str:
    if status_code in {401, 403}:
        return "omnigent_bridge_upstream_auth"
    if status_code == 404:
        return "omnigent_bridge_upstream_missing"
    if status_code in {408, 504}:
        return "omnigent_bridge_upstream_timeout"
    if status_code in {400, 409, 422}:
        return "omnigent_bridge_upstream_payload"
    if failure_class == "user_error":
        return "omnigent_bridge_invalid_request"
    if failure_class == "integration_error":
        return "omnigent_bridge_upstream_transport"
    return "omnigent_bridge_internal"


def _bridge_client_error(
    exc: OmnigentClientError, *, optional: bool = False
) -> OmnigentBridgeError:
    code = _stable_error_code(exc.failure_class, exc.status_code)
    if optional and exc.status_code in {404, 405, 501}:
        code = "omnigent_bridge_capability_unavailable"
    facade_status = 502 if exc.status_code in {401, 403} else exc.status_code
    return OmnigentBridgeError(
        str(exc),
        failure_class=exc.failure_class,
        status_code=facade_status,
        code=code,
    )


def _is_stale_cursor(exc: OmnigentClientError) -> bool:
    """Whether Omnigent refused a page cursor that no longer names a row."""

    body = exc.response_body
    error = body.get("error") if isinstance(body, dict) else None
    return (
        exc.status_code == 400
        and isinstance(error, dict)
        and error.get("code") == "stale_cursor"
    )


def _stale_cursor_error(row: str) -> OmnigentBridgeError:
    return OmnigentBridgeError(
        f"The cursor no longer names {row}",
        failure_class="user_error",
        status_code=400,
        code="omnigent_bridge_stale_cursor",
    )


def _session_id(payload: dict[str, Any]) -> str:
    raw = payload.get("id") or payload.get("session_id") or payload.get("sessionId")
    session_id = str(raw or "").strip()
    if not session_id:
        raise OmnigentBridgeError(
            "Omnigent session creation response missing session id",
            failure_class="integration_error",
        )
    return session_id


async def _unsupported_bundle_upload(bundle_ref: str) -> dict[str, Any]:
    raise OmnigentBridgeError(
        f"Omnigent bundleRef cannot be resolved by the bridge proxy: {bundle_ref}",
        failure_class="user_error",
    )


__all__ = [
    "SOURCE_ISSUE",
    "BridgePrincipalBinding",
    "BridgeSessionEventRequest",
    "BridgeSessionCreateRequest",
    "OmnigentBridgeError",
    "OmnigentBridgeSessionProxy",
    "validate_bridge_host_fields",
]
