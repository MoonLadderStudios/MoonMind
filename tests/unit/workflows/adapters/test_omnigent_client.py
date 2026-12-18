"""MM-990 tests for the thin Omnigent HTTP client."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from contextlib import aclosing

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import FileResponse

from moonmind.omnigent.bridge_artifacts import OmnigentContractError
from moonmind.omnigent.bridge_events import build_omnigent_bridge_event
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from moonmind.workflows.adapters.omnigent_client import (
    OmnigentClientError,
    OmnigentHttpClient,
    aclose_shared_pool_client,
    default_omnigent_pool_limits,
    init_shared_pool_client,
    parse_sse_line,
    shared_pool_client,
)


@pytest.mark.asyncio
async def test_omnigent_client_exposes_confirmed_operations() -> None:
    requested_paths: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        if request.method == "GET" and request.url.path == "/v1/agents":
            assert request.url.params["limit"] == "1000"
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [
                        {
                            "id": "ag_1",
                            "name": "codex-native-ui",
                            "harness": "codex-native",
                            "builtin": True,
                        }
                    ],
                    "has_more": False,
                },
            )
        if request.method == "GET" and request.url.path == "/v1/hosts":
            return httpx.Response(
                200,
                json={
                    "hosts": [
                        {
                            "host_id": "host-1",
                            "name": "mm-host-1",
                            "status": "online",
                            "configured_harnesses": {"codex-native": True},
                        }
                    ]
                },
            )
        if request.method == "GET" and request.url.path.endswith("/diff/src/app.py"):
            return httpx.Response(
                200, content=b"diff --git a/src/app.py b/src/app.py\n"
            )
        if request.method == "GET" and request.url.path.endswith(
            "/filesystem/src/app.py"
        ):
            return httpx.Response(200, content=b"print('ok')\n")
        if request.method == "DELETE":
            assert request.url.path == "/v1/sessions/sess_1"
            assert request.url.query == b"delete_branch=false"
        return httpx.Response(200, json={"ok": True})

    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        api_token="secret-token",
        transport=httpx.MockTransport(handler),
    )

    assert await client.list_agents() == [
        {
            "id": "ag_1",
            "name": "codex-native-ui",
            "harness": "codex-native",
            "builtin": True,
            "capabilities": ["session.start"],
        }
    ]
    assert await client.list_hosts() == [
        {
            "host_id": "host-1",
            "name": "mm-host-1",
            "status": "online",
            "configured_harnesses": {"codex-native": True},
        }
    ]
    assert "/v1/hosts" in requested_paths
    assert await client.create_agent_bundle(
        filename="bundle.tgz",
        content=b"x",
    ) == {"ok": True}
    assert await client.create_session({"agent_id": "ag_1"}) == {"ok": True}
    assert await client.get_session("sess_1") == {"ok": True}
    assert await client.post_event("sess_1", {"type": "message"}) == {"ok": True}
    assert await client.resolve_elicitation(
        "sess_1",
        "el_1",
        {"answer": "yes"},
    ) == {"ok": True}
    assert await client.list_changed_files("sess_1") == {"ok": True}
    assert await client.list_workspace_files("sess_1") == {"ok": True}
    assert await client.get_workspace_file("sess_1", "src/app.py") == b"print('ok')\n"
    assert (
        await client.get_workspace_diff(
            "sess_1",
            "src/app.py",
        )
        == b"diff --git a/src/app.py b/src/app.py\n"
    )
    assert await client.list_session_files("sess_1") == {"ok": True}
    assert await client.interrupt("sess_1") == {"ok": True}
    assert await client.stop_session("sess_1") == {"ok": True}
    assert await client.delete_session("sess_1") == {"ok": True}


@pytest.mark.asyncio
async def test_host_requests_encode_each_identifier_as_one_path_segment() -> None:
    requested: list[bytes] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.raw_path)
        return httpx.Response(200, json={"ok": True})

    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(handler),
    )
    await client.get_host("h/1")
    await client.get_host_model_options("h/1", "x/y")

    assert requested == [
        b"/v1/hosts/h%2F1",
        b"/v1/hosts/h%2F1/harnesses/x%2Fy/model-options",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "encoding,body",
    [
        ("utf-8", "Native report: café ☾\n".encode()),
        ("utf-8", b'{"api_key":"synthetic-file-content"}\n'),
        ("base64", b"\x00\xff\x80native\n"),
        ("base64", b""),
    ],
)
async def test_workspace_file_decodes_stock_envelope_without_redacting_bytes(
    encoding, body
):
    payload = {
        "object": "session.environment.filesystem.file_content",
        "path": "report.bin",
        "encoding": encoding,
        "bytes": len(body),
        "truncated": False,
        "content": body.decode()
        if encoding == "utf-8"
        else base64.b64encode(body).decode(),
    }
    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload)),
    )
    assert await client.get_workspace_file("session", "report.bin") == body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "updates",
    [
        {"encoding": "unknown"},
        {"encoding": None},
        {"encoding": "base64", "content": "not base64!"},
        {"content": None},
        {"content": {"text": "report"}},
        {"content": "\ud800"},
        {"bytes": 99},
        {"bytes": True},
        {"bytes": None},
        {"truncated": True},
        {"truncated": "false"},
        {"truncated": None},
        {"path": "different.txt"},
        {"path": None},
        {"object": "session.environment.filesystem.file_diff"},
        {"object": "session.environment.filesystem.unknown"},
    ],
)
async def test_workspace_file_rejects_incomplete_or_malformed_stock_envelope(updates):
    payload = {
        "object": "session.environment.filesystem.file_content",
        "path": "report.txt",
        "encoding": "utf-8",
        "bytes": 6,
        "truncated": False,
        "content": "report",
        **updates,
    }
    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                content=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
            )
        ),
    )
    with pytest.raises(OmnigentClientError, match="workspace file") as caught:
        await client.get_workspace_file("session", "report.txt")
    assert caught.value.failure_class == "integration_error"
    assert "report" not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b"plain file\n",
        b"{broken json",
        b'{"content":"ordinary JSON file"}',
        (
            b'{"object":"session.environment.filesystem.file_content","path":"report.txt",'
            b'"encoding":"utf-8","bytes":6,"truncated":false,"content":"report"}'
        ),
        b'{"object":"session.environment.filesystem.unknown"}',
        b'{"object":"session.environment.filesystem.file_content","content":',
    ],
)
@pytest.mark.parametrize("headers", [{}, {"Content-Type": "application/octet-stream"}])
async def test_workspace_file_preserves_raw_bridge_resource_bytes(body, headers):
    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, content=body, headers=headers)
        ),
    )
    assert await client.get_workspace_file("session", "report.txt") == body


@pytest.mark.asyncio
async def test_injected_http_client_preserves_omnigent_timeout_contract() -> None:
    """An injected client must not replace Omnigent's transport timeouts."""

    observed_timeouts: dict[str, dict[str, float | None]] = {}
    observed_event_timeouts: dict[str, dict[str, float | None]] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        timeout = dict(request.extensions["timeout"])
        if request.url.path.endswith("/events"):
            payload = json.loads(request.content)
            observed_event_timeouts[str(payload["type"])] = timeout
        else:
            observed_timeouts[request.url.path] = timeout
        if request.url.path.endswith("/stream"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b"data: [DONE]\n\n",
            )
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as injected_client:
        client = OmnigentHttpClient(
            base_url="https://omnigent.test",
            timeout_seconds=47.0,
            event_timeout_seconds=131.0,
            stream_timeout_seconds=None,
            client=injected_client,
        )

        assert await client.get_session("sess_1") == {"ok": True}
        assert await client.post_event("sess_1", {"type": "message"}) == {"ok": True}
        assert await client.interrupt("sess_1") == {"ok": True}
        assert await client.stop_session("sess_1") == {"ok": True}
        assert [event async for event in client.stream_events("sess_1")] == []

    ordinary_timeout = observed_timeouts["/v1/sessions/sess_1"]
    assert ordinary_timeout == {
        "connect": 47.0,
        "read": 47.0,
        "write": 47.0,
        "pool": 47.0,
    }
    assert observed_event_timeouts["message"] == {
        "connect": 131.0,
        "read": 131.0,
        "write": 131.0,
        "pool": 131.0,
    }
    assert observed_event_timeouts["interrupt"] == ordinary_timeout
    assert observed_event_timeouts["stop_session"] == ordinary_timeout
    stream_timeout = observed_timeouts["/v1/sessions/sess_1/stream"]
    assert stream_timeout == {
        "connect": 47.0,
        "read": None,
        "write": 47.0,
        "pool": 47.0,
    }


@pytest.mark.asyncio
async def test_omnigent_client_names_empty_transport_timeout() -> None:
    """httpx timeout strings may be empty, but diagnostics must identify them."""

    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("", request=request)

    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(
        OmnigentClientError,
        match="Omnigent transport error: ReadTimeout",
    ):
        await client.post_event("sess_1", {"type": "message"})


@pytest.mark.asyncio
async def test_omnigent_client_follows_agent_catalog_cursor() -> None:
    requested_after: list[str | None] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        after = request.url.params.get("after")
        requested_after.append(after)
        if after is None:
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [{"id": "ag_1", "name": "first"}],
                    "last_id": "ag_1",
                    "has_more": True,
                },
            )
        assert after == "ag_1"
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": [{"id": "ag_2", "name": "codex-native-ui"}],
                "last_id": "ag_2",
                "has_more": False,
            },
        )

    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(handler),
    )

    assert [agent["id"] for agent in await client.list_agents()] == ["ag_1", "ag_2"]
    assert requested_after == [None, "ag_1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation,args",
    [
        ("get_session", ("sess_1",)),
        ("get_workspace_file", ("sess_1", "report.txt")),
        ("get_workspace_diff", ("sess_1", "report.txt")),
        ("get_session_file_content", ("sess_1", "file_1")),
    ],
)
async def test_omnigent_client_structures_and_redacts_non_2xx_diagnostics(
    operation, args
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer secret-token"
        return httpx.Response(
            503,
            json={
                "error": "bad",
                "apiKey": "secret-token",
                "authorization": "Bearer secret-token",
            },
        )

    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        api_token="secret-token",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(OmnigentClientError) as exc:
        await getattr(client, operation)(*args)

    diagnostics = exc.value.diagnostics()
    assert diagnostics["statusCode"] == 503
    assert diagnostics["failureClass"] == "integration_error"
    assert "secret-token" not in str(diagnostics)
    assert diagnostics["responseBody"]["apiKey"] == "[REDACTED]"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "expected_failure_class"),
    [
        (400, "user_error"),
        (404, "user_error"),
        (401, "integration_error"),
        (403, "integration_error"),
        (429, "integration_error"),
        (503, "integration_error"),
    ],
)
async def test_omnigent_client_maps_http_failures_to_canonical_classes(
    status_code: int,
    expected_failure_class: str,
) -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": "bad target"})

    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(OmnigentClientError) as exc:
        await client.create_session({"agent_id": "ag_1"})

    assert exc.value.failure_class == expected_failure_class


def test_parse_sse_line_redacts_payload_and_rejects_malformed_frames() -> None:
    assert parse_sse_line("event: response.created") is None

    parsed = parse_sse_line('data: {"type":"message","token":"sensitive-value"}')
    assert parsed == {"type": "message", "token": "[REDACTED]"}

    with pytest.raises(OmnigentClientError, match="Malformed Omnigent SSE frame"):
        parse_sse_line("data: not-json")


@pytest.mark.asyncio
async def test_codex_startup_event_reaches_journal_without_corrupting_type() -> None:
    wire = (
        'data: {"type":"session.codex_approval_mode","approval_mode":"never",'
        '"credential_path":"/home/app/.codex/auth.json"}\n\n'
        'data: {"type":"response.completed"}\n\n'
    )

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=wire)

    client = OmnigentHttpClient(
        base_url="https://omnigent.test", transport=httpx.MockTransport(handler)
    )
    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="codex-startup",
        idempotencyKey="codex-startup",
    )
    journal = []
    received = []
    async with aclosing(client.stream_events("sess-startup")) as events:
        async for payload in events:
            received.append(payload)
            journal.append(
                build_omnigent_bridge_event(
                    payload=payload,
                    sequence=len(journal) + 1,
                    request=request,
                    omnigent_session_id="sess-startup",
                ).event
            )

    assert [event["type"] for event in journal] == [
        "session.codex_approval_mode",
        "response.completed",
    ]
    assert [event["normalizedStatus"] for event in journal] == ["running", "completed"]
    assert received[0]["approval_mode"] == "never"
    assert "/home/app/.codex/auth.json" not in json.dumps(received)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "error_type", "message"),
    [
        (
            '{"type":"session.future_terminal","status":"completed"}',
            OmnigentContractError,
            "Unsupported Omnigent event type",
        ),
        (
            '{"type":"response.delta","status":"future_status"}',
            OmnigentContractError,
            "Unsupported Omnigent status",
        ),
        (
            '{"type":"response.delta","status":""}',
            OmnigentContractError,
            "Unsupported Omnigent status",
        ),
    ],
    ids=[
        "unknown-event",
        "unknown-status",
        "blank-status",
    ],
)
async def test_stream_to_journal_rejects_critical_drift(
    payload: str, error_type: type[Exception], message: str
) -> None:
    """#3954: a transport replacement must not skip drift and report success.

    Exercise the public streaming client through the production normalizer,
    with only the HTTP peer replaced. A later valid completion must never hide
    the invalid frame, including when frames arrive across byte chunks.

    Scope: this covers contract drift that the production Temporal handoff
    propagates. ``omnigent_read_event_batch_activity`` normalizes collected
    events with ``normalize_omnigent_observation`` outside its bounded
    stream-read ``try`` block, so ``OmnigentContractError`` from unknown
    event types/statuses fails the activity instead of degrading. Transport
    parse failures (malformed JSON, non-object frames) instead raise
    ``OmnigentClientError`` from ``stream_events()`` inside
    ``collect_bounded_batch()`` and are degraded to ``readStatus="unavailable"``
    while the authoritative snapshot remains terminal authority (see
    ``_observe_after_wait``, which gates only on the snapshot status). Those
    two cases are covered at the client contract level by
    ``test_parse_sse_line_redacts_payload_and_rejects_malformed_frames`` and
    are intentionally not part of this drift set.
    """

    wire = (
        f"event: session.update\ndata: {payload}\n\n"
        'event: response.completed\ndata: {"type":"response.completed"}\n\n'
    ).encode()

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for offset in range(0, len(wire), 7):
                yield wire[offset : offset + 7]

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/v1/sessions/sess-audit/stream"
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=Stream()
        )

    client = OmnigentHttpClient(
        base_url="https://omnigent.test", transport=httpx.MockTransport(handler)
    )
    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="audit-3954",
        idempotencyKey="audit-3954",
    )
    normalized = []
    with pytest.raises(error_type, match=message):
        async with aclosing(client.stream_events("sess-audit")) as events:
            async for event in events:
                normalized.append(
                    build_omnigent_bridge_event(
                        payload=event,
                        sequence=len(normalized) + 1,
                        request=request,
                        omnigent_session_id="sess-audit",
                    )
                )

    assert normalized == []


@pytest.mark.asyncio
async def test_omnigent_client_does_not_leak_moonmind_auth_headers_upstream() -> None:
    """§16 rule 7: proxy mode must not forward MoonMind internal auth headers."""

    captured: dict[str, str] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.update(request.headers)
        return httpx.Response(200, json={"ok": True})

    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        api_token="server-token",
        transport=httpx.MockTransport(handler),
        forward_headers={
            "Authorization": "Bearer moonmind-user-token",
            "Cookie": "session=abc",
            "X-MoonMind-Auth": "internal",
            "X-Trace-Id": "trace-1",
        },
    )

    await client.create_session({"agent_id": "ag_1"})

    assert "moonmind-user-token" not in captured.get("authorization", "")
    assert captured["authorization"] == "Bearer server-token"
    assert "cookie" not in captured
    assert "x-moonmind-auth" not in captured
    assert "x-trace-id" not in captured


@pytest.mark.asyncio
async def test_omnigent_client_forwards_explicitly_allowlisted_headers() -> None:
    captured: dict[str, str] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.update(request.headers)
        return httpx.Response(200, json={"ok": True})

    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(handler),
        forward_headers={"X-MoonMind-Trace": "trace-1", "Cookie": "session=abc"},
        upstream_header_allowlist=["x-moonmind-trace"],
    )

    await client.create_session({"agent_id": "ag_1"})

    assert captured["x-moonmind-trace"] == "trace-1"
    assert "cookie" not in captured


def test_pool_limits_are_bounded_and_overridable(monkeypatch) -> None:
    limits = default_omnigent_pool_limits()
    assert 10 <= limits.max_connections <= 500
    assert 1 <= limits.max_keepalive_connections <= 100

    monkeypatch.setenv("MOONMIND_OMNIGENT_HTTP_MAX_CONNECTIONS", "10000")
    capped = default_omnigent_pool_limits()
    assert capped.max_connections <= 500


@pytest.mark.asyncio
async def test_shared_pool_reused_and_closed() -> None:
    await aclose_shared_pool_client()
    assert shared_pool_client() is None
    first = await init_shared_pool_client()
    assert shared_pool_client() is first
    assert (await init_shared_pool_client()) is first
    await aclose_shared_pool_client()
    assert shared_pool_client() is None


@pytest.mark.asyncio
async def test_pool_exhaustion_returns_actionable_failure() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.PoolTimeout("pool exhausted")

    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(OmnigentClientError, match="pool exhausted"):
        await client.list_agents()


def _refusing_then_serving(refusals: int, *, served: list[str]):
    """Replay an Omnigent restart: connections are refused, then served."""

    attempts = {"value": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        attempts["value"] += 1
        if attempts["value"] <= refusals:
            raise httpx.ConnectError("All connection attempts failed", request=request)
        served.append(request.url.path)
        if request.url.path.endswith("/stream"):
            return httpx.Response(
                200,
                content=b'data: {"type": "session.heartbeat"}\n\n',
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(200, json={"id": "sess_1", "status": "idle"})

    return handler, attempts


@pytest.mark.asyncio
async def test_connect_outage_grace_waits_for_restarting_server(monkeypatch) -> None:
    """resolver:pr:4554 reattached while Omnigent was restarting after a Docker
    engine restart. Refused connections never reached the server, so the
    execution client waits out the bounded outage instead of failing."""

    monkeypatch.setattr(
        "moonmind.workflows.adapters.omnigent_client._CONNECT_OUTAGE_RETRY_INTERVAL_SECONDS",
        0.0,
    )
    served: list[str] = []
    handler, attempts = _refusing_then_serving(3, served=served)
    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(handler),
        connect_outage_grace_seconds=30.0,
    )

    assert (await client.get_session("sess_1"))["status"] == "idle"
    assert attempts["value"] == 4
    assert served == ["/v1/sessions/sess_1"]


@pytest.mark.asyncio
async def test_connect_outage_grace_reopens_refused_stream(monkeypatch) -> None:
    monkeypatch.setattr(
        "moonmind.workflows.adapters.omnigent_client._CONNECT_OUTAGE_RETRY_INTERVAL_SECONDS",
        0.0,
    )
    served: list[str] = []
    handler, _attempts = _refusing_then_serving(2, served=served)
    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(handler),
        connect_outage_grace_seconds=30.0,
    )

    events = [event async for event in client.stream_events("sess_1")]

    assert events == [{"type": "session.heartbeat"}]
    assert served == ["/v1/sessions/sess_1/stream"]


@pytest.mark.asyncio
async def test_connect_outage_grace_is_one_bounded_window_per_client(
    monkeypatch,
) -> None:
    """A server that stays down fails after one window; later calls on the same
    client fail at once instead of spending another window each."""

    monkeypatch.setattr(
        "moonmind.workflows.adapters.omnigent_client._CONNECT_OUTAGE_RETRY_INTERVAL_SECONDS",
        0.01,
    )
    attempts = {"value": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        attempts["value"] += 1
        raise httpx.ConnectError("All connection attempts failed", request=request)

    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(handler),
        connect_outage_grace_seconds=0.05,
    )

    with pytest.raises(OmnigentClientError, match="All connection attempts failed"):
        await client.get_session("sess_1")
    first_window_attempts = attempts["value"]
    assert first_window_attempts > 1

    with pytest.raises(OmnigentClientError, match="All connection attempts failed"):
        await client.list_agents()
    assert attempts["value"] == first_window_attempts + 1


@pytest.mark.asyncio
async def test_connect_failures_fail_fast_without_outage_grace() -> None:
    """Interactive and health callers keep immediate failure by default."""

    served: list[str] = []
    handler, attempts = _refusing_then_serving(1, served=served)
    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(OmnigentClientError, match="All connection attempts failed"):
        await client.get_session("sess_1")
    assert attempts["value"] == 1


@pytest.mark.asyncio
async def test_connect_outage_grace_never_retries_after_the_server_answered(
    monkeypatch,
) -> None:
    """A read failure may follow a delivered request, so it is not replayed."""

    monkeypatch.setattr(
        "moonmind.workflows.adapters.omnigent_client._CONNECT_OUTAGE_RETRY_INTERVAL_SECONDS",
        0.0,
    )
    attempts = {"value": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        attempts["value"] += 1
        raise httpx.ReadError("connection reset", request=request)

    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(handler),
        connect_outage_grace_seconds=30.0,
    )

    with pytest.raises(OmnigentClientError, match="connection reset"):
        await client.post_event("sess_1", {"type": "message"})
    assert attempts["value"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("resource", [False, True])
async def test_read_only_observation_recovers_a_broken_read(monkeypatch, resource):
    monkeypatch.setattr(
        "moonmind.workflows.adapters.omnigent_client._CONNECT_OUTAGE_RETRY_INTERVAL_SECONDS",
        0.0,
    )
    attempts = []

    def handler(request):
        attempts.append((request.method, request.url.path))
        if len(attempts) == 1:
            raise httpx.ReadError("controlled observation disconnect", request=request)
        return httpx.Response(
            200,
            json={"id": "sess_1", "status": "idle"},
            headers={"Content-Disposition": 'attachment; filename="result.json"'}
            if resource
            else {},
        )

    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(handler),
        connect_outage_grace_seconds=30.0,
    )
    if resource:
        assert json.loads(await client.get_workspace_file("sess_1", "result.json"))[
            "status"
        ] == "idle"
    else:
        assert (await client.get_session("sess_1"))["status"] == "idle"
    assert len(attempts) == 2
    assert attempts[0] == attempts[1]
    assert attempts[0][0] == "GET"


@pytest.mark.asyncio
async def test_read_only_observation_does_not_extend_the_outage_budget(monkeypatch):
    monkeypatch.setattr(
        "moonmind.workflows.adapters.omnigent_client._CONNECT_OUTAGE_RETRY_INTERVAL_SECONDS",
        0.01,
    )
    attempts = []

    def handler(request):
        attempts.append(request.url.path)
        raise httpx.ReadError("persistent disconnect", request=request)

    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(handler),
        connect_outage_grace_seconds=0.025,
    )
    with pytest.raises(OmnigentClientError, match="persistent disconnect"):
        await client.get_session("sess_1")
    assert len(attempts) > 1
    count = len(attempts)
    with pytest.raises(OmnigentClientError, match="persistent disconnect"):
        await client.get_session("sess_1")
    assert len(attempts) == count + 1


class _SseWireStream(httpx.AsyncByteStream):
    def __init__(self, body: bytes, *, fragment_bytes: int | None) -> None:
        self.body = body
        self.fragment_bytes = fragment_bytes
        self.bytes_delivered = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        size = self.fragment_bytes or len(self.body)
        for start in range(0, len(self.body), size):
            chunk = self.body[start : start + size]
            self.bytes_delivered += len(chunk)
            yield chunk


@pytest.mark.asyncio
@pytest.mark.parametrize("fragment_bytes", [4093, None])
@pytest.mark.parametrize(
    ("character", "ensure_ascii"),
    [
        ("x", True),
        ("\x00", True),
        ("é", True),
        ("😀", True),
        ("é", False),
        ("😀", False),
    ],
)
async def test_stream_accepts_bounded_omnigent_tool_output_wire_contract(
    fragment_bytes: int | None, character: str, ensure_ascii: bool
) -> None:
    # Omnigent's mirrored tool output allows 1 MiB of UTF-8 plus a truncation
    # notice. JSON escapes an ASCII control byte to six wire bytes.
    output = character * (1024 * 1024 // len(character.encode("utf-8"))) + (
        "\n\n[output truncated by omnigent: 1000 of 1049576 bytes omitted]"
    )
    event = {
        "type": "response.output_item.done",
        "item": {
            "type": "function_call_output",
            "id": "item-large-output",
            "call_id": "call-large-output",
            "status": "completed",
            "output": output,
        },
    }
    body = (
        "event: response.output_item.done\ndata: "
        + json.dumps(event, ensure_ascii=ensure_ascii)
        + "\n\n"
    ).encode()
    wire = _SseWireStream(body, fragment_bytes=fragment_bytes)

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sessions/sess-large/stream"
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=wire
        )

    client = OmnigentHttpClient(
        base_url="https://omnigent.test", transport=httpx.MockTransport(handler)
    )
    events = [item async for item in client.stream_events("sess-large")]
    assert events == [event]
    assert wire.bytes_delivered == len(body)


@pytest.mark.asyncio
async def test_stream_parses_coalesced_valid_frames_with_bounded_reads() -> None:
    event = {"type": "response.output_text.delta", "delta": "x" * 100_000}
    frame = ("data: " + json.dumps(event) + "\n\n").encode()
    # Network chunks are independent of SSE boundaries. This one contains 80
    # valid small lines and exceeds the finite per-line wire budget in total.
    wire = _SseWireStream(frame * 80, fragment_bytes=None)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=wire
        )

    client = OmnigentHttpClient(
        base_url="https://omnigent.test", transport=httpx.MockTransport(handler)
    )
    events = [item async for item in client.stream_events("sess-coalesced")]
    assert events == [event] * 80


@pytest.mark.asyncio
async def test_stream_delivers_small_frame_before_next_network_chunk() -> None:
    release_next_chunk = asyncio.Event()
    first_event = {"type": "session.heartbeat"}

    class LiveStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield ("data: " + json.dumps(first_event) + "\n\n").encode()
            await release_next_chunk.wait()
            yield b'data: {"type":"session.heartbeat"}\n\n'

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=LiveStream()
        )

    client = OmnigentHttpClient(
        base_url="https://omnigent.test", transport=httpx.MockTransport(handler)
    )
    async with aclosing(client.stream_events("sess-live")) as events:
        try:
            # A live stream need not produce another byte for many seconds.
            # Deliver its complete status/progress frame without waiting for
            # a transport buffer threshold or EOF.
            assert await asyncio.wait_for(anext(events), timeout=1) == first_event
            assert not release_next_chunk.is_set()
        finally:
            release_next_chunk.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminated", [False, True])
async def test_stream_rejects_genuinely_oversized_wire_lines(terminated: bool) -> None:
    body = b"data: " + b"x" * (8 * 1024 * 1024)
    if terminated:
        body += b"\n\n"
    wire = _SseWireStream(body, fragment_bytes=64 * 1024)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=wire
        )

    client = OmnigentHttpClient(
        base_url="https://omnigent.test", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(OmnigentClientError, match="exceeds bounded"):
        _ = [item async for item in client.stream_events("sess-overflow")]
    assert wire.bytes_delivered < len(body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [b'data: {"type":', b'data: {\ndata: "type": "session.heartbeat"}\n\n'],
)
async def test_stream_rejects_truncated_or_split_json_frames(body: bytes) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_SseWireStream(body, fragment_bytes=3),
        )

    client = OmnigentHttpClient(
        base_url="https://omnigent.test", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(OmnigentClientError, match="Malformed Omnigent SSE frame"):
        _ = [item async for item in client.stream_events("sess-malformed")]


@pytest.mark.asyncio
@pytest.mark.parametrize("envelope", ["data", "harnesses"])
@pytest.mark.parametrize(
    "auth", ["omnigent-credential", "own-auth", "session-scoped-config"]
)
async def test_harness_catalog_preserves_only_public_auth_enum(envelope, auth):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={envelope: [{"id": "example", "capabilities": {"auth": auth}}]},
        )

    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(handler),
    )
    assert await client.list_harnesses() == [
        {"id": "example", "capabilities": {"auth": auth}}
    ]


@pytest.mark.asyncio
async def test_workspace_diff_does_not_promote_stock_comparison_to_patch():
    payload = {
        "object": "session.environment.filesystem.file_diff",
        "path": "report.txt",
        "before": "old\n",
        "after": "new\n",
    }
    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload)),
    )
    with pytest.raises(OmnigentClientError, match="comparison"):
        await client.get_workspace_diff("session", "report.txt")


@pytest.mark.asyncio
async def test_workspace_file_rejects_malformed_reserved_envelope_json():
    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                content=b'{"object":"session.environment.filesystem.file_content","content":',
                headers={"Content-Type": "application/json"},
            )
        ),
    )
    with pytest.raises(OmnigentClientError, match="workspace file"):
        await client.get_workspace_file("session", "report.txt")


@pytest.mark.asyncio
async def test_workspace_diff_rejects_malformed_reserved_comparison():
    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                content=b'{"object":"session.environment.filesystem.file_diff","before":',
                headers={"Content-Type": "application/json"},
            )
        ),
    )
    with pytest.raises(OmnigentClientError, match="comparison"):
        await client.get_workspace_diff("session", "report.txt")


@pytest.mark.asyncio
@pytest.mark.parametrize("client_mode", ["transport", "injected", "shared"])
@pytest.mark.parametrize(
    "filename,body",
    [
        ("report.txt", b"complete report line\n" * 2500),
        ("report.bin", b"\x00\xff\x80binary\n"),
        (
            "report.json",
            (
                b'{"object":"session.environment.filesystem.file_content",'
                b'"path":"report.json","encoding":"utf-8","bytes":6,'
                b'"truncated":false,"content":"report"}'
            ),
        ),
    ],
    ids=["long-text", "binary", "envelope-json"],
)
async def test_workspace_file_downloads_complete_attachment(
    tmp_path, monkeypatch, client_mode, filename, body
):
    # New stock routes forward the runner attachment's disposition and MIME.
    # Older stock routes below instead answer capped JSON for the same query.
    target = tmp_path / filename
    target.write_bytes(body)
    app = FastAPI()
    downloads = []

    @app.get(
        "/v1/sessions/session/resources/environments/default/filesystem/{path:path}"
    )
    async def read_file(path: str, download: bool = False):
        assert path == filename
        downloads.append(download)
        if download:
            return FileResponse(target, filename=filename)
        return {
            "object": "session.environment.filesystem.file_content",
            "path": path,
            "encoding": "utf-8",
            "bytes": 7,
            "truncated": True,
            "content": "preview",
        }

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport) as http_client:
        if client_mode == "shared":
            monkeypatch.setattr(
                "moonmind.workflows.adapters.omnigent_client.shared_pool_client",
                lambda: http_client,
            )
        client = OmnigentHttpClient(
            base_url="https://omnigent.test",
            transport=transport if client_mode == "transport" else None,
            client=http_client if client_mode == "injected" else None,
        )
        assert await client.get_workspace_file("session", filename) == body
    assert downloads == [True]


@pytest.mark.asyncio
async def test_workspace_file_refuses_old_stock_capped_preview():
    # Pinned server/runner and host WorkspaceReader cap reads at 2,000 lines;
    # the server ignores download=true instead of providing an attachment.
    body = b"complete report line\n" * 2500
    preview = b"".join(body.splitlines(keepends=True)[:2000])
    assert len(preview) < len(body) < 10 * 1024 * 1024
    queries = []

    def handler(request):
        queries.append(request.url.query)
        return httpx.Response(
            200,
            json={
                "object": "session.environment.filesystem.file_content",
                "path": "report.txt",
                "encoding": "utf-8",
                "bytes": len(preview),
                "truncated": True,
                "content": preview.decode(),
            },
        )

    client = OmnigentHttpClient(
        base_url="https://omnigent.test", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(OmnigentClientError, match="truncated"):
        await client.get_workspace_file("session", "report.txt")
    assert queries == [b"download=true"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [b"[]", b'{"unexpected":"synthetic-secret"}', b'{"content":'],
)
async def test_workspace_file_rejects_invalid_json_protocol_response(body):
    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                content=body,
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
        ),
    )
    with pytest.raises(OmnigentClientError, match="workspace file") as caught:
        await client.get_workspace_file("session", "report.txt")
    assert "synthetic-secret" not in str(caught.value.diagnostics())


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type", [None, "text/x-diff"])
async def test_workspace_diff_preserves_legacy_bytes_without_body_sniffing(
    content_type,
):
    body = b'{"object":"session.environment.filesystem.file_diff","before":'
    headers = {"Content-Type": content_type} if content_type else {}
    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, content=body, headers=headers)
        ),
    )
    assert await client.get_workspace_diff("session", "report.txt") == body


@pytest.mark.asyncio
async def test_workspace_download_retry_preserves_response_metadata(monkeypatch):
    monkeypatch.setattr(
        "moonmind.workflows.adapters.omnigent_client._CONNECT_OUTAGE_RETRY_INTERVAL_SECONDS",
        0.0,
    )
    body = b'{"object":"session.environment.filesystem.unknown","token":"file-data"}'
    calls = []

    def handler(request):
        calls.append(request.url.query)
        if len(calls) == 1:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(
            200,
            content=body,
            headers={
                "Content-Type": "application/json",
                "Content-Disposition": 'attachment; filename="report.json"',
            },
        )

    client = OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(handler),
        connect_outage_grace_seconds=30.0,
    )
    assert await client.get_workspace_file("session", "report.json") == body
    assert calls == [b"download=true", b"download=true"]


@pytest.mark.asyncio
async def test_deletion_evidence_reads_ask_for_more_than_the_server_default() -> None:
    """Stock listings stop at 20 entries unless the caller asks for more."""
    requests: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.url.path, dict(request.url.params)))
        return httpx.Response(200, json={"data": [], "has_more": False})

    client = OmnigentHttpClient(
        base_url="https://omnigent.test", transport=httpx.MockTransport(handler)
    )
    await client.list_workspace_files("sess_1", limit=100)
    await client.list_session_files("sess_1", limit=100)
    await client.list_workspace_files("sess_1", limit=100, after="docs/a b.md")
    await client.list_session_files("sess_1", limit=100, after="file-9")
    await client.list_session_child_sessions("sess_1", limit=1000, descendants=True)
    await client.list_sessions(kind="sub_agent")
    await client.list_session_items("sess_1")
    await client.list_session_items("sess_1", after="item-9")

    session = "/v1/sessions/sess_1"
    assert requests == [
        (f"{session}/resources/environments/default/filesystem", {"limit": "100"}),
        (f"{session}/resources/files", {"limit": "100"}),
        (
            f"{session}/resources/environments/default/filesystem",
            {"limit": "100", "after": "docs/a b.md"},
        ),
        (f"{session}/resources/files", {"limit": "100", "after": "file-9"}),
        (f"{session}/child_sessions", {"limit": "1000", "descendants": "true"}),
        (
            "/v1/sessions",
            {"limit": "1000", "kind": "sub_agent", "include_archived": "true"},
        ),
        (f"{session}/items", {"limit": "1000", "order": "desc"}),
        (f"{session}/items", {"limit": "1000", "order": "desc", "after": "item-9"}),
    ]


@pytest.mark.asyncio
async def test_session_read_sends_only_the_options_its_caller_chose() -> None:
    reads: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sessions/sess_1"
        reads.append(dict(request.url.params))
        return httpx.Response(200, json={"id": "sess_1"})

    client = OmnigentHttpClient(
        base_url="https://omnigent.test", transport=httpx.MockTransport(handler)
    )
    await client.get_session("sess_1")
    await client.get_session("sess_1", include_usage=False)
    await client.get_session(
        "sess_1",
        include_items=True,
        include_liveness=False,
        include_usage=True,
        refresh_state=True,
    )

    assert reads == [
        {},
        {"include_usage": "false"},
        {
            "include_items": "true",
            "include_liveness": "false",
            "include_usage": "true",
            "refresh_state": "true",
        },
    ]


@pytest.mark.asyncio
async def test_journal_and_server_info_reads_send_only_what_the_caller_gives() -> None:
    """Newer Omnigent servers page a session's task journal by entry cursor."""

    requests: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode().partition("?")[0]
        requests.append((path, dict(request.url.params)))
        if path == "/v1/info":
            return httpx.Response(200, json={"session_journal": True})
        return httpx.Response(
            200, json={"object": "list", "data": [], "has_more": False}
        )

    client = OmnigentHttpClient(
        base_url="https://omnigent.test", transport=httpx.MockTransport(handler)
    )

    assert await client.get_server_info() == {"session_journal": True}
    await client.list_session_journal("conv/1", limit=100)
    await client.list_session_journal(
        "conv/1", limit=2, order="asc", after="a" * 32, kind="status", step="patch"
    )

    assert requests == [
        ("/v1/info", {}),
        ("/v1/sessions/conv%2F1/journal", {"limit": "100"}),
        (
            "/v1/sessions/conv%2F1/journal",
            {
                "limit": "2",
                "order": "asc",
                "after": "a" * 32,
                "kind": "status",
                "step": "patch",
            },
        ),
    ]


@pytest.mark.asyncio
async def test_agent_cost_and_context_reads_send_only_what_the_caller_gives() -> None:
    """Newer Omnigent servers report agent costs and a context breakdown."""

    requests: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(
            (request.url.raw_path.decode().partition("?")[0], dict(request.url.params))
        )
        return httpx.Response(200, json={"object": "list", "data": []})

    client = OmnigentHttpClient(
        base_url="https://omnigent.test", transport=httpx.MockTransport(handler)
    )

    await client.list_session_agent_costs("conv/1", limit=1000)
    await client.list_session_agent_costs("conv/1", limit=2, after="conv_b")
    await client.get_session_context_breakdown("conv/1")

    assert requests == [
        ("/v1/sessions/conv%2F1/agent_costs", {"limit": "1000"}),
        ("/v1/sessions/conv%2F1/agent_costs", {"limit": "2", "after": "conv_b"}),
        ("/v1/sessions/conv%2F1/context-breakdown", {}),
    ]
