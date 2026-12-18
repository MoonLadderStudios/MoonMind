import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi, type MockInstance } from 'vitest';
import { act, fireEvent, screen, waitFor } from '@testing-library/react';
import { renderWithClient } from '../utils/test-utils';
import { jsonResponse } from '../utils/fetchRouter';
import { BridgeSessionLogsPanel } from './workflow-detail';

// Read-only bridge log panel history and stream recovery
// (MoonLadderStudios/MoonMind#5752).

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
  closed = false;
  private listeners = new Map<string, Array<(event: MessageEvent) => void>>();

  constructor(public url: string) {
    MockEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: (event: MessageEvent) => void) {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }

  close() {
    this.closed = true;
  }

  open() {
    act(() => this.onopen?.(new Event('open')));
  }

  send(type: string, data: unknown) {
    const event = new MessageEvent(type, { data: JSON.stringify(data) });
    act(() => {
      if (type === 'message') this.onmessage?.(event);
      for (const listener of this.listeners.get(type) ?? []) listener(event);
    });
  }

  drop() {
    act(() => this.onerror?.(new Event('error')));
  }

  get since(): number | null {
    const value = new URL(this.url, 'http://localhost').searchParams.get('since');
    return value == null ? null : Number(value);
  }
}

const TERMINAL_ENVELOPE = { schemaVersion: 'moonmind.bridge-session-terminal.v1', status: 'completed' } as const;

/**
 * A fake bridge event journal answering the events route the way the API does:
 * dense sequences from `earliest` (older ones expired) to `latest`, forward
 * pages after a cursor and tail pages of the newest events below `before`.
 * Events are generated per request, so a 200,000-event journal costs nothing.
 */
class FakeJournal {
  earliest = 1;
  terminal = false;
  requests: URL[] = [];

  constructor(public bridgeSessionId: string, public latest: number) {}

  event(sequence: number) {
    return {
      sequence,
      timestamp: '2026-12-18T00:00:00Z',
      stream: 'stdout',
      kind: 'assistant_message',
      // Every tenth record spans several lines.
      text: sequence % 10 === 0
        ? `Event ${sequence} first line\nEvent ${sequence} second line\nEvent ${sequence} third line`
        : `Event ${sequence}`,
      sessionId: this.bridgeSessionId,
      metadata: { source: 'omnigent_bridge' },
    };
  }

  page(url: URL) {
    this.requests.push(url);
    const limit = Number(url.searchParams.get('limit') ?? 100);
    const tail = url.searchParams.get('tail') === 'true';
    const before = url.searchParams.get('before');
    const after = Number(url.searchParams.get('cursor') ?? url.searchParams.get('after') ?? 0);
    const last = tail ? Math.min(this.latest, before ? Number(before) - 1 : this.latest) : null;
    const first = tail ? Math.max(this.earliest, last! - limit + 1) : Math.max(this.earliest, after + 1);
    const end = tail ? last! : Math.min(this.latest, first + limit - 1);
    const items = [];
    for (let sequence = first; sequence <= end; sequence += 1) items.push(this.event(sequence));
    const delivered = items.length ? end : tail ? end : after;
    const hasMore = delivered < this.latest;
    const terminal = this.terminal && !hasMore;
    const hasEarlier = items.length > 0 && first > this.earliest;
    // A tail page with nothing retained before it, even an empty one, names
    // what expired below where it starts.
    const start = tail ? (items.length ? first : last! + 1) : after + 1;
    let retentionGap = null;
    if (tail && !hasEarlier && start > 1) retentionGap = { requestedAfter: 0, earliestAvailable: start };
    if (!tail && after + 1 < this.earliest) retentionGap = { requestedAfter: after, earliestAvailable: this.earliest };
    return {
      schemaVersion: 'moonmind.bridge-session-events-page.v1',
      bridgeSessionId: this.bridgeSessionId,
      items,
      after: start - 1,
      nextCursor: items.length ? String(end) : null,
      hasMore,
      hasEarlier,
      terminal,
      latestSequence: this.latest,
      retentionGap,
      terminalEnvelope: terminal ? TERMINAL_ENVELOPE : null,
    };
  }

  /** The requests made since the last call, as `path?query` strings. */
  takeRequests(): string[] {
    const taken = this.requests.map((url) => url.search.slice(1));
    this.requests = [];
    return taken;
  }
}

let fetchSpy: MockInstance;
let journals: Map<string, FakeJournal>;
let pageHidden = false;
let priorEventSource: typeof EventSource;

function serveJournals(...items: FakeJournal[]) {
  journals = new Map(items.map((journal) => [journal.bridgeSessionId, journal]));
}

beforeEach(() => {
  MockEventSource.instances = [];
  priorEventSource = window.EventSource;
  window.EventSource = MockEventSource as unknown as typeof EventSource;
  pageHidden = false;
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => pageHidden });
  fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
    const url = new URL(String(input), 'http://localhost');
    const [, bridgeSessionId, route] = url.pathname.match(/bridge-sessions\/([^/]+)\/(\w+)$/) ?? [];
    if (route === 'resources') return jsonResponse({ completeness: 'harvesting', groups: [] });
    const journal = journals.get(decodeURIComponent(bridgeSessionId ?? ''));
    if (route !== 'events' || !journal) return jsonResponse({ detail: 'not found' }, { ok: false, status: 404 });
    return jsonResponse(journal.page(url));
  });
});

afterEach(() => {
  window.EventSource = priorEventSource;
  delete (document as { hidden?: boolean }).hidden;
  fetchSpy.mockRestore();
});

function renderPanel(bridgeSessionId: string, isTerminal = false) {
  const panel = (id: string, terminal: boolean) => (
    <BridgeSessionLogsPanel
      apiBase="/api"
      bridgeSessionId={id}
      isTerminal={terminal}
      projection={{ bridgeSessionId: id, capabilities: {} }}
    />
  );
  const view = renderWithClient(panel(bridgeSessionId, isTerminal));
  return { ...view, rerenderPanel: (id: string, terminal: boolean) => view.rerender(panel(id, terminal)) };
}

/** Rows the Raw Timeline holds: every resident row of the panel. */
function timelineRows(): Array<{ kind: string | null; text: string }> {
  const viewer = screen.queryByTestId('live-logs-timeline-viewer');
  if (!viewer) return [];
  return Array.from(viewer.querySelectorAll<HTMLElement>('.live-logs-row-text')).map((row) => ({
    kind: row.dataset.kind ?? null,
    text: row.textContent ?? '',
  }));
}

/** Event sequences in Raw Timeline order, one per event (multi-line events have several rows). */
function shownSequences(): number[] {
  const sequences: number[] = [];
  for (const row of timelineRows()) {
    const match = /^Event (\d+)(?: first line)?$/.exec(row.text);
    if (match) sequences.push(Number(match[1]));
  }
  return sequences;
}

function range(first: number, last: number): number[] {
  return Array.from({ length: last - first + 1 }, (_, index) => first + index);
}

function gapRows() {
  return timelineRows().filter((row) => row.kind === 'retention_gap');
}

function statusText(bridgeSessionId: string) {
  return screen.getByText((_content, element) => (
    element?.tagName === 'P' && (element.textContent ?? '').startsWith(`Bridge session ${bridgeSessionId} - `)
  )).textContent;
}

async function waitForStream(count: number) {
  await waitFor(() => expect(MockEventSource.instances).toHaveLength(count));
  return MockEventSource.instances.at(-1)!;
}

function useReconnectTimers() {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'], shouldAdvanceTime: true });
  onTestFinished(() => {
    vi.useRealTimers();
  });
}

function passReconnectDelay() {
  act(() => {
    vi.advanceTimersByTime(60_000);
  });
}

function setPageHidden(hidden: boolean) {
  pageHidden = hidden;
  act(() => {
    document.dispatchEvent(new Event('visibilitychange'));
  });
}

describe('bridge event history with 200,000 events', () => {
  it('shows the newest page after one read, loads earlier pages on demand and reads only the tail at completion', async () => {
    const journal = new FakeJournal('brs-long', 200_000);
    serveJournals(journal);
    const started = performance.now();
    const { rerenderPanel } = renderPanel('brs-long');

    await waitFor(() => expect(shownSequences().at(-1)).toBe(200_000));
    const firstRowMs = performance.now() - started;
    // One request, for the newest page, before anything is visible.
    expect(journal.takeRequests()).toEqual(['limit=200&tail=true']);
    expect(firstRowMs).toBeLessThan(5_000);
    expect(shownSequences()).toEqual(range(199_801, 200_000));
    // Resident rows stay one page: 200 events, a tenth of them three lines long.
    expect(timelineRows()).toHaveLength(240);
    expect(screen.getAllByText('Event 200000 third line').length).toBeGreaterThan(0);

    // The stream resumes after the newest sequence.
    const stream = await waitForStream(1);
    expect(stream.since).toBe(200_000);
    stream.open();

    fireEvent.click(screen.getByRole('button', { name: 'Load earlier events' }));
    await waitFor(() => expect(shownSequences()[0]).toBe(199_601));
    fireEvent.click(screen.getByRole('button', { name: 'Load earlier events' }));
    await waitFor(() => expect(shownSequences()[0]).toBe(199_401));
    expect(journal.takeRequests()).toEqual([
      'limit=200&tail=true&before=199801',
      'limit=200&tail=true&before=199601',
    ]);
    expect(shownSequences()).toEqual(range(199_401, 200_000));

    // The run finishes with events the stream never delivered.
    journal.latest = 200_050;
    journal.terminal = true;
    rerenderPanel('brs-long', true);

    await waitFor(() => expect(screen.getAllByText('Session completed.').length).toBeGreaterThan(0));
    expect(stream.closed).toBe(true);
    expect(journal.takeRequests()).toEqual(['limit=200&after=200000']);
    expect(shownSequences()).toEqual(range(199_401, 200_050));
    expect(statusText('brs-long')).toContain('Stream ended');
    // Rendering four 200-event pages took over 5 s on a busy CI runner
    // (under 1 s alone); the first-row budget above still applies.
  }, 20_000);

  it('shows the newest page instead of replaying a long backlog after the tab was hidden', async () => {
    const journal = new FakeJournal('brs-hidden', 200_000);
    serveJournals(journal);
    renderPanel('brs-hidden');
    const stream = await waitForStream(1);
    stream.open();
    journal.takeRequests();

    setPageHidden(true);
    expect(stream.closed).toBe(true);
    journal.latest = 400_000;
    // Nothing is read while the tab stays hidden.
    expect(journal.takeRequests()).toEqual([]);

    setPageHidden(false);
    await waitFor(() => expect(shownSequences().at(-1)).toBe(400_000));
    expect(journal.takeRequests()).toEqual(['limit=200&after=200000', 'limit=200&tail=true']);
    expect(shownSequences()).toEqual(range(399_801, 400_000));
    const resumed = await waitForStream(2);
    expect(resumed.since).toBe(400_000);

    // The events skipped by the jump stay reachable as earlier pages.
    fireEvent.click(screen.getByRole('button', { name: 'Load earlier events' }));
    await waitFor(() => expect(shownSequences()[0]).toBe(399_601));
  });
});

describe('bridge stream retention gap and recovery', () => {
  it('shows one gap when the cursor expires during a disconnect and resumes from the retained window', async () => {
    useReconnectTimers();
    const journal = new FakeJournal('brs-gap', 300);
    serveJournals(journal);
    renderPanel('brs-gap');
    const first = await waitForStream(1);
    expect(first.since).toBe(300);
    first.open();
    first.send('bridge_event', journal.event(301));
    first.send('bridge_event', journal.event(302));

    // The stream drops, and retention expires everything up to 350 meanwhile.
    first.drop();
    journal.earliest = 351;
    journal.latest = 360;
    passReconnectDelay();
    const second = await waitForStream(2);
    expect(second.since).toBe(302);
    second.open();
    second.send('retention_gap', { requestedAfter: 302, earliestAvailable: 351 });
    second.drop();

    passReconnectDelay();
    const third = await waitForStream(3);
    // The expired position is never asked for again.
    expect(third.since).toBe(350);
    third.open();
    for (const sequence of range(351, 360)) third.send('bridge_event', journal.event(sequence));

    expect(gapRows()).toEqual([{
      kind: 'retention_gap',
      text: 'Events 303–350 are outside the retained replay window. Use diagnostic artifacts for missing evidence.',
    }]);
    expect(screen.getAllByText(/Events 303–350 are outside the retained replay window/).length).toBeGreaterThan(0);
    expect(shownSequences()).toEqual([...range(101, 302), ...range(351, 360)]);
    const texts = timelineRows().map((row) => row.text);
    const gapIndex = texts.findIndex((text) => text.startsWith('Events 303–350'));
    expect(texts[gapIndex - 1]).toBe('Event 302');
    expect(texts[gapIndex + 1]).toBe('Event 351');
    expect(statusText('brs-gap')).toContain('Connected');
    expect(MockEventSource.instances).toHaveLength(3);
  });

  it('names expired history once when earlier pages reach the oldest retained event', async () => {
    const journal = new FakeJournal('brs-expired', 320);
    journal.earliest = 41;
    serveJournals(journal);
    renderPanel('brs-expired');
    await waitFor(() => expect(shownSequences()).toEqual(range(121, 320)));
    expect(gapRows()).toEqual([]);

    fireEvent.click(screen.getByRole('button', { name: 'Load earlier events' }));
    await waitFor(() => expect(shownSequences()[0]).toBe(41));
    expect(gapRows().map((row) => row.text)).toEqual([
      'Events 1–40 are outside the retained replay window. Use diagnostic artifacts for missing evidence.',
    ]);
    expect(timelineRows()[0]?.kind).toBe('retention_gap');
    expect(screen.queryByRole('button', { name: 'Load earlier events' })).toBeNull();
  });

  it('names the history below the shown events when it expired before Load earlier events', async () => {
    const journal = new FakeJournal('brs-passed', 320);
    serveJournals(journal);
    renderPanel('brs-passed');
    await waitFor(() => expect(shownSequences()).toEqual(range(121, 320)));

    journal.earliest = 251;
    fireEvent.click(screen.getByRole('button', { name: 'Load earlier events' }));
    await waitFor(() => expect(gapRows()).toHaveLength(1));
    expect(gapRows()[0]?.text).toBe(
      'Events 1–120 are outside the retained replay window. Use diagnostic artifacts for missing evidence.',
    );
    expect(timelineRows()[0]?.kind).toBe('retention_gap');
    expect(shownSequences()).toEqual(range(121, 320));
    expect(screen.queryByRole('button', { name: 'Load earlier events' })).toBeNull();
  });

  it('keeps one row per event when a reconnect replays events already shown', async () => {
    useReconnectTimers();
    const journal = new FakeJournal('brs-replay', 10);
    serveJournals(journal);
    renderPanel('brs-replay');
    const first = await waitForStream(1);
    first.open();
    first.send('bridge_event', journal.event(11));
    first.drop();
    passReconnectDelay();
    const second = await waitForStream(2);
    expect(second.since).toBe(11);
    second.open();
    // The server replays from an older position, overlapping shown events.
    for (const sequence of [9, 10, 11, 12]) second.send('message', journal.event(sequence));

    expect(shownSequences()).toEqual(range(1, 12));
    expect(timelineRows().filter((row) => row.text === 'Event 10 second line')).toHaveLength(1);
  });
});

describe('bridge stream completion', () => {
  it('reads only the missing tail once when the workflow finishes before the stream ends', async () => {
    const journal = new FakeJournal('brs-race', 20);
    serveJournals(journal);
    const { rerenderPanel } = renderPanel('brs-race');
    const stream = await waitForStream(1);
    stream.open();
    stream.send('bridge_event', journal.event(21));
    journal.takeRequests();

    journal.latest = 23;
    journal.terminal = true;
    rerenderPanel('brs-race', true);
    // The closed stream's late events are ignored; the tail read covers them.
    stream.send('bridge_event', journal.event(22));
    stream.send('terminal', TERMINAL_ENVELOPE);

    await waitFor(() => expect(screen.getAllByText('Session completed.').length).toBeGreaterThan(0));
    expect(journal.takeRequests()).toEqual(['limit=200&after=21']);
    expect(shownSequences()).toEqual(range(1, 23));
    expect(timelineRows().filter((row) => row.text === 'Session completed.')).toHaveLength(1);
    expect(MockEventSource.instances).toHaveLength(1);
  });

  it('reads nothing more when the stream delivers the terminal envelope first', async () => {
    useReconnectTimers();
    const journal = new FakeJournal('brs-ended', 5);
    serveJournals(journal);
    const { rerenderPanel } = renderPanel('brs-ended');
    const stream = await waitForStream(1);
    stream.open();
    journal.takeRequests();

    stream.send('bridge_event', journal.event(6));
    stream.send('terminal', { ...TERMINAL_ENVELOPE, summary: 'Bridge session finished.' });
    stream.drop();
    passReconnectDelay();
    rerenderPanel('brs-ended', true);

    await waitFor(() => expect(screen.getAllByText('Bridge session finished.').length).toBeGreaterThan(0));
    expect(journal.takeRequests()).toEqual([]);
    expect(MockEventSource.instances).toHaveLength(1);
    expect(shownSequences()).toEqual(range(1, 6));
    expect(statusText('brs-ended')).toContain('Stream ended');
  });

  it('catches up after a hidden tab missed the end of the session, gap included', async () => {
    const journal = new FakeJournal('brs-away', 30);
    serveJournals(journal);
    renderPanel('brs-away');
    const stream = await waitForStream(1);
    stream.open();
    journal.takeRequests();

    setPageHidden(true);
    journal.earliest = 36;
    journal.latest = 40;
    journal.terminal = true;
    setPageHidden(false);

    await waitFor(() => expect(screen.getAllByText('Session completed.').length).toBeGreaterThan(0));
    expect(journal.takeRequests()).toEqual(['limit=200&after=30']);
    expect(gapRows().map((row) => row.text)).toEqual([
      'Events 31–35 are outside the retained replay window. Use diagnostic artifacts for missing evidence.',
    ]);
    expect(shownSequences()).toEqual([...range(1, 30), ...range(36, 40)]);
    expect(MockEventSource.instances).toHaveLength(1);
  });
});

describe('bridge binding switch', () => {
  it('cancels the previous binding reads and never shows their late results', async () => {
    const pending = new Map<string, { signal: AbortSignal | null | undefined; resolve: () => void }>();
    const oldJournal = new FakeJournal('brs-old', 50);
    const newJournal = new FakeJournal('brs-new', 8);
    serveJournals(oldJournal, newJournal);
    const serve = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (!url.includes('/brs-old/events')) return serve(input, init);
      return new Promise<Response>((resolve) => {
        pending.set(url, { signal: init?.signal, resolve: () => resolve(serve(input, init) as unknown as Response) });
      });
    });

    const { rerenderPanel } = renderPanel('brs-old');
    await waitFor(() => expect(pending.size).toBe(1));
    rerenderPanel('brs-new', false);

    await waitFor(() => expect(shownSequences()).toEqual(range(1, 8)));
    const [oldRead] = pending.values();
    expect(oldRead!.signal?.aborted).toBe(true);
    await act(async () => {
      oldRead!.resolve();
    });
    expect(shownSequences()).toEqual(range(1, 8));
    const stream = await waitForStream(1);
    expect(stream.url).toContain('/brs-new/stream');
    expect(stream.since).toBe(8);
  });

  it('drops an in-flight earlier page of the previous binding', async () => {
    let releaseEarlier: (() => void) | null = null;
    let earlierSignal: AbortSignal | null | undefined;
    const oldJournal = new FakeJournal('brs-a', 1_000);
    const newJournal = new FakeJournal('brs-b', 3);
    serveJournals(oldJournal, newJournal);
    const serve = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (!String(input).includes('/brs-a/events') || !String(input).includes('before=')) return serve(input, init);
      earlierSignal = init?.signal;
      return new Promise<Response>((resolve) => {
        releaseEarlier = () => resolve(serve(input, init) as unknown as Response);
      });
    });

    const { rerenderPanel } = renderPanel('brs-a');
    await waitFor(() => expect(shownSequences().at(-1)).toBe(1_000));
    fireEvent.click(screen.getByRole('button', { name: 'Load earlier events' }));
    await waitFor(() => expect(releaseEarlier).not.toBeNull());
    rerenderPanel('brs-b', false);
    await waitFor(() => expect(shownSequences()).toEqual(range(1, 3)));

    expect(earlierSignal?.aborted).toBe(true);
    await act(async () => {
      releaseEarlier!();
    });
    expect(shownSequences()).toEqual(range(1, 3));
  });
});
