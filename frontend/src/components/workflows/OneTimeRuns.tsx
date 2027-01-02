import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import { z } from 'zod';

import { Button } from '../Button';
import { DashboardActionDialog } from '../DashboardActionDialog';
import { fetchApiResponse } from '../../lib/api/client';

const oneTimeRunSchema = z.object({
  workflowId: z.string(),
  title: z.string(),
  detailHref: z.string(),
  state: z.string(),
  scheduledFor: z.string().nullable().optional(),
  waitingReason: z.string().nullable().optional(),
  canCancel: z.boolean().optional(),
});

const pageSchema = z.object({
  items: z.array(oneTimeRunSchema),
  nextPageToken: z.string().nullable().optional(),
});

type OneTimeRun = z.infer<typeof oneTimeRunSchema>;

async function loadOneTimeRuns(apiBase: string, signal: AbortSignal): Promise<OneTimeRun[]> {
  const pending = new Map<string, OneTimeRun>();
  const traversed = new Set<string>();
  let token: string | null = null;
  do {
    const params = new URLSearchParams({
      stateIn: 'scheduled',
      excludeScheduleRuns: 'true',
      pageSize: '200',
    });
    if (token) params.set('nextPageToken', token);
    const response = await fetchApiResponse(
      `${apiBase}/executions?${params}`, { credentials: 'include', signal },
      'One-time runs',
    );
    const page = pageSchema.parse(await response.json());
    for (const item of page.items) {
      if (item.state === 'scheduled' && item.scheduledFor && Number.isFinite(Date.parse(item.scheduledFor))) {
        pending.set(item.workflowId, item);
      } else {
        pending.delete(item.workflowId);
      }
    }
    token = page.nextPageToken || null;
    if (token && traversed.has(token)) throw new Error('Repeated execution page cursor');
    if (token) traversed.add(token);
  } while (token);
  return Array.from(pending.values()).sort(
    (a,b) => Date.parse(a.scheduledFor!) - Date.parse(b.scheduledFor!) ||
      a.workflowId.localeCompare(b.workflowId),
  );
}

export function OneTimeRuns({ apiBase }: { apiBase: string }) {
  const queryClient = useQueryClient();
  const queryKey = ['one-time-runs', apiBase] as const;
  const query = useQuery({
    queryKey,
    queryFn: ({ signal }) => loadOneTimeRuns(apiBase, signal),
    refetchInterval: 10_000,
  });
  const [confirm, setConfirm] = useState<OneTimeRun | null>(null);
  const cancel = useMutation({
    mutationFn: async (workflowId: string) => {
      const response = await fetchApiResponse(
        `${apiBase}/executions/${encodeURIComponent(workflowId)}/cancel`,
        {
          method: 'POST', credentials: 'include',
          headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
          body: JSON.stringify({ action: 'cancel', graceful: true }),
        },
        'Cancel workflow',
      );
      return response.json();
    },
    onSuccess: async () => {
      setConfirm(null);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey }),
        queryClient.invalidateQueries({ queryKey: ['workflow-list'] }),
      ]);
    },
  });
  const rows = query.data || [];
  const current = rows.find((row) => row.workflowId === confirm?.workflowId);

  if (query.isError) {
    return <div role="alert" className="schedules-error">
      One-time runs unavailable. <Button variant="ghost" type="button" onClick={() => void query.refetch()}>Retry</Button>
    </div>;
  }
  if (!rows.length) return null;

  return <>
    <section className="one-time-runs stack" aria-labelledby="one-time-runs-heading">
      <h2 id="one-time-runs-heading">One-time runs</h2>
      <ul className="one-time-runs-list">
        {rows.map((row) => <li key={row.workflowId} className="one-time-run">
          <a href={row.detailHref}>{row.title}</a>
          <time dateTime={row.scheduledFor!}>{new Date(row.scheduledFor!).toLocaleString()}</time>
          {row.waitingReason === 'operator_paused' && <span>Paused</span>}
          <Button variant="secondary" type="button" disabled={!row.canCancel || cancel.isPending}
            aria-label={`Cancel ${row.title}`}
            onClick={() => { cancel.reset(); setConfirm(row); }}>Cancel</Button>
        </li>)}
      </ul>
    </section>
    <h2>Recurring schedules</h2>
    {confirm && <DashboardActionDialog
      open title="Cancel workflow?" subject={confirm.title} compactId={confirm.workflowId}
      consequence="The workflow stops gracefully and ends as canceled. This cannot be undone."
      confirmLabel={cancel.isPending ? 'Canceling' : 'Cancel workflow'}
      cancelLabel="Go back" danger confirmPending={cancel.isPending}
      disabledReason={current?.canCancel ? null : 'Workflow is no longer waiting or cannot be canceled.'}
      error={cancel.isError ? String(cancel.error instanceof Error ? cancel.error.message : cancel.error) : null}
      onCancel={() => setConfirm(null)}
      onConfirm={() => { if (current?.canCancel) cancel.mutate(confirm.workflowId); }}
    />}
  </>;
}
