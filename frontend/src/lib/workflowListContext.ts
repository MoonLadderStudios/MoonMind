export const WORKFLOW_LIST_CONTEXT_RETURN_PARAM = 'returnFromWorkflowDetail';
export const WORKFLOW_LIST_RETURN_FOCUS_INTENT_KEY = 'moonmind.workflowList.returnFocusIntent';

export function markWorkflowListReturnFocusIntent(): void {
  if (typeof window === 'undefined') return;
  try {
    window.sessionStorage.setItem(WORKFLOW_LIST_RETURN_FOCUS_INTENT_KEY, '1');
  } catch {
    // Ignore storage failures; query-marked returns still focus the list.
  }
}

export function consumeWorkflowListReturnFocusIntent(source: URLSearchParams): boolean {
  const hasReturnParam = source.get(WORKFLOW_LIST_CONTEXT_RETURN_PARAM) === '1';
  if (typeof window === 'undefined') return hasReturnParam;
  try {
    const hasStoredIntent = window.sessionStorage.getItem(WORKFLOW_LIST_RETURN_FOCUS_INTENT_KEY) === '1';
    window.sessionStorage.removeItem(WORKFLOW_LIST_RETURN_FOCUS_INTENT_KEY);
    return hasReturnParam || hasStoredIntent;
  } catch {
    return hasReturnParam;
  }
}

const WORKFLOW_LIST_CONTEXT_ALLOWLIST = new Set([
  'source',
  'limit',
  'pageSize',
  'nextPageToken',
  'workflowIdContains',
  'workflowId',
  'stateIn',
  'stateNotIn',
  'state',
  'repoIn',
  'repoNotIn',
  'repoBlank',
  'repoContains',
  'repoExact',
  'repo',
  'integration',
  'providerProfileIdIn',
  'providerProfileIdNotIn',
  'providerProfileIn',
  'providerProfileNotIn',
  'providerProfileStateIn',
  'providerProfileStateNotIn',
  'providerProfileBlank',
  'targetRuntimeIn',
  'targetRuntimeNotIn',
  'targetRuntimeBlank',
  'targetRuntime',
  'targetSkillIn',
  'targetSkillNotIn',
  'targetSkillBlank',
  'titleContains',
  'progressPctFrom',
  'progressPctTo',
  'progressBucketIn',
  'progressBucketNotIn',
  'progressSignalIn',
  'progressSignalNotIn',
  'progressStepTitleContains',
  'progressBlank',
  'scheduledFrom',
  'scheduledTo',
  'scheduledBlank',
  'updatedFrom',
  'updatedTo',
  'createdFrom',
  'createdTo',
  'finishedFrom',
  'finishedTo',
  'finishedBlank',
]);

export function workflowListContextParams(source: URLSearchParams): URLSearchParams {
  const params = new URLSearchParams();
  source.forEach((value, key) => {
    if (WORKFLOW_LIST_CONTEXT_ALLOWLIST.has(key)) {
      params.append(key, value);
    }
  });
  return params;
}

const DATE_BOUND_PARAMS: ReadonlyArray<readonly [string, 'start' | 'end']> = [
  ['scheduledFrom', 'start'],
  ['scheduledTo', 'end'],
  ['updatedFrom', 'start'],
  ['updatedTo', 'end'],
  ['createdFrom', 'start'],
  ['createdTo', 'end'],
  ['finishedFrom', 'start'],
  ['finishedTo', 'end'],
];

function localDayInstant(value: string, bound: 'start' | 'end'): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!match) return value;
  const [year, month, day] = [Number(match[1]), Number(match[2]) - 1, Number(match[3])];
  const instant =
    bound === 'start'
      ? new Date(year, month, day, 0, 0, 0, 0)
      : new Date(year, month, day, 23, 59, 59, 999);
  // Leave impossible dates such as 2026-02-31 for the server to reject.
  if (instant.getFullYear() !== year || instant.getMonth() !== month || instant.getDate() !== day) {
    return value;
  }
  // The server ends a bare-date day at .999999; keep the same precision.
  return bound === 'start' ? instant.toISOString() : instant.toISOString().replace(/Z$/, '999Z');
}

// The date filters pick a day in the operator's timezone, matching the
// timestamps rows show, but the server reads a bare date as a UTC day. API
// requests therefore carry that local day's first and last instants, while the
// page URL and date inputs keep YYYY-MM-DD.
export function withLocalDayInstants(source: URLSearchParams): URLSearchParams {
  const params = new URLSearchParams(source);
  for (const [key, bound] of DATE_BOUND_PARAMS) {
    const value = params.get(key);
    if (value) params.set(key, localDayInstant(value.trim(), bound));
  }
  return params;
}

export function workflowListApiQueryFromContext(source: URLSearchParams): string {
  const pageSize = source.get('limit') || source.get('pageSize') || '25';
  const safe = withLocalDayInstants(workflowListContextParams(source));
  const params = new URLSearchParams();
  params.set('source', safe.get('source') || 'temporal');
  params.set('pageSize', pageSize);
  safe.forEach((value, key) => {
    if (key !== 'source' && key !== 'limit' && key !== 'pageSize') {
      params.append(key, value);
    }
  });
  return params.toString();
}

export function workflowDetailHref(workflowId: string, source: URLSearchParams): string {
  const params = workflowListContextParams(source);
  if (!params.has('source')) {
    params.set('source', 'temporal');
  }
  const query = params.toString();
  return `/workflows/${encodeURIComponent(workflowId)}${query ? `?${query}` : ''}`;
}

export function workflowListHrefFromContext(
  source: URLSearchParams,
  options: { markDetailReturn?: boolean } = {},
): string {
  const params = workflowListContextParams(source);
  params.delete('source');
  const pageSize = params.get('pageSize');
  if (!params.has('limit') && pageSize) {
    params.set('limit', pageSize);
  }
  params.delete('pageSize');
  if (options.markDetailReturn) {
    params.delete('nextPageToken');
  }
  if (options.markDetailReturn && params.toString()) {
    params.set(WORKFLOW_LIST_CONTEXT_RETURN_PARAM, '1');
  }
  const query = params.toString();
  return query ? `/workflows?${query}` : '/workflows';
}
