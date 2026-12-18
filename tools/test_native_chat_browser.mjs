#!/usr/bin/env node
// Exercise the real compiled native app with MoonMind's production adapter.
// All HTTP data and actions are synthetic and confined to this loopback server.
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { readFileSync, existsSync, mkdirSync } from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { chromium } from 'playwright';

const fixture = path.resolve(process.env.MOONMIND_NATIVE_CHAT_FIXTURE_DIR || 'var/chat-recovery/native-ui');
assert.ok(existsSync(path.join(fixture, 'index.html')), 'Set MOONMIND_NATIVE_CHAT_FIXTURE_DIR to the extracted native web-ui');
const binding = 'chatb_browser_fixture';
const uiBase = `/omnigent-ui/workflow-chat/${binding}`;
const apiBase = `/api/workflow-chat-bindings/${binding}/omnigent`;
const runPython = (script, ...args) => {
  const run = spawnSync(process.env.MOONMIND_TEST_PYTHON || 'python3', ['-c', script, ...args], { encoding: 'utf8', maxBuffer: 4 * 1024 * 1024 });
  assert.equal(run.status, 0, run.stderr);
  return run.stdout;
};
const render = (mode, live = '') => runPython(`
import asyncio, sys
from pathlib import Path
from api_service.api.routers.omnigent_native_ui import NativeUiUpstream
from moonmind.omnigent.native_ui import build_chat_bootstrap,render_native_ui_document
source=NativeUiUpstream(base_url="",asset_root=Path(sys.argv[1]).parent)
document=asyncio.run(source.fetch("/")).content.decode("utf-8")
live=sys.argv[3]=="live"
b=build_chat_bootstrap(chat_binding_id="${binding}", mode=sys.argv[2], read_only=not live,
 capabilities={"viewTranscript":True,"sendMessage":live}, state="available" if live else "ended")
print(render_native_ui_document(document,bootstrap=b,scoped_base=b["uiBase"]))
`, path.join(fixture, 'index.html'), mode, live);
// MoonMind's actual stream answers for one turn, from the binding-scoped route
// over journal rows its normalizer built (tests/helpers/workflow_chat_stream.py).
const stream = JSON.parse(runPython('from tests.helpers.workflow_chat_stream import main; main()'));
// Capture a 252-item session, remove it, and answer each page the native UI
// asks for with MoonMind's own terminal reader. "gap" loses the older page.
const history = (kind) => JSON.parse(runPython(`
import asyncio, json, sys, tempfile
from pathlib import Path
from types import SimpleNamespace
from api_service.api.routers import omnigent_bridge as bridge
from tests.helpers.omnigent_transcript import TranscriptProvider, capture_finished_session
async def main(root):
    provider = TranscriptProvider("provider-session", 252)
    if sys.argv[2] == "gap":
        provider.pages_before_failure = 0
    bundle = await capture_finished_session(provider, root)
    gateway = bridge.LocalOmnigentArtifactGateway(root=root)
    bridge.LocalOmnigentArtifactGateway = lambda: gateway
    row = SimpleNamespace(final_snapshot_ref=bundle.metadata_refs["finalSnapshotRef"],
     metadata_={"capabilityAuthority": {"providerSessionId": provider.session_id}})
    pages, after = {}, ""
    while after not in pages:
        page = await bridge._durable_terminal_items_page(row, chat_binding_id="${binding}",
         query_params={"order": "desc", "limit": "100", "after": after})
        pages[after] = page
        after = page["last_id"] if page["has_more"] else after
    print(json.dumps(pages))
with tempfile.TemporaryDirectory() as root:
    asyncio.run(main(Path(root)))
`, 'history', kind));
const histories = { complete: history('complete'), gap: history('gap') };
const documents = { embedded: render('embedded'), full_page: render('full_page'), live: render('full_page', 'live') };
let scenario = {};
let apiReads = [];
let submissionKeys = [];
const acceptedSubmissions = new Set();
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
// Use one render deadline for both cold navigation and reload, below the
// product's 60s startup deadline. The slow fixture takes 16s per items read:
// v0.22 aborts its first read at 15s, then retries with a 30s read deadline.
// A healthy retry therefore takes >31s; the generic 30s interaction timeout
// cannot cover it. Keep the delay and require the actual transcript to render.
const waitForTranscript = (native) => native.getByRole('log')
  .getByText('Captured fixture response survives cleanup.', { exact: true })
  .waitFor({ timeout: 55000 });
const transcript = [{
  id: 'item-fixture-1', type: 'message', status: 'completed',
  response_id: 'turn-fixture', created_at: 1,
  role: 'assistant', content: [{ type: 'output_text', text: 'Captured fixture response survives cleanup.' }],
}];
const session = {
  id: binding, object: 'session', title: 'Synthetic recorded conversation', status: 'idle',
  kind: 'conversation', harness: 'codex', labels: {}, items: [], pending_inputs: [],
  pending_elicitations: [], todos: [], model_options: [], runner_online: false,
  host_online: false, host_resumable: false, inference_configured: true,
  readOnly: true, capabilities: { viewTranscript: true, sendMessage: false },
  created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z',
};
const liveSession = {
  ...session, title: 'Synthetic live conversation', readOnly: false, agent_id: 'agent-fixture',
  capabilities: { viewTranscript: true, sendMessage: true }, runner_online: true, host_online: true,
};
const openStream = (res) => res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' });
const server = createServer(async (req, res) => {
  const url = new URL(req.url, 'http://fixture.test');
  const reply = (value, status = 200) => {
    res.writeHead(status, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify(value));
  };
  if (req.method === 'POST' && url.pathname === `${apiBase}/v1/sessions/${binding}/events`) {
    for await (const _chunk of req) { /* Consume only synthetic fixture input. */ }
    const key = req.headers['idempotency-key'];
    submissionKeys.push(key);
    if (!key) return reply({ error: 'Missing submission identity' }, 400);
    acceptedSubmissions.add(key);
    if (scenario.loseAck) {
      scenario.loseAck = false;
      res.writeHead(200, { 'Content-Type': 'application/json', 'Content-Length': '1000' });
      res.flushHeaders();
      res.write('{"queued":');
      setTimeout(() => res.destroy(), 10);
      return;
    }
    if (scenario.live) {
      scenario.sent();
      return reply({ queued: true, pending_id: stream.pendingId });
    }
    return reply({ queued: true, pending_id: 'synthetic-pending' });
  }
  if (req.method !== 'GET') return reply({ error: 'No live actions in this fixture' }, 405);
  if (url.pathname === '/outer') {
    res.writeHead(200, { 'Content-Type': 'text/html' });
    return res.end(`<output id="state">loading</output><iframe style="width:100%;height:90vh;border:0" src="${uiBase}?embedded=1&sidebar=closed"></iframe>
      <script>addEventListener('message',e=>{if(e.origin===location.origin&&e.source===document.querySelector('iframe').contentWindow&&e.data.chatBindingId==='${binding}')document.querySelector('#state').textContent=e.data.type+':'+(e.data.reason||'')})</script>`);
  }
  if (url.pathname.startsWith(apiBase + '/')) {
    const route = url.pathname.slice(apiBase.length);
    apiReads.push(route);
    if (route === '/v1/info') return reply({ accounts_enabled: false, needs_setup: false, sharing_mode: 'off', dictation_available: false });
    if (route === '/v1/me') return reply({ user_id: 'workflow-owner', is_admin: false });
    if (scenario.live && route.endsWith('/stream')) {
      scenario.streams.push({ route, at: Date.now() });
      return scenario.serve(scenario.streams.length, req, res);
    }
    if (scenario.live && route === `/v1/sessions/${binding}`) return reply(liveSession);
    if (scenario.live && route === `/v1/sessions/${binding}/agent`) {
      return reply({ id: 'agent-fixture', object: 'agent', name: 'Fixture agent', harness: 'codex' });
    }
    if (scenario.live && route === `/v1/sessions/${binding}/items`) {
      return reply({ object: 'list', data: scenario.committed ? stream.items : [], has_more: false });
    }
    if (route === `/v1/sessions/${binding}` || route === `/v1/sessions/${binding}/items`) {
      if (scenario.denied) return reply({ detail: { code: 'omnigent_chat_operation_denied' } }, 403);
      if (scenario.transient && !scenario.retried) { scenario.retried = true; return reply({}, 503); }
      if (route.endsWith('/items') && scenario.slow) await delay(scenario.slow);
      if (route.endsWith('/items') && scenario.history) {
        const page = histories[scenario.history][url.searchParams.get('after') || ''];
        const supported = page && url.searchParams.get('order') === 'desc' && url.searchParams.get('limit') === '100';
        return supported ? reply(page) : reply({ error: { code: 'stale_cursor' } }, 400);
      }
      return reply(route.endsWith('/items') ? { object: 'list', data: transcript, has_more: false } : session);
    }
    if (route === `/v1/sessions/${binding}/children`) return reply({ data: [], has_more: false });
    if (route === '/v1/extensions') return reply({ extensions: [] });
    if (route === '/v1/projects/order' || route === '/v1/sessions/projects') return reply([]);
    if (route === '/v1/hosts') return reply({ hosts: [] });
    if (route === '/v1/harnesses') return reply({ harnesses: [] });
    return reply({ data: [], has_more: false });
  }
  if (url.pathname === uiBase || url.pathname.startsWith(uiBase + '/c/')) {
    res.writeHead(200, { 'Content-Type': 'text/html' });
    if (scenario.live) return res.end(documents.live);
    return res.end(documents[url.searchParams.get('embedded') === '1' ? 'embedded' : 'full_page']);
  }
  if (url.pathname.startsWith(uiBase + '/assets/')) {
    const file = path.resolve(fixture, url.pathname.slice(uiBase.length + 1));
    if (!file.startsWith(fixture + path.sep) || !existsSync(file)) return reply({}, 404);
    const type = file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : file.endsWith('.svg') ? 'image/svg+xml' : 'application/octet-stream';
    res.writeHead(200, { 'Content-Type': type });
    return res.end(readFileSync(file));
  }
  return reply({}, 404);
});
await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
const origin = `http://127.0.0.1:${server.address().port}`;
const browser = await chromium.launch({ headless: true });
try {
  for (const test of [
    { name: 'embedded', path: '/outer', embedded: true, closed: true },
    { name: 'embedded-mobile', path: '/outer', embedded: true, closed: true, width: 390 },
    { name: 'closed-deep-link', path: `${uiBase}/c/${binding}?sidebar=closed`, closed: true },
    { name: 'open-mobile', path: `${uiBase}?sidebar=open`, width: 390, open: true },
    { name: 'full-page', path: uiBase },
    { name: 'deep-link', path: `${uiBase}/c/${binding}` },
    { name: 'slow-startup', path: '/outer', embedded: true, slow: 16000, closed: true },
    { name: 'transient-read', path: uiBase, transient: true },
  ]) {
    scenario = { ...test };
    apiReads = [];
    const context = await browser.newContext({ viewport: { width: test.width || 1280, height: 900 } });
    context.setDefaultTimeout(30000);
    const page = await context.newPage();
    const requests = [];
    const errors = [];
    page.on('request', (request) => requests.push(new URL(request.url())));
    page.on('pageerror', (error) => errors.push(error.message));
    await page.goto(origin + test.path);
    const native = test.embedded ? page.frameLocator('iframe') : page;
    await waitForTranscript(native);
    assert.equal(await native.getByText('Page not found', { exact: true }).count(), 0);
    assert.ok(apiReads.includes(`/v1/sessions/${binding}/items`), 'Transcript read must actually succeed');
    assert.ok(!apiReads.includes('/v1/sessions'), 'Hosted mode must suppress the global session catalog request');
    assert.ok(requests.some((url) => url.pathname.startsWith(uiBase + '/assets/')), 'Real compiled assets were fetched');
    assert.ok(requests.every((url) => url.origin === origin), 'No direct upstream or third-party traffic');
    assert.ok(!requests.some((url) => url.pathname.startsWith('/v1/')), 'No unscoped API traffic');
    assert.deepEqual(errors, []);
    if (test.embedded) assert.match(await page.locator('#state').innerText(), /chat.ready/);
    const shell = native.locator('.app-shell');
    if (test.closed) {
      // Browser layout diagnostics defer a ResizeObserver delivery; they do
      // not mean the native app crashed during a responsive panel change.
      await shell.evaluate(() => {
        window.dispatchEvent(new ErrorEvent('error', { message: 'ResizeObserver loop completed with undelivered notifications.' }));
        window.dispatchEvent(new ErrorEvent('error', { message: 'ResizeObserver loop limit exceeded' }));
      });
      if (test.embedded) assert.match(await page.locator('#state').innerText(), /chat.ready/);
      assert.equal(await shell.getAttribute('data-sidebar-open'), null, 'Explicit closed presentation');
      await native.getByRole('button', { name: 'Open sidebar', exact: true }).click();
      assert.equal(await shell.getAttribute('data-sidebar-open'), 'true', 'Manual expansion remains available');
      await page.reload();
      await waitForTranscript(native);
      if (test.embedded) {
        await page.waitForFunction(() => document.querySelector('#state').textContent.includes('chat.ready'));
      }
      assert.equal(await shell.getAttribute('data-sidebar-open'), null, 'Closed survives reload');
      await page.setViewportSize({ width: test.width === 390 ? 1280 : 390, height: 900 });
      await page.setViewportSize({ width: test.width || 1280, height: 900 });
      await native.locator('.conversations-sidebar').evaluate((sidebar) => Promise.all(sidebar.getAnimations().map((animation) => animation.finished)));
      assert.equal(await shell.getAttribute('data-sidebar-open'), null, 'Closed survives responsive resizing');
      if (test.embedded) assert.match(await page.locator('#state').innerText(), /chat.ready/);
      if (test.name === 'embedded' || test.name === 'embedded-mobile') {
        const screenshotDirectory = 'artifacts/native-chat-sidebar';
        mkdirSync(screenshotDirectory, { recursive: true });
        await page.screenshot({ path: `${screenshotDirectory}/${test.name}.png`, fullPage: true });
      }
    } else if (test.open || test.name === 'full-page') {
      assert.equal(await shell.getAttribute('data-sidebar-open'), 'true', 'Native open presentation retained');
    }
    assert.deepEqual(errors, [], 'Native UI must remain error-free after interaction and reload');
    if (test.name === 'embedded') {
      await shell.evaluate(() => window.dispatchEvent(new ErrorEvent('error', { message: 'Synthetic application crash' })));
      await page.waitForFunction(() => document.querySelector('#state').textContent.includes('chat.fatal'));
      assert.match(await page.locator('#state').innerText(), /chat.fatal:native_crash/);
    }
    if (test.name === 'full-page') {
      const send = () => page.evaluate(async (endpoint) => {
        try {
          const response = await fetch(endpoint, { method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ type: 'message', data: { role: 'user', content: [{ type: 'input_text', text: 'Synthetic fixture input' }] } }) });
          return { status: response.status, body: await response.json() };
        } catch { return { failed: true }; }
      }, `${apiBase}/v1/sessions/${binding}/events`);
      scenario.loseAck = true;
      assert.equal((await send()).failed, true);
      await page.reload();
      await page.getByRole('log').waitFor();
      assert.equal((await send()).status, 200);
      assert.equal(submissionKeys[0], submissionKeys[1], 'Lost acknowledgement retains identity through reload');
      assert.equal(acceptedSubmissions.size, 1, 'Retry cannot execute a second turn');
      assert.equal((await send()).status, 200);
      assert.notEqual(submissionKeys[1], submissionKeys[2], 'A later confirmed identical send is a distinct intent');
      assert.equal(acceptedSubmissions.size, 2);
      scenario.denied = true;
      await page.reload();
      await page.getByText('Chat unavailable', { exact: true }).waitFor();
      assert.match(await page.locator('body').innerText(), /transcript_access_denied/);
      scenario.denied = false;
      await page.getByRole('button', { name: 'Retry', exact: true }).click();
      await page.getByRole('log').waitFor();
    }
    console.log(`native compiled app: ${test.name} passed`);
    await context.close();
  }
  for (const test of [
    { name: 'scroll-back', history: 'complete', oldest: 0 },
    { name: 'scroll-back-gap', history: 'gap', oldest: 152 },
  ]) {
    scenario = { ...test };
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    context.setDefaultTimeout(30000);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    await page.goto(`${origin}${uiBase}/c/${binding}?sidebar=closed`);
    const userMessage = (index) => page.locator(`[data-user-message-id="item-${index}"]`);
    await userMessage(248).waitFor({ timeout: 55000 });
    const notice = page.getByTestId('error-pill');
    const top = test.history === 'gap' ? notice : userMessage(test.oldest);
    assert.equal(await top.count(), 0, 'Older history loads on scroll');
    await page.getByRole('log').hover();
    // Every turn says the same words; none may be merged, dropped or doubled.
    // The UI keeps only the rows near the viewport, so read them on the way up.
    const seen = new Set();
    for (let attempt = 0; attempt < 400; attempt += 1) {
      const rows = await page.locator('[data-user-message-id]').evaluateAll((nodes) => nodes.map((node) => Number(node.dataset.userMessageId.slice('item-'.length))));
      assert.deepEqual(rows, [...new Set(rows)].sort((left, right) => left - right), 'Rows are unique and in order');
      rows.forEach((row) => seen.add(row));
      if (await top.count() && await top.isVisible() && seen.has(test.oldest)) break;
      await page.mouse.wheel(0, -300);
      await delay(50);
    }
    assert.deepEqual([...seen].sort((left, right) => left - right), Array.from({ length: (252 - test.oldest) / 4 }, (_, turn) => test.oldest + turn * 4));
    await top.scrollIntoViewIfNeeded();
    if (test.history === 'gap') {
      assert.equal(await notice.count(), 1);
      assert.equal(await notice.getAttribute('data-level'), 'info');
      assert.match(await notice.innerText(), /Earlier messages in this conversation were not saved/);
      await notice.click();
      await page.getByText(/could not save this conversation's oldest messages/).waitFor();
    } else {
      assert.equal(await notice.count(), 0, 'A whole transcript shows no gap');
    }
    mkdirSync('artifacts/native-chat-sidebar', { recursive: true });
    await page.screenshot({ path: `artifacts/native-chat-sidebar/${test.name}.png` });
    assert.deepEqual(errors, []);
    console.log(`native compiled app: ${test.name} passed`);
    await context.close();
  }
  // A live turn over MoonMind's own stream answers. The first connection
  // drops mid-turn; the reconnect replays the committed message, and the
  // next one confirms the end with [DONE], after which nothing reconnects.
  const [lost, replay, ended] = stream.scenarios.reconnect;
  const [revokedOpen, revokedRetry] = stream.scenarios.revoked;
  for (const test of [
    {
      name: 'live-stream',
      async serve(connection, req, res) {
        if (connection === 1) {
          openStream(res);
          res.write(': keepalive\n\n');
          await this.sending;
          res.write(lost.body);
          await this.dropping;
          return res.destroy();
        }
        if (connection === 2) this.committed = true;
        openStream(res);
        return res.end(connection === 2 ? replay.body : ended.body);
      },
    },
    {
      name: 'live-revoked',
      async serve(connection, req, res) {
        if (connection > 1) {
          res.writeHead(revokedRetry.status, { 'Content-Type': 'application/json' });
          return res.end(revokedRetry.body);
        }
        openStream(res);
        return res.end(revokedOpen.body);
      },
    },
  ]) {
    scenario = { ...test, live: true, streams: [], committed: false };
    scenario.sending = new Promise((resolve) => { scenario.sent = resolve; });
    scenario.dropping = new Promise((resolve) => { scenario.drop = resolve; });
    apiReads = [];
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    context.setDefaultTimeout(30000);
    const page = await context.newPage();
    const requests = [];
    const errors = [];
    page.on('request', (request) => requests.push(new URL(request.url())));
    page.on('pageerror', (error) => errors.push(error.message));
    const log = page.getByRole('log');
    // A reload would drop this mark.
    const notReloaded = () => page.evaluate(() => window.liveFixtureMark === true);
    const streamsSettle = async (count) => {
      for (let waited = 0; scenario.streams.length < count && waited < 30000; waited += 100) await delay(100);
      assert.equal(scenario.streams.length, count, `Stream connections: ${JSON.stringify(scenario.streams)}`);
      // A closed stream stays closed: wait past the client's reconnect backoff.
      await delay(8000);
      assert.equal(scenario.streams.length, count, 'No stream reopens after the server ended it');
    };
    try {
      await page.goto(`${origin}${uiBase}/c/${binding}?sidebar=closed`);
      if (test.name === 'live-stream') {
        await log.waitFor();
        await page.evaluate(() => { window.liveFixtureMark = true; });
        const composer = page.locator('textarea:visible').last();
        await composer.fill(stream.userText);
        await composer.press('Enter');
        // Output appears over the open stream, without a reload.
        await log.getByText(stream.replyParts.slice(0, 2).join('').trim(), { exact: false }).first().waitFor();
        assert.ok(await notReloaded(), 'Output arrived without a reload');
        scenario.drop();
        await log.getByText(stream.reply, { exact: true }).waitFor();
        await streamsSettle(3);
        assert.equal(await log.getByText(stream.reply, { exact: true }).count(), 1, 'The reply shows once');
        assert.equal(await log.getByText(stream.userText, { exact: true }).count(), 1, 'The message shows once');
        assert.ok(await notReloaded(), 'Reconnect and completion needed no reload');
      } else {
        // Authority withdrawn: the open stream ends without [DONE], and the
        // refused reconnect stops the client.
        await log.getByText(stream.replyParts.slice(0, 2).join('').trim(), { exact: false }).first().waitFor();
        await streamsSettle(2);
      }
      assert.ok(!(await page.locator('body').innerText()).includes(stream.hiddenText), 'Hidden control rows stay hidden');
      assert.ok(scenario.streams.every(({ route }) => route === `/v1/sessions/${binding}/stream`), 'Only the bound session is streamed');
      assert.ok(requests.every((url) => url.origin === origin), 'No direct upstream or third-party traffic');
      assert.ok(!requests.some((url) => url.pathname.startsWith('/v1/')), 'No unscoped API traffic');
      assert.deepEqual(errors, []);
    } catch (error) {
      const text = await page.locator('body').innerText().catch(() => '');
      console.log(JSON.stringify({ scenario: test.name, streams: scenario.streams, errors,
        reads: apiReads.slice(-40), text: text.slice(0, 3000) }));
      const shot = await page.screenshot({ type: 'jpeg', quality: 40 }).catch(() => null);
      if (shot) console.log(`screenshot-jpeg-base64:${shot.toString('base64')}`);
      throw error;
    }
    console.log(`native compiled app: ${test.name} passed`);
    await context.close();
  }
} finally {
  await browser.close();
  await new Promise((resolve) => server.close(resolve));
}
