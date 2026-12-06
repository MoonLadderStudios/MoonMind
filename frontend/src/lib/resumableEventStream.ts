import { useEffect, useLayoutEffect, useRef } from 'react';

/**
 * Waits before each reconnect after a stream drops. The server ends every live
 * stream when its operator admission expires (five minutes), so a drop on an
 * active run is routine; only running out of these attempts means disconnected.
 */
export const STREAM_RECONNECT_DELAYS_MS = [1_000, 2_000, 4_000, 8_000, 16_000] as const;

/**
 * A connection that delivers an event, or stays open this long, earns a fresh
 * reconnect budget. A long quiet step keeps streaming across many server-ended
 * responses, while a stream that opens and drops at once still runs out.
 */
export const STREAM_HEALTHY_AFTER_MS = 30_000;

export type ResumableEventStreamOptions = {
  /** Stream URL without a resume cursor; null when there is nothing to stream. */
  url: string | null;
  /** Whether the panel wants a live stream now (open, visible, run active). */
  enabled: boolean;
  /** The newest sequence the panel shows; every (re)open resumes after it. */
  lastSequence: () => number | null;
  /** True once the run is finished, so a dropped stream ends instead of reconnecting. */
  isFinished: () => boolean;
  /** Handlers by SSE event name; `message` receives unnamed `data:` frames. */
  listeners: Record<string, (event: MessageEvent) => void>;
  onOpen: () => void;
  /** The stream dropped and a reconnect is scheduled. */
  onReconnecting: () => void;
  /** The stream dropped after the run finished. */
  onEnded: () => void;
  /** Every reconnect attempt failed; the panel is disconnected until reopened. */
  onExhausted: () => void;
};

function withResumeCursor(url: string, sequence: number | null): string {
  if (sequence == null) return url;
  return `${url}${url.includes('?') ? '&' : '?'}since=${sequence}`;
}

/**
 * The live log panels' one EventSource owner: opens the stream after the last
 * shown sequence and, when the server ends it on an active run, reopens it from
 * the newest sequence with bounded backoff.
 */
export function useResumableEventStream(options: ResumableEventStreamOptions): void {
  const latest = useRef(options);
  useLayoutEffect(() => {
    latest.current = options;
  });
  const { url, enabled } = options;

  useEffect(() => {
    if (!enabled || !url) return undefined;
    let source: EventSource | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | undefined;
    let healthyTimer: ReturnType<typeof setTimeout> | undefined;
    let failures = 0;
    let stopped = false;

    const open = () => {
      const es = new EventSource(withResumeCursor(url, latest.current.lastSequence()), {
        withCredentials: true,
      });
      source = es;
      const current = () => !stopped && source === es;
      const deliver = (name: string) => (event: MessageEvent) => {
        if (!current()) return;
        failures = 0;
        latest.current.listeners[name]?.(event);
      };
      for (const name of Object.keys(latest.current.listeners)) {
        if (name === 'message') es.onmessage = deliver(name);
        else es.addEventListener(name, deliver(name) as EventListener);
      }
      es.onopen = () => {
        if (!current()) return;
        healthyTimer = setTimeout(() => {
          failures = 0;
        }, STREAM_HEALTHY_AFTER_MS);
        latest.current.onOpen();
      };
      // Close on every error so the browser's own reconnect, which keeps the
      // original cursor, never runs; the next attempt resumes from the newest.
      es.onerror = () => {
        es.close();
        if (!current()) return;
        clearTimeout(healthyTimer);
        source = null;
        if (latest.current.isFinished()) {
          stopped = true;
          latest.current.onEnded();
        } else if (failures >= STREAM_RECONNECT_DELAYS_MS.length) {
          stopped = true;
          latest.current.onExhausted();
        } else {
          reconnectTimer = setTimeout(open, STREAM_RECONNECT_DELAYS_MS[failures]);
          failures += 1;
          latest.current.onReconnecting();
        }
      };
    };

    open();
    return () => {
      stopped = true;
      clearTimeout(reconnectTimer);
      clearTimeout(healthyTimer);
      source?.close();
      source = null;
    };
  }, [enabled, url]);
}
