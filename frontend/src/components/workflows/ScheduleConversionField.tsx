import { useEffect, useRef, useState, type KeyboardEvent } from 'react';
import { Button } from '../Button';
import { fetchApiResponse, getErrorStatus } from '../../lib/api/client';
import { newRequestId } from '../../lib/requestId';
import { formatWorkflowStatusLabel, resolveWorkflowDisplayStatus } from '../../status/workflowStatus';

const MAX_SCHEDULE_TEXT = 1000;

type ConversionStatus =
  | 'ok'
  | 'needs_clarification'
  | 'unsupported'
  | 'pending'
  | 'failed'
  | 'unavailable';

type ConversionResponse = {
  status: ConversionStatus;
  cron?: string | null;
  timezone?: string | null;
  question?: string | null;
  reason?: string | null;
  message?: string | null;
  deadlineSeconds?: number | null;
  execution?: {
    workflowId?: string;
    detailHref?: string;
    state?: string | null;
    status?: string | null;
    waitingReason?: string | null;
  } | null;
};

type ConversionView =
  | { kind: 'idle' }
  | { kind: 'pending'; href: string | null; detail?: string | null }
  | { kind: 'done'; text: string; href: string | null }
  | { kind: 'error'; text: string; href: string | null };

function helperHref(response: ConversionResponse): string | null {
  const execution = response.execution;
  if (!execution) return null;
  if (execution.detailHref) return execution.detailHref;
  return execution.workflowId ? `/workflows/${encodeURIComponent(execution.workflowId)}` : null;
}

// Where the helper run is, such as waiting for capacity or a cold start.
function pendingDetail(response: ConversionResponse): string | null {
  const execution = response.execution;
  if (!execution) return null;
  const key = resolveWorkflowDisplayStatus(execution.state, execution.status);
  const label = key ? formatWorkflowStatusLabel(key, '') : '';
  const reason = execution.waitingReason?.trim() || '';
  if (label && reason) return `${label}: ${reason}.`;
  return label || reason ? `${label || reason}.` : null;
}

function sleep(milliseconds: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

/**
 * Natural-language input that fills a schedule's cron and timezone on Convert.
 *
 * Conversion runs only when asked, through one small helper workflow; it
 * never saves, enables or runs the schedule. A result that arrives after the
 * text, timezone or Provider Profile changed is ignored, and an unusable
 * answer leaves the draft untouched.
 */
export function ScheduleConversionField({
  executionsEndpoint,
  timezone,
  profileId,
  onConverted,
  pollIntervalMs = 2000,
}: {
  /** The executions collection, such as `/api/executions`. */
  executionsEndpoint: string;
  timezone: string;
  profileId?: string | null;
  onConverted: (cron: string, timezone: string) => void;
  pollIntervalMs?: number;
}) {
  const [text, setText] = useState('');
  const [view, setView] = useState<ConversionView>({ kind: 'idle' });
  const revision = `${text}\u0000${timezone}\u0000${profileId ?? ''}`;
  // One request id per Convert action; a retry after a lost reply resends it
  // so the server reattaches to the same helper run.
  const pendingAction = useRef<{ revision: string; requestId: string } | null>(null);
  const activeRevision = useRef(revision);
  const onConvertedRef = useRef(onConverted);
  onConvertedRef.current = onConverted;

  useEffect(() => {
    activeRevision.current = revision;
    setView((current) => (current.kind === 'pending' ? { kind: 'idle' } : current));
  }, [revision]);
  useEffect(() => () => {
    activeRevision.current = '';
  }, []);

  const base = executionsEndpoint.replace(/\/+$/, '');
  const current = () => activeRevision.current === revision;

  function settle(response: ConversionResponse, knownHref: string | null = null) {
    const href = helperHref(response) ?? knownHref;
    pendingAction.current = null;
    if (response.status === 'ok' && response.cron && response.timezone) {
      onConvertedRef.current(response.cron, response.timezone);
      setView({ kind: 'done', text: 'Converted. Review the cron expression before saving.', href });
    } else if (response.status === 'needs_clarification') {
      setView({ kind: 'error', text: response.question || 'Describe the schedule more precisely.', href });
    } else if (response.status === 'unsupported') {
      setView({ kind: 'error', text: response.reason || 'Cron cannot express this schedule exactly.', href });
    } else {
      setView({ kind: 'error', text: response.message || 'Conversion failed.', href });
    }
  }

  async function poll(workflowId: string, deadlineSeconds: number, href: string | null) {
    const resultUrl = `${base}/${encodeURIComponent(workflowId)}/schedule-conversion`;
    const deadline = Date.now() + deadlineSeconds * 1000;
    let first = true;
    while (current()) {
      if (!first) await sleep(pollIntervalMs);
      first = false;
      if (!current()) return;
      if (Date.now() > deadline) {
        try {
          await fetchApiResponse(`${base}/${encodeURIComponent(workflowId)}/cancel`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ reason: 'Schedule conversion took too long.' }),
          });
        } catch {
          // The helper keeps its own budget; the message below still applies.
        }
        if (!current()) return;
        pendingAction.current = null;
        setView({
          kind: 'error',
          text: 'Conversion took too long and was canceled. Enter the cron expression manually or try again.',
          href: `/workflows/${encodeURIComponent(workflowId)}`,
        });
        return;
      }
      let response: ConversionResponse;
      try {
        response = (await (await fetchApiResponse(resultUrl, undefined, 'Conversion result is unavailable.')).json()) as ConversionResponse;
      } catch (error) {
        const status = getErrorStatus(error);
        if (status === null || status >= 500 || status === 408 || status === 429) {
          // A lost or transient read is retried on the next poll, within the deadline.
          continue;
        }
        if (!current()) return;
        pendingAction.current = null;
        setView({ kind: 'error', text: error instanceof Error ? error.message : 'Conversion result is unavailable.', href });
        return;
      }
      if (!current()) return;
      if (response.status !== 'pending') {
        settle(response, href);
        return;
      }
      setView({ kind: 'pending', href, detail: pendingDetail(response) });
    }
  }

  async function convert() {
    const description = text.trim();
    if (!description || view.kind === 'pending') return;
    const action =
      pendingAction.current?.revision === revision
        ? pendingAction.current
        : { revision, requestId: newRequestId() };
    pendingAction.current = action;
    setView({ kind: 'pending', href: null });
    let response: ConversionResponse;
    try {
      response = (await (
        await fetchApiResponse(
          `${base}/schedule-conversions`,
          {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              requestId: action.requestId,
              text: description,
              timezone: timezone.trim(),
              ...(profileId ? { profileId } : {}),
            }),
          },
          'Conversion could not start.',
        )
      ).json()) as ConversionResponse;
    } catch (error) {
      if (!current()) return;
      setView({
        kind: 'error',
        text: error instanceof Error && error.message ? error.message : 'Conversion could not start.',
        href: null,
      });
      return;
    }
    if (!current()) return;
    if (response.status !== 'pending') {
      settle(response);
      return;
    }
    const href = helperHref(response);
    setView({ kind: 'pending', href, detail: pendingDetail(response) });
    const workflowId = response.execution?.workflowId;
    if (workflowId) await poll(workflowId, response.deadlineSeconds || 900, href);
  }

  function onKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key !== 'Enter') return;
    // Enter converts; it must never submit the surrounding schedule form.
    event.preventDefault();
    void convert();
  }

  const pending = view.kind === 'pending';
  return (
    <div className="stack schedule-conversion">
      <label>
        Describe the schedule
        <input
          name="scheduleDescription"
          value={text}
          maxLength={MAX_SCHEDULE_TEXT}
          placeholder="Every weekday at 9am"
          onChange={(event) => setText(event.currentTarget.value)}
          onKeyDown={onKeyDown}
        />
      </label>
      <div>
        <Button
          size="sm"
          onClick={() => void convert()}
          disabled={pending || !text.trim()}
        >
          Convert to cron
        </Button>
      </div>
      <p className="small" role="status" aria-live="polite">
        {view.kind === 'pending' ? `Converting… ${view.detail ? `${view.detail} ` : ''}` : null}
        {view.kind === 'done' || view.kind === 'error' ? `${view.text} ` : null}
        {view.kind !== 'idle' && view.href ? <a href={view.href}>Open the conversion run</a> : null}
      </p>
    </div>
  );
}
