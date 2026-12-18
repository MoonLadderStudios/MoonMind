#!/usr/bin/env node
// Read Workflow Chat's stream with the pinned native client's own parser and
// reducer. The bytes are the route's actual answers over journal rows built by
// MoonMind's normalizer (tests/helpers/workflow_chat_stream.py). The client
// reconnects unless the stream ends with `data: [DONE]` (chatStore's
// "server_closed"), and stops on 401 or 403.
import assert from 'node:assert/strict';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { createServer } from 'vite';

const capture = spawnSync(process.env.MOONMIND_TEST_PYTHON || 'python3', ['-m', 'tests.helpers.workflow_chat_stream'], {
  encoding: 'utf8',
  maxBuffer: 16 * 1024 * 1024,
});
assert.equal(capture.status, 0, capture.stderr);
const fixture = JSON.parse(capture.stdout);
const { binding, providerSessionId, hiddenText, reply, replyParts, itemId, items, pendingId, scenarios } = fixture;

const web = path.resolve('omnigent/web');
const vite = await createServer({
  configFile: false,
  root: web,
  logLevel: 'error',
  appType: 'custom',
  resolve: { alias: { '@': path.join(web, 'src') } },
  server: { middlewareMode: true, hmr: false, ws: false },
  optimizeDeps: { noDiscovery: true, include: [] },
});

try {
  const { parseSseStream } = await vite.ssrLoadModule('/src/lib/sse.ts');
  const { BlockStream } = await vite.ssrLoadModule('/src/lib/blockStream.ts');

  // One connection as the client reads it: bytes in small chunks, so frames
  // split across reads, and a fresh reducer, as each stream pump starts one.
  const read = async (connection) => {
    assert.equal(connection.status, 200, connection.body);
    assert.match(connection.contentType, /^text\/event-stream/);
    assert.ok(!connection.body.includes(providerSessionId), 'the provider session id reached the browser');
    assert.ok(!connection.body.includes(hiddenText), 'a hidden control row reached the browser');
    const bytes = new TextEncoder().encode(connection.body);
    const byteStream = new ReadableStream({
      start(controller) {
        for (let offset = 0; offset < bytes.length; offset += 7) controller.enqueue(bytes.slice(offset, offset + 7));
        controller.close();
      },
    });
    const result = { sawDone: false };
    const events = [];
    for await (const event of parseSseStream(byteStream, result)) events.push(event);
    for (const event of events) {
      if (event.type === 'session_status') assert.equal(event.conversationId, binding);
    }
    return {
      events,
      reconnects: !result.sawDone,
      blocks: new BlockStream().reduceSync(events),
      deltas: events.filter((event) => event.type === 'text_delta').map((event) => event.delta),
      statuses: events.filter((event) => event.type === 'session_status').map((event) => event.status),
      messages: events.filter((event) => event.type === 'message_done').map((event) => event.itemId),
    };
  };
  const readAll = (name) => Promise.all(scenarios[name].map(read));
  const finishedText = (blocks) =>
    blocks.filter((block) => block.type === 'text_done').map((block) => [block.ctx.itemId, block.fullText]);
  const results = {};

  // Live output: each delta once, the committed message once, then a
  // confirmed terminal that stops the client.
  {
    const [live] = await readAll('live');
    assert.deepEqual(live.deltas, replyParts);
    assert.deepEqual(live.messages, [itemId]);
    assert.deepEqual(finishedText(live.blocks), [[itemId, reply]]);
    assert.ok(live.events.some((event) => event.type === 'response_completed'));
    assert.deepEqual(live.statuses, ['running', 'idle', 'idle']);
    // The sent message's receipt, which settles its pending bubble.
    const receipts = live.events.filter((event) => event.type === 'session_input_consumed');
    assert.deepEqual(receipts.map((event) => [event.itemId, event.clearedPendingId]), [[items[0].id, pendingId]]);
    assert.equal(live.reconnects, false);
    results.live = { deltas: live.deltas.length, statuses: live.statuses, done: !live.reconnects };
  }

  // A lost connection: partial text, no [DONE], so the client reconnects. The
  // reconnect replays the open turn without the deltas its committed message
  // replaces; once the session ends, the stream closes for good.
  {
    const [lost, replay, ended] = await readAll('reconnect');
    assert.equal(lost.reconnects, true);
    assert.deepEqual(lost.deltas, replyParts.slice(0, 2));
    assert.deepEqual(finishedText(lost.blocks), []);
    assert.equal(replay.reconnects, true);
    assert.deepEqual(replay.deltas, []);
    assert.deepEqual(replay.messages, [itemId]);
    assert.deepEqual(finishedText(replay.blocks), [[itemId, reply]]);
    assert.equal(ended.reconnects, false);
    assert.deepEqual(ended.messages, []);
    assert.deepEqual(ended.statuses, ['idle']);
    results.reconnect = [lost, replay, ended].map((connection) => ({
      deltas: connection.deltas.length,
      messages: connection.messages.length,
      done: !connection.reconnects,
    }));
  }

  // Last-Event-ID resumes after the row the client already read.
  {
    const [resumed] = await readAll('resume');
    assert.deepEqual(resumed.deltas, replyParts.slice(2));
    assert.equal(resumed.reconnects, true);
    results.resume = { deltas: resumed.deltas };
  }

  // A retention gap is not a completion: the stream ends without [DONE], and
  // the reconnect reads from what the journal still holds.
  {
    const [gap, after] = await readAll('gap');
    assert.match(scenarios.gap[0].body, /^: retention_gap requested_after=1 earliest_available=3\n\n$/);
    assert.deepEqual(gap.events, []);
    assert.equal(gap.reconnects, true);
    assert.equal(after.reconnects, false);
    results.gap = { first: { done: !gap.reconnects }, then: { done: !after.reconnects } };
  }

  // A failed turn shows its error and settles the turn without ending the
  // session; a failed session ends the stream with its failure.
  {
    const [turn, session] = await readAll('failed');
    const errors = turn.blocks.filter((block) => block.type === 'error');
    assert.deepEqual(errors.map((block) => block.message), ['The model stopped.']);
    assert.deepEqual(turn.statuses, ['running', 'failed']);
    assert.equal(turn.reconnects, true);
    assert.deepEqual(session.statuses, ['failed']);
    const failure = session.events.find((event) => event.type === 'session_status');
    assert.equal(failure.error?.code, 'workflow_chat_session_failed');
    assert.equal(session.reconnects, false);
    results.failed = { turnErrors: errors.length, sessionDone: !session.reconnects };
  }

  // Authority withdrawn midstream ends the stream without [DONE]; the
  // reconnect is refused with 403, which stops the client.
  {
    const [open, refused] = scenarios.revoked;
    const before = await read(open);
    assert.deepEqual(before.deltas, replyParts.slice(0, 2));
    assert.ok(open.body.endsWith(': omnigent_chat_binding_unknown\n\n'));
    assert.equal(before.reconnects, true);
    assert.equal(refused.status, 403);
    assert.equal(JSON.parse(refused.body).detail.code, 'omnigent_chat_operation_denied');
    const [crossBinding] = scenarios.cross_binding;
    assert.equal(crossBinding.status, 403);
    assert.equal(JSON.parse(crossBinding.body).detail.code, 'omnigent_chat_session_substitution');
    results.revoked = { reconnectStatus: refused.status, crossBindingStatus: crossBinding.status };
  }

  console.log(JSON.stringify({ ok: true, results }));
} finally {
  await vite.close();
}
