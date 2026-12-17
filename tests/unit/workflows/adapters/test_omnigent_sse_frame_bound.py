"""Bound entire SSE frames independently of transport and line boundaries."""

from __future__ import annotations

import json
import tracemalloc
from collections import Counter
from contextlib import aclosing

import httpx
import pytest

from moonmind.workflows.adapters import omnigent_client
from moonmind.workflows.adapters.omnigent_client import (
    OmnigentClientError,
    OmnigentHttpClient,
)


class _CountingWire(httpx.AsyncByteStream):
    def __init__(self, body: bytes, *, fragment_bytes: int | None = 4093):
        self.body = body
        self.fragment_bytes = fragment_bytes
        self.bytes_delivered = 0

    async def __aiter__(self):
        size = self.fragment_bytes or len(self.body)
        for start in range(0, len(self.body), size):
            chunk = self.body[start : start + size]
            self.bytes_delivered += len(chunk)
            yield chunk


def _client(wire: _CountingWire) -> OmnigentHttpClient:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=wire
        )

    return OmnigentHttpClient(
        base_url="https://omnigent.test", transport=httpx.MockTransport(handle)
    )


def _data_line(*, delta_bytes: int) -> tuple[dict, bytes]:
    event = {"type": "response.output_text.delta", "delta": "x" * delta_bytes}
    return event, ("data: " + json.dumps(event)).encode()


def _credential_line(delta: str) -> tuple[dict, bytes]:
    """Return an event as it should be delivered, and its unredacted wire line."""

    event = {"type": "response.output_text.delta", "delta": delta}
    wire_event = {**event, "token": "sensitive-value"}
    return {**event, "token": "[REDACTED]"}, (
        "data: " + json.dumps(wire_event)
    ).encode()


@pytest.fixture
def payload_work(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    """Count each time the client decodes, parses or redacts a data payload."""

    work: Counter[str] = Counter()
    parse_line = omnigent_client.parse_sse_line
    load_json = json.loads
    redact = omnigent_client.redact_sensitive_payload

    def counting_parse_line(line: str):
        work["decoded"] += line.startswith("data:")
        return parse_line(line)

    def counting_load_json(*args, **kwargs):
        work["parsed"] += 1
        return load_json(*args, **kwargs)

    def counting_redact(payload):
        work["redacted"] += 1
        return redact(payload)

    monkeypatch.setattr(omnigent_client, "parse_sse_line", counting_parse_line)
    monkeypatch.setattr(omnigent_client.json, "loads", counting_load_json)
    monkeypatch.setattr(omnigent_client, "redact_sensitive_payload", counting_redact)
    return work


_EVENT, _LINE = _credential_line("one")
_NEXT_EVENT, _NEXT_LINE = _credential_line("two")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "fragment_bytes", "expected"),
    [
        pytest.param(_LINE + b"\n\n", None, [_EVENT], id="lf"),
        # One byte per read separates every CR from its LF.
        pytest.param(_LINE + b"\r\n\r\n", 1, [_EVENT], id="split-crlf"),
        pytest.param(
            b": ping\nevent: delta\n" + _LINE + b"\nid: 1\n: pong\n\n",
            None,
            [_EVENT],
            id="comments-and-metadata",
        ),
        pytest.param(
            _LINE + b"\n\n" + _NEXT_LINE + b"\n\n",
            None,
            [_EVENT, _NEXT_EVENT],
            id="consecutive-frames",
        ),
        pytest.param(_LINE, None, [_EVENT], id="eof"),
        pytest.param(_LINE + b"\n", None, [_EVENT], id="eof-after-newline"),
    ],
)
async def test_single_data_line_frame_is_processed_once_per_event(
    payload_work: Counter[str],
    body: bytes,
    fragment_bytes: int | None,
    expected: list[dict],
) -> None:
    wire = _CountingWire(body, fragment_bytes=fragment_bytes)
    events = [event async for event in _client(wire).stream_events("single-line")]
    assert events == expected
    once_per_event = len(expected)
    assert payload_work == {
        "decoded": once_per_event,
        "parsed": once_per_event,
        "redacted": once_per_event,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", [b"\n\n", b""], ids=["blank-delimited", "eof"])
async def test_multiple_data_lines_keep_order_and_redaction(ending: bytes) -> None:
    expected, lines = zip(
        *(_credential_line(delta) for delta in ("one", "two", "three")), strict=True
    )
    wire = _CountingWire(b"event: delta\n" + b"\n".join(lines) + ending)
    events = [event async for event in _client(wire).stream_events("multi-line")]
    assert events == list(expected)


@pytest.mark.asyncio
async def test_multiple_data_lines_do_not_accumulate_parsed_payloads() -> None:
    # Small nested payloads take about twenty times their wire size once parsed,
    # so holding them all would escape the frame's byte limit.
    body = b'data: {"a":{"b":[1,2,3]}}\n' * 5_000 + b"\n"
    wire = _CountingWire(body, fragment_bytes=None)
    tracemalloc.start()
    try:
        async with aclosing(_client(wire).stream_events("dense-lines")) as events:
            async for _ in events:
                pass
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 8 * len(body)


@pytest.mark.asyncio
@pytest.mark.parametrize("line_kind", ["data", "metadata"])
async def test_stream_rejects_aggregate_frame_before_consuming_full_body(
    line_kind: str,
) -> None:
    _, line = _data_line(delta_bytes=100_000)
    if line_kind == "metadata":
        # Comments and SSE metadata contribute to the same wire frame even
        # though the current single-JSON data-line parser does not emit them.
        line = b":" + b"x" * 100_000 + b"\nevent: response.heartbeat\nid: pending"
    body = (line + b"\n") * 85
    assert len(body) > 8 * 1024 * 1024
    wire = _CountingWire(body)
    emitted = []
    with pytest.raises(OmnigentClientError, match="exceeds bounded frame size"):
        async for event in _client(wire).stream_events("frame-overflow"):
            emitted.append(event)
    assert wire.bytes_delivered < 8 * 1024 * 1024
    assert wire.bytes_delivered < len(body)
    if line_kind == "data":
        assert len(emitted) < 85
    else:
        assert emitted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix_kind", ["data", "comment"])
async def test_terminal_event_is_not_yielded_before_oversized_frame_is_validated(
    suffix_kind: str,
) -> None:
    terminal = b'data: {"type": "response.completed"}\n'
    _, suffix = _data_line(delta_bytes=100_000)
    if suffix_kind == "comment":
        suffix = b":" + b"x" * 100_000
    body = terminal + (suffix + b"\n") * 85 + b"\n"
    wire = _CountingWire(body)
    # Execution stops reading after the first terminal event. Its first anext
    # must validate the entire frame, including suffixes arriving later.
    with pytest.raises(OmnigentClientError, match="exceeds bounded frame size"):
        async with aclosing(_client(wire).stream_events("terminal-overflow")) as events:
            await anext(events)
    assert wire.bytes_delivered < len(body)


@pytest.mark.asyncio
async def test_bounded_frame_at_true_eof_preserves_data_line_compatibility() -> None:
    event, line = _data_line(delta_bytes=100_000)
    wire = _CountingWire(line + b"\n" + line)
    events = [event async for event in _client(wire).stream_events("bounded-eof")]
    assert events == [event, event]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prefix", [b"", b"event: response.completed\n"], ids=["data-first", "event-first"]
)
@pytest.mark.parametrize("delimiter", [b"\n", b""], ids=["blank-delimited", "eof"])
async def test_terminal_event_is_not_yielded_before_malformed_data_in_same_frame(
    delimiter: bytes,
    prefix: bytes,
) -> None:
    body = (
        prefix + b'data: {"type": "response.completed"}\ndata: not-json\n' + delimiter
    )
    wire = _CountingWire(body, fragment_bytes=7)
    with pytest.raises(OmnigentClientError, match="Malformed Omnigent SSE frame"):
        async with aclosing(
            _client(wire).stream_events("terminal-malformed")
        ) as events:
            await anext(events)


@pytest.mark.asyncio
async def test_stream_counts_unterminated_tail_with_earlier_frame_lines() -> None:
    _, line = _data_line(delta_bytes=3_200_000)
    # Each JSON data line fits individually, including the final EOF tail;
    # their combined frame crosses the fixed 6,358,192-byte wire bound.
    wire = _CountingWire(line + b"\n" + line)
    with pytest.raises(OmnigentClientError, match="exceeds bounded frame size"):
        _ = [event async for event in _client(wire).stream_events("frame-eof")]


@pytest.mark.asyncio
@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["lf", "crlf"])
async def test_blank_delimiters_reset_budget_for_coalesced_valid_frames(
    newline: bytes,
) -> None:
    event, line = _data_line(delta_bytes=100_000)
    frame = b"event: response.output_text.delta" + newline + line + newline * 2
    # One coalesced transport read exceeds the aggregate budget in total,
    # while each of its 85 independently delimited frames remains bounded.
    wire = _CountingWire(frame * 85, fragment_bytes=None)
    assert len(wire.body) > 8 * 1024 * 1024
    events = [event async for event in _client(wire).stream_events("valid-frames")]
    assert events == [event] * 85
    assert wire.bytes_delivered == len(wire.body)


@pytest.mark.asyncio
async def test_exact_bound_frame_accepts_split_crlf_delimiter() -> None:
    wire_budget = 6_358_192
    _, empty_line = _data_line(delta_bytes=0)
    event, line = _data_line(delta_bytes=wire_budget - len(empty_line) - 2)
    # Align the CR of the final blank CRLF line to a bounded read boundary.
    # It is a delimiter, so its temporary pending byte must not overflow an
    # otherwise exactly bounded frame before its LF arrives in the next read.
    prefix_size = 64 * 1024 - (wire_budget + 1) % (64 * 1024)
    prefix_event, prefix_line = _data_line(
        delta_bytes=prefix_size - len(empty_line) - 4
    )
    body = prefix_line + b"\r\n\r\n" + line + b"\r\n\r\n"
    wire = _CountingWire(body, fragment_bytes=64 * 1024)
    events = [event async for event in _client(wire).stream_events("exact-frame")]
    assert events == [prefix_event, event]
