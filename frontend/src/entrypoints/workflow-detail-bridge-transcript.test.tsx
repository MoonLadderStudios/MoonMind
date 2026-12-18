import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from 'vitest';
import { act, waitFor } from '@testing-library/react';
import { renderWithClient } from '../utils/test-utils';
import { jsonResponse } from '../utils/fetchRouter';
import { BridgeSessionLogsPanel } from './workflow-detail';
// Route payloads for representative raw Omnigent events, as the events page and
// the live stream serve them (tests/unit/api/routers/test_omnigent_bridge_transcript.py).
import transcript from '../../../tests/fixtures/omnigent/bridge_transcript_delivery.json';

// Bridge log transcript kinds (MoonLadderStudios/MoonMind#5753).

vi.mock('react-virtuoso', () => ({
  Virtuoso: (props: {
    data?: Array<{ id: string }>;
    computeItemKey?: (index: number, row: { id: string }) => string;
    itemContent: (index: number, row: { id: string }) => ReactNode;
  }) => (
    <div data-testid="mock-virtuoso">
      {(props.data ?? []).map((row, index) => (
        <div key={props.computeItemKey ? props.computeItemKey(index, row) : index}>{props.itemContent(index, row)}</div>
      ))}
    </div>
  ),
}));

class MockEventSource {
  static instances: MockEventSource[] = [];
  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  private listeners = new Map<string, Array<(event: MessageEvent) => void>>();

  constructor(public url: string) {
    MockEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: (event: MessageEvent) => void) {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }

  close() {}

  send(type: string, data: unknown) {
    const event = new MessageEvent(type, { data: JSON.stringify(data) });
    act(() => {
      for (const listener of this.listeners.get(type) ?? []) listener(event);
    });
  }
}

const BRIDGE_SESSION_ID = 'brs-transcript';
const TERMINAL_ENVELOPE = { schemaVersion: 'moonmind.bridge-session-terminal.v1', status: 'completed' } as const;
const LONG_ANSWER = Array.from(
  { length: 12 },
  (_, line) => `Line ${String(line).padStart(2, '0')} of an answer longer than the index preview.\n`,
).join('');

function eventsPage(items: unknown[], terminal: boolean) {
  return {
    schemaVersion: 'moonmind.bridge-session-events-page.v1',
    bridgeSessionId: BRIDGE_SESSION_ID,
    items,
    after: 0,
    nextCursor: items.length ? String(items.length) : null,
    hasMore: false,
    hasEarlier: false,
    terminal,
    latestSequence: items.length,
    retentionGap: null,
    terminalEnvelope: terminal ? TERMINAL_ENVELOPE : null,
  };
}

let fetchSpy: MockInstance;
let priorEventSource: typeof EventSource;
let servedItems: unknown[] = [];

beforeEach(() => {
  MockEventSource.instances = [];
  priorEventSource = window.EventSource;
  window.EventSource = MockEventSource as unknown as typeof EventSource;
  fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
    const route = new URL(String(input), 'http://localhost').pathname.split('/').at(-1);
    if (route === 'resources') return jsonResponse({ completeness: 'harvesting', groups: [] });
    if (route === 'events') return jsonResponse(eventsPage(servedItems, servedItems.length > 0));
    return jsonResponse({ detail: 'not found' }, { ok: false, status: 404 });
  });
});

afterEach(() => {
  window.EventSource = priorEventSource;
  fetchSpy.mockRestore();
});

function renderPanel(isTerminal: boolean) {
  return renderWithClient(
    <BridgeSessionLogsPanel
      apiBase="/api"
      bridgeSessionId={BRIDGE_SESSION_ID}
      isTerminal={isTerminal}
      projection={{ bridgeSessionId: BRIDGE_SESSION_ID, capabilities: {} }}
    />,
  );
}

type ShownBlock = { author: string; text: string; callId: string | null; status: string | null; lossy: boolean };

/** What the chat view shows: who wrote each block, its text and its call. */
function shownBlocks(): ShownBlock[] {
  return Array.from(document.querySelectorAll<HTMLElement>('[data-chat-block-type]')).map((block) => ({
    author: block.dataset.chatBlockType ?? '',
    text: block.querySelector('.chat-session-block-text')?.textContent ?? '',
    callId: block.dataset.callId ?? null,
    status: block.querySelector('.chat-session-status-chip')?.textContent ?? null,
    lossy: block.querySelector('[data-lossy-preview]') !== null,
  }));
}

async function replayedBlocks(): Promise<ShownBlock[]> {
  servedItems = transcript.items;
  const view = renderPanel(true);
  await waitFor(() => expect(shownBlocks().at(-1)?.text).toBe('Session completed.'));
  const blocks = shownBlocks();
  view.unmount();
  return blocks;
}

async function liveBlocks(): Promise<ShownBlock[]> {
  servedItems = [];
  const view = renderPanel(false);
  await waitFor(() => expect(MockEventSource.instances).toHaveLength(1));
  const stream = MockEventSource.instances[0]!;
  for (const item of transcript.items) stream.send('bridge_event', item);
  stream.send('terminal', TERMINAL_ENVELOPE);
  await waitFor(() => expect(shownBlocks().at(-1)?.text).toBe('Session completed.'));
  const blocks = shownBlocks();
  view.unmount();
  return blocks;
}

describe('bridge transcript from raw provider events', () => {
  it('shows the same authors, text and calls whether replayed from the page or delivered live', async () => {
    const replayed = await replayedBlocks();
    const live = await liveBlocks();

    expect(live).toEqual(replayed);

    const by = (author: string) => replayed.filter((block) => block.author === author);
    expect(by('user').map(({ text }) => text)).toEqual(['Run the tests.\n']);
    expect(by('assistant').map(({ text, lossy }) => ({ text, lossy }))).toEqual([
      // Recorded before native frames were kept: only the stripped preview.
      { text: 'Earlier answer', lossy: true },
      { text: 'Hello world  \nline two\n', lossy: false },
      // The oversized fragment kept only its preview.
      { text: `${LONG_ANSWER}${'y'.repeat(500)}`, lossy: true },
    ]);
    expect(by('tool').map(({ text, callId, lossy }) => ({ text, callId, lossy }))).toEqual([
      { text: 'earlier output', callId: null, lossy: true },
      { text: 'TOOL\nTOOL\nkey [REDACTED]\n', callId: 'call_1', lossy: false },
      { text: 'README', callId: 'call_2', lossy: false },
    ]);
    expect(by('reasoning').map(({ text }) => text)).toEqual(['SUMMARY']);
    expect(by('approval').map(({ status }) => status)).toEqual([
      'resolved',
      'approval_requested',
      'granted',
      'denied',
      'denied',
      'unanswered',
      'resolved',
    ]);

    const answer = by('assistant').map(({ text }) => text).join('');
    for (const otherOutput of ['TOOL', 'README', 'SUMMARY', 'key', 'Reasoning', 'approval']) {
      expect(answer).not.toContain(otherOutput);
    }
  });
});
