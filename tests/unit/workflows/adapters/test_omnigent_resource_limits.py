"""Omnigent resource responses are bounded while they are read.

Source issue: MoonLadderStudios/MoonMind#5734.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import tracemalloc
import zlib
from itertools import repeat

import httpx
import pytest

from moonmind.workflows.adapters import omnigent_client
from moonmind.workflows.adapters.omnigent_client import (
    OmnigentClientError,
    OmnigentHttpClient,
    OmnigentPatchUnsupportedError,
    OmnigentResourceTooLargeError,
)
from tests.helpers.omnigent_files import CHUNK, WireBody

pytestmark = pytest.mark.asyncio

LIMIT = 1024 * 1024
HUGE = 64 * LIMIT
ATTACHMENT = {"Content-Disposition": 'attachment; filename="report"'}
JSON = {"Content-Type": "application/json"}
CONTENT_READERS = [
    "get_workspace_file",
    "get_workspace_diff",
    "get_session_file_content",
]
LISTINGS = ["list_changed_files", "list_workspace_files", "list_session_files"]


def _client(answer, **options) -> OmnigentHttpClient:
    return OmnigentHttpClient(
        base_url="https://omnigent.test",
        transport=httpx.MockTransport(answer),
        **options,
    )


async def _read(client: OmnigentHttpClient, reader: str, **options):
    target = ("session",) if reader in LISTINGS else ("session", "report")
    return await getattr(client, reader)(*target, **options)


def _huge_body() -> WireBody:
    """Return a body that is never held in memory as a whole."""

    return WireBody(repeat(b"x" * CHUNK, HUGE // CHUNK))


def _gzip(*parts: bytes) -> bytes:
    packer = zlib.compressobj(wbits=zlib.MAX_WBITS | 16)
    return b"".join([*map(packer.compress, parts), packer.flush()])


def _envelope(body: bytes, **changes) -> bytes:
    return json.dumps(
        {
            "object": "session.environment.filesystem.file_content",
            "path": "report",
            "encoding": "base64",
            "bytes": len(body),
            "truncated": False,
            "content": base64.b64encode(body).decode(),
            **changes,
        }
    ).encode()


async def _refused(reader: str, body: WireBody, headers: dict[str, str]) -> int:
    """Check that a read is refused and closed; return its peak extra memory."""

    client = _client(lambda _: httpx.Response(200, stream=body, headers=headers))
    tracemalloc.start()
    try:
        with pytest.raises(OmnigentResourceTooLargeError) as refused:
            await _read(client, reader, max_bytes=LIMIT)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert refused.value.failure_class == "integration_error"
    assert body.closed
    return peak


@pytest.mark.parametrize("reader", [*CONTENT_READERS, *LISTINGS])
@pytest.mark.parametrize(
    ("length", "taken"),
    [(str(HUGE), 0), (None, LIMIT + CHUNK), ("10", LIMIT + CHUNK)],
    ids=["truthful", "missing", "understated"],
)
async def test_oversized_response_is_abandoned_at_the_limit(
    reader, length, taken
) -> None:
    body = _huge_body()
    headers = {"Content-Length": length} if length else {}

    peak = await _refused(reader, body, ATTACHMENT | headers)

    assert body.sent <= taken
    assert peak < 3 * LIMIT


@pytest.mark.parametrize("reader", [*CONTENT_READERS, *LISTINGS])
async def test_compressed_response_is_measured_by_its_decoded_size(reader) -> None:
    # One network chunk of this body holds all 64 MiB.
    packed = _gzip(*repeat(b"\0" * CHUNK, HUGE // CHUNK))
    assert len(packed) < 2 * CHUNK
    headers = {"Content-Encoding": "gzip", "Content-Length": str(len(packed))}

    peak = await _refused(reader, WireBody([packed]), ATTACHMENT | headers)

    assert peak < 3 * LIMIT


@pytest.mark.parametrize("truncated", [False, True])
async def test_oversized_preview_is_abandoned_before_it_is_parsed(truncated) -> None:
    text = b'{"object":"session.environment.filesystem.file_content","truncated":'
    start = text + json.dumps(truncated).encode() + b',"content":"'
    body = WireBody(iter([start, *repeat(b"x" * CHUNK, HUGE // CHUNK)]))

    peak = await _refused("get_workspace_file", body, JSON)

    assert body.sent <= 6 * LIMIT + 2 * CHUNK
    assert peak < 16 * LIMIT


async def test_preview_content_has_the_same_limit_as_a_download() -> None:
    # The envelope itself fits, so only its decoded content can be refused.
    body = WireBody.of(_envelope(os.urandom(LIMIT + 1)))

    await _refused("get_workspace_file", body, JSON)


async def test_reader_can_stop_a_read_and_still_learn_why_it_failed() -> None:
    def refuse(_received: int) -> None:
        raise OmnigentResourceTooLargeError(LIMIT)

    bodies = {200: _huge_body(), 503: _huge_body()}
    for status, error in ((200, "read limit"), (503, "HTTP 503")):
        body = bodies[status]
        answer = httpx.Response(status, stream=body, headers=ATTACHMENT)
        with pytest.raises(OmnigentClientError, match=error):
            await _read(_client(lambda _: answer), "get_workspace_file", on_read=refuse)
        assert (body.sent, body.closed) == (CHUNK, True)


@pytest.mark.parametrize("size", [0, LIMIT - 1, LIMIT])
@pytest.mark.parametrize("form", ["plain", "gzip", "deflate", "json", "preview"])
async def test_content_within_the_limit_keeps_its_exact_bytes(size, form) -> None:
    content, headers = os.urandom(size), ATTACHMENT
    wire = content
    if form == "gzip":
        wire, headers = _gzip(content), ATTACHMENT | {"Content-Encoding": "gzip"}
    elif form == "deflate":
        wire = zlib.compress(content)
        headers = ATTACHMENT | {"Content-Encoding": "deflate"}
    elif form == "json":
        headers = ATTACHMENT | JSON
    elif form == "preview":
        wire, headers = _envelope(content), JSON
    body = WireBody.of(wire)
    client = _client(lambda _: httpx.Response(200, stream=body, headers=headers))

    assert await _read(client, "get_workspace_file", max_bytes=LIMIT) == content
    assert body.closed


@pytest.mark.parametrize(("char", "growth"), [("\n", 2), ("\x01", 6)])
async def test_escaped_text_preview_up_to_the_limit_is_accepted(char, growth) -> None:
    content = char.encode() * LIMIT
    body = WireBody.of(_envelope(content, encoding="utf-8", content=content.decode()))
    assert len(json.dumps(content.decode())) > growth * LIMIT
    client = _client(lambda _: httpx.Response(200, stream=body, headers=JSON))

    assert await _read(client, "get_workspace_file", max_bytes=LIMIT) == content


@pytest.mark.parametrize(
    ("encoding", "wire"),
    [
        ("gzip", _gzip(b"complete report")[:-8]),
        ("gzip", _gzip(b"complete report") + _gzip(b"second part")),
        ("gzip", b"not compressed"),
        ("br", b"complete report"),
    ],
    ids=["cut", "two-members", "plain", "unsupported"],
)
async def test_response_that_cannot_be_decoded_whole_is_refused(encoding, wire) -> None:
    body = WireBody.of(wire)
    headers = ATTACHMENT | {"Content-Encoding": encoding}
    client = _client(lambda _: httpx.Response(200, stream=body, headers=headers))

    with pytest.raises(OmnigentClientError) as refused:
        await _read(client, "get_workspace_file")

    assert not isinstance(refused.value, OmnigentResourceTooLargeError)
    assert body.closed


async def test_resource_reads_ask_for_an_uncompressed_body() -> None:
    asked = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.headers.get_list("accept-encoding"))
        return httpx.Response(200, json={"data": []}, headers=ATTACHMENT)

    client = _client(
        answer,
        forward_headers={"accept-encoding": "gzip"},
        upstream_header_allowlist=["accept-encoding"],
    )
    for reader in [*CONTENT_READERS, *LISTINGS]:
        await _read(client, reader)

    assert asked == [["identity"]] * 6


async def test_comparison_is_refused_without_reading_it() -> None:
    body = _huge_body()
    client = _client(lambda _: httpx.Response(200, stream=body, headers=JSON))

    with pytest.raises(OmnigentPatchUnsupportedError):
        await _read(client, "get_workspace_diff")

    assert (body.sent, body.closed) == (0, True)


@pytest.mark.parametrize("reader", [*CONTENT_READERS, *LISTINGS])
async def test_oversized_error_keeps_its_status(reader) -> None:
    body = _huge_body()
    client = _client(lambda _: httpx.Response(503, stream=body))

    with pytest.raises(OmnigentClientError, match="HTTP 503") as failed:
        await _read(client, reader)

    assert failed.value.status_code == 503
    assert "read limit" in failed.value.response_body
    assert body.sent <= 2 * CHUNK
    assert body.closed


@pytest.mark.parametrize("mode", ["injected", "shared"])
async def test_pooled_clients_have_the_same_limit(monkeypatch, mode) -> None:
    bodies = [_huge_body(), WireBody.of(b"small report")]
    answers = iter(bodies)
    transport = httpx.MockTransport(
        lambda _: httpx.Response(200, stream=next(answers), headers=ATTACHMENT)
    )
    async with httpx.AsyncClient(transport=transport) as pooled:
        if mode == "shared":
            monkeypatch.setattr(omnigent_client, "shared_pool_client", lambda: pooled)
        client = OmnigentHttpClient(
            base_url="https://omnigent.test",
            client=pooled if mode == "injected" else None,
        )
        with pytest.raises(OmnigentResourceTooLargeError):
            await _read(client, "get_workspace_file", max_bytes=LIMIT)
        # The pool outlives the refused response.
        assert await _read(client, "get_workspace_file") == b"small report"

    assert bodies[0].sent <= LIMIT + CHUNK
    assert all(body.closed for body in bodies)


async def test_refused_size_is_not_retried_but_a_broken_read_is_counted(
    monkeypatch,
) -> None:
    monkeypatch.setattr(omnigent_client, "_CONNECT_OUTAGE_RETRY_INTERVAL_SECONDS", 0.0)

    def broken():
        yield b"x" * CHUNK
        raise httpx.ReadError("connection lost")

    bodies = iter([WireBody(broken()), _huge_body(), WireBody.of(b"never asked for")])
    client = _client(
        lambda _: httpx.Response(200, stream=next(bodies), headers=ATTACHMENT),
        connect_outage_grace_seconds=30.0,
    )
    received: list[int] = []

    with pytest.raises(OmnigentResourceTooLargeError):
        await _read(
            client, "get_workspace_file", max_bytes=LIMIT, on_read=received.append
        )

    assert sum(received) == CHUNK + LIMIT + CHUNK
    assert next(bodies).sent == 0


@pytest.mark.parametrize("framing", ["chunked", "short"])
async def test_limit_and_length_hold_over_a_real_connection(framing) -> None:
    written = 0
    disconnected = asyncio.Event()

    async def serve(reader, writer) -> None:
        nonlocal written
        await reader.readuntil(b"\r\n\r\n")
        head = b"HTTP/1.1 200 OK\r\nContent-Disposition: attachment\r\n"
        try:
            if framing == "short":
                writer.write(head + b"Content-Length: 100\r\n\r\npartial")
                return
            writer.write(head + b"Transfer-Encoding: chunked\r\n\r\n")
            frame = b"%x\r\n" % CHUNK + b"x" * CHUNK + b"\r\n"
            while written < 4 * HUGE:
                writer.write(frame)
                await writer.drain()
                written += CHUNK
        except ConnectionError:
            disconnected.set()
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        client = OmnigentHttpClient(
            base_url=f"http://127.0.0.1:{port}", transport=httpx.AsyncHTTPTransport()
        )
        with pytest.raises(OmnigentClientError) as refused:
            await _read(client, "get_workspace_file", max_bytes=LIMIT)
        if framing == "chunked":
            await asyncio.wait_for(disconnected.wait(), timeout=10)

    assert isinstance(refused.value, OmnigentResourceTooLargeError) is (
        framing == "chunked"
    )
    # Socket buffers hold a few MiB beyond what the client took.
    assert written < HUGE
