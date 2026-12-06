import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { act, renderHook } from '../utils/test-utils';
import {
  STREAM_HEALTHY_AFTER_MS,
  STREAM_RECONNECT_DELAYS_MS,
  useResumableEventStream,
  type ResumableEventStreamOptions,
} from './resumableEventStream';

class FakeEventSource {
  static instances: FakeEventSource[] = [];

  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  closed = false;
  private listeners = new Map<string, Array<(event: MessageEvent) => void>>();

  constructor(public url: string, public options?: EventSourceInit) {
    FakeEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: (event: MessageEvent) => void) {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }

  close() {
    this.closed = true;
  }

  open() {
    this.onopen?.(new Event('open'));
  }

  emit(type: string, data: string) {
    const event = new MessageEvent(type, { data });
    if (type === 'message') this.onmessage?.(event);
    for (const listener of this.listeners.get(type) ?? []) listener(event);
  }

  fail() {
    this.onerror?.(new Event('error'));
  }
}

const latest = () => FakeEventSource.instances.at(-1)!;

function renderStream(overrides: Partial<ResumableEventStreamOptions> = {}) {
  let lastSequence: number | null = 7;
  let finished = false;
  const callbacks = {
    onOpen: vi.fn(),
    onReconnecting: vi.fn(),
    onEnded: vi.fn(),
    onExhausted: vi.fn(),
    message: vi.fn((event: MessageEvent) => {
      lastSequence = Number(event.data);
    }),
    named: vi.fn(),
  };
  const options = (enabled: boolean): ResumableEventStreamOptions => ({
    url: '/api/runs/r1/stream',
    enabled,
    lastSequence: () => lastSequence,
    isFinished: () => finished,
    listeners: { message: callbacks.message, named_event: callbacks.named },
    onOpen: callbacks.onOpen,
    onReconnecting: callbacks.onReconnecting,
    onEnded: callbacks.onEnded,
    onExhausted: callbacks.onExhausted,
    ...overrides,
  });
  const hook = renderHook(({ enabled }) => useResumableEventStream(options(enabled)), {
    initialProps: { enabled: true },
  });
  return {
    ...hook,
    callbacks,
    finish: () => {
      finished = true;
    },
  };
}

describe('useResumableEventStream', () => {
  let originalEventSource: typeof EventSource;

  beforeEach(() => {
    vi.useFakeTimers();
    FakeEventSource.instances = [];
    originalEventSource = window.EventSource;
    window.EventSource = FakeEventSource as unknown as typeof EventSource;
  });

  afterEach(() => {
    window.EventSource = originalEventSource;
    vi.useRealTimers();
  });

  it('opens with credentials after the last sequence and routes named events', () => {
    const { callbacks } = renderStream();

    expect(FakeEventSource.instances).toHaveLength(1);
    expect(latest().url).toBe('/api/runs/r1/stream?since=7');
    expect(latest().options).toEqual({ withCredentials: true });

    act(() => latest().open());
    act(() => latest().emit('named_event', '{"x":1}'));
    expect(callbacks.onOpen).toHaveBeenCalledTimes(1);
    expect(callbacks.named).toHaveBeenCalledTimes(1);
  });

  it('opens without a cursor when nothing has been delivered yet', () => {
    renderStream({ lastSequence: () => null, url: '/api/runs/r1/stream?view=raw' });
    expect(latest().url).toBe('/api/runs/r1/stream?view=raw');
  });

  it('resumes from the newest sequence after a server-ended stream', () => {
    const { callbacks } = renderStream();
    act(() => latest().open());
    act(() => latest().emit('message', '12'));

    act(() => latest().fail());
    expect(FakeEventSource.instances[0]!.closed).toBe(true);
    expect(callbacks.onReconnecting).toHaveBeenCalledTimes(1);
    expect(FakeEventSource.instances).toHaveLength(1);

    act(() => vi.advanceTimersByTime(STREAM_RECONNECT_DELAYS_MS[0]));
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(latest().url).toBe('/api/runs/r1/stream?since=12');
    expect(callbacks.onExhausted).not.toHaveBeenCalled();
  });

  it('backs off between failed attempts and gives up when the budget is spent', () => {
    const { callbacks } = renderStream();
    act(() => latest().open());

    for (const delay of STREAM_RECONNECT_DELAYS_MS) {
      const count = FakeEventSource.instances.length;
      act(() => latest().fail());
      act(() => vi.advanceTimersByTime(delay - 1));
      expect(FakeEventSource.instances).toHaveLength(count);
      act(() => vi.advanceTimersByTime(1));
      expect(FakeEventSource.instances).toHaveLength(count + 1);
      expect(callbacks.onExhausted).not.toHaveBeenCalled();
    }

    act(() => latest().fail());
    expect(callbacks.onExhausted).toHaveBeenCalledTimes(1);
    expect(latest().closed).toBe(true);
    act(() => vi.advanceTimersByTime(10 * 60_000));
    expect(FakeEventSource.instances).toHaveLength(STREAM_RECONNECT_DELAYS_MS.length + 1);
  });

  it('gives a fresh budget to a connection that delivered an event', () => {
    const { callbacks } = renderStream();
    for (let attempt = 0; attempt < STREAM_RECONNECT_DELAYS_MS.length * 2; attempt += 1) {
      act(() => latest().open());
      act(() => latest().emit('message', String(attempt + 20)));
      act(() => latest().fail());
      act(() => vi.advanceTimersByTime(STREAM_RECONNECT_DELAYS_MS[0]));
    }
    expect(callbacks.onExhausted).not.toHaveBeenCalled();
    expect(latest().url).toBe(`/api/runs/r1/stream?since=${STREAM_RECONNECT_DELAYS_MS.length * 2 + 19}`);
  });

  it('gives a fresh budget to a quiet connection that stayed open', () => {
    const { callbacks } = renderStream();
    for (let attempt = 0; attempt < STREAM_RECONNECT_DELAYS_MS.length * 2; attempt += 1) {
      act(() => latest().open());
      act(() => vi.advanceTimersByTime(STREAM_HEALTHY_AFTER_MS));
      act(() => latest().fail());
      act(() => vi.advanceTimersByTime(STREAM_RECONNECT_DELAYS_MS[0]));
    }
    expect(callbacks.onExhausted).not.toHaveBeenCalled();
  });

  it('does not reset the budget for a connection that opens and drops at once', () => {
    const { callbacks } = renderStream();
    for (const delay of STREAM_RECONNECT_DELAYS_MS) {
      act(() => latest().open());
      act(() => latest().fail());
      act(() => vi.advanceTimersByTime(delay));
    }
    act(() => latest().open());
    act(() => latest().fail());
    expect(callbacks.onExhausted).toHaveBeenCalledTimes(1);
  });

  it('ends without reconnecting once the run is finished', () => {
    const { callbacks, finish } = renderStream();
    act(() => latest().open());
    finish();

    act(() => latest().fail());
    act(() => vi.advanceTimersByTime(10 * 60_000));

    expect(callbacks.onEnded).toHaveBeenCalledTimes(1);
    expect(callbacks.onReconnecting).not.toHaveBeenCalled();
    expect(callbacks.onExhausted).not.toHaveBeenCalled();
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(latest().closed).toBe(true);
  });

  it('cancels a pending reconnect and closes the stream when disabled', () => {
    const { rerender } = renderStream();
    act(() => latest().open());
    act(() => latest().fail());

    rerender({ enabled: false });
    act(() => vi.advanceTimersByTime(10 * 60_000));
    expect(FakeEventSource.instances).toHaveLength(1);

    rerender({ enabled: true });
    expect(FakeEventSource.instances).toHaveLength(2);
    rerender({ enabled: false });
    expect(latest().closed).toBe(true);
  });
});
