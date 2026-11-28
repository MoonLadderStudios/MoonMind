import { Button } from '../components/Button';
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useInfiniteQuery, useQuery, useQueryClient, type InfiniteData } from '@tanstack/react-query';
import { z } from 'zod';

import { BootPayload } from '../boot/parseBootPayload';
import { navigateTo } from '../lib/navigation';
import { responseError } from '../lib/api/client';
import { usePublishVisibleCollectionItems } from '../lib/visibleCollectionItems';
import { RouterSearchListener } from '../components/RouterSearchListener';
import { formatRuntimeLabel, formatStatusLabel } from '../utils/formatters';
import { WorkflowLifecycleStatusPill } from '../components/ExecutionStatusPill';
import { WORKFLOW_OBJECTIVE_OUTCOMES, resolveWorkflowDisplayStatus } from '../status/workflowStatus';
import { LoadingPlaceholder } from '../components/dashboard/LoadingPlaceholder';
import { useDocumentTitle } from '../components/dashboard/PageHeader';
import { PageSizeSelector, parsePageSize } from '../components/PageSizeSelector';
import {
  WorkflowColumnFilterButton,
  WorkflowColumnHeader,
} from '../components/WorkflowColumnHeader';
import { WorkflowRowActionsMenu } from '../components/WorkflowRowActionsMenu';
import {
  WORKFLOW_LIST_CONTEXT_RETURN_PARAM,
  consumeWorkflowListReturnFocusIntent,
  workflowDetailHref,
} from '../lib/workflowListContext';
import {
  buildWorkflowListQueryKey,
  buildWorkflowListQueryParams,
  workflowListQueryString,
} from '../lib/workflowListQuery';
import {
  TOGGLEABLE_WORKFLOW_LIST_COLUMNS,
  readDashboardPreferences,
  resetDashboardPreferences,
  updateDashboardPreferences,
  type ToggleableWorkflowListColumn,
  type WorkflowListDensity,
} from '../utils/dashboardPreferences';

const POLL_MS_DEFAULT = 5000;

// MM-954: the workflow list uses cursor pagination and sorts only the rows on the
// currently loaded page (client-side). This notice keeps the UI honest about that
// scope instead of implying a global server-side sort across the full result set.
const CURRENT_PAGE_SORT_NOTICE = 'Sorting applies to the current page only.';

type ListDashboardConfig = {
  pollIntervalsMs?: { list?: number };
  features?: {
    temporalDashboard?: {
      actionsEnabled?: boolean;
      temporalWorkflowEditing?: boolean;
      temporalTaskEditing?: boolean;
    };
  };
};

const TEMPORAL_STATUSES = [
  'scheduled',
  'initializing',
  'waiting_on_dependencies',
  'planning',
  'awaiting_slot',
  'executing',
  'awaiting_external',
  'intervention_requested',
  'finalizing',
  'no_commit',
  'completed',
  'failed',
  'canceled',
] as const;
// MoonLadderStudios/MoonMind#4640: recorded Provider Profile absence states.
// They are typed separately from stable Provider Profile IDs in URLs, chips,
// and facets; `not_recorded` covers records that predate the projection.
const PROVIDER_PROFILE_ABSENCE_STATES = ['pending', 'not_recorded', 'not_applicable'] as const;
type ProviderProfileAbsenceState = (typeof PROVIDER_PROFILE_ABSENCE_STATES)[number];
const PROVIDER_PROFILE_STATE_LABELS: Record<ProviderProfileAbsenceState, string> = {
  pending: 'Pending selection',
  not_recorded: 'Not recorded',
  not_applicable: 'Not applicable',
};
const TASK_WORKFLOW_TYPE = 'MoonMind.UserWorkflow';
const TASK_ENTRY = 'user_workflow';

const TIMESTAMP_SORT_FIELDS = new Set(['updatedAt', 'scheduledFor', 'createdAt', 'closedAt']);
const PROGRESS_BUCKET_OPTIONS = ['not_started', 'in_progress', 'complete'] as const;
const PROGRESS_SIGNAL_OPTIONS = [
  'executing',
  'awaiting_external',
  'reviewing',
  'has_failed_steps',
  'has_skipped_steps',
  'has_canceled_steps',
] as const;
const UPDATED_AT_SORT_BUCKET_MS = 60_000;
type FilterField =
  | 'workflowId'
  | 'status'
  | 'progress'
  | 'repository'
  | 'providerProfile'
  | 'targetRuntime'
  | 'targetSkill'
  | 'title'
  | 'scheduledFor'
  | 'updatedAt'
  | 'createdAt'
  | 'closedAt';

// Matches the 768px breakpoint that switches dashboard.css between the mobile
// card list and the desktop table. Above it, the table headers carry the
// per-column filters and the "View options" control, so the results header row
// (Filters trigger + chips) is not rendered.
const DESKTOP_MEDIA_QUERY = '(min-width: 768px)';

// Scan-first desktop columns, ordered left-to-right. `field` is the sort/identity
// key and `sortable` controls whether the header renders a sort button or a static
// label. Workflow title leads as the primary anchor; raw/debug identifiers move
// out of the default table.
type TableColumnDef = {
  field: string;
  label: string;
  sortable: boolean;
  colClassName: string;
};
const TABLE_COLUMNS: TableColumnDef[] = [
  { field: 'title', label: 'Workflow', sortable: true, colClassName: 'queue-table-column-workflow' },
  { field: 'status', label: 'Status', sortable: true, colClassName: 'queue-table-column-status' },
  { field: 'progress', label: 'Progress', sortable: true, colClassName: 'queue-table-column-progress' },
  { field: 'repository', label: 'Repo', sortable: true, colClassName: 'queue-table-column-repository' },
  {
    field: 'providerProfile',
    label: 'Provider Profile',
    sortable: true,
    colClassName: 'queue-table-column-provider-profile',
  },
  { field: 'updatedAt', label: 'Updated', sortable: true, colClassName: 'queue-table-column-date' },
];
const TABLE_COLUMN_FILTER_FIELDS: Partial<Record<string, FilterField>> = {
  title: 'title',
  status: 'status',
  progress: 'progress',
  repository: 'repository',
  providerProfile: 'providerProfile',
  updatedAt: 'updatedAt',
};

// All filterable columns. This is the durable filter data model and feeds the
// advanced filter drawer sections and the active filter chips.
const FILTER_FIELDS = [
  ['workflowId', 'ID'],
  ['title', 'Title'],
  ['status', 'Status'],
  ['progress', 'Progress'],
  ['repository', 'Repo'],
  ['providerProfile', 'Provider Profile'],
  // Legacy runtime URL constraints stay visible and removable while
  // `targetRuntime*` query parameters remain supported; they are never
  // translated into Provider Profile IDs. Exit: remove with those parameters.
  ['targetRuntime', 'Legacy runtime'],
  ['targetSkill', 'Skill'],
  ['updatedAt', 'Updated'],
  ['scheduledFor', 'Scheduled'],
  ['createdAt', 'Created'],
  ['closedAt', 'Finished'],
] as const;
type FilterColumn = (typeof FILTER_FIELDS)[number];
const ACTIVE_FILTER_FIELDS = new Set<FilterField>([
  'workflowId',
  'status',
  'progress',
  'repository',
  'providerProfile',
  'targetRuntime',
  'targetSkill',
  'title',
  'updatedAt',
  'scheduledFor',
  'createdAt',
  'closedAt',
]);
// Advanced filter drawer field order. The drawer groups the precise
// include/exclude/date/blank filters that previously lived in every desktop
// table header. Labels match the column labels so chips, sections, and the
// underlying filter state share one vocabulary.
const DRAWER_FILTER_FIELDS: Array<[FilterField, string]> = [
  ['workflowId', 'ID'],
  ['title', 'Title'],
  ['status', 'Status'],
  ['progress', 'Progress'],
  ['repository', 'Repo'],
  ['providerProfile', 'Provider Profile'],
  // Legacy runtime URL constraints stay visible and removable while
  // `targetRuntime*` query parameters remain supported; they are never
  // translated into Provider Profile IDs. Exit: remove with those parameters.
  ['targetRuntime', 'Legacy runtime'],
  ['targetSkill', 'Skill'],
  ['updatedAt', 'Updated'],
  ['scheduledFor', 'Scheduled'],
  ['createdAt', 'Created'],
  ['closedAt', 'Finished'],
];
function isFilterField(field: string): field is FilterField {
  return ACTIVE_FILTER_FIELDS.has(field as FilterField);
}
type ValueFilter = { mode: 'include' | 'exclude'; values: string[]; blank?: 'include' | 'exclude' | '' };
// IDs and absence states remain distinct. Include ORs its selections together;
// exclude rejects any selected member. Mode only chooses which side to edit.
type ProviderProfileSelection = {
  values: string[];
  states: ProviderProfileAbsenceState[];
};
type ProviderProfileFilter = {
  mode: 'include' | 'exclude';
  include: ProviderProfileSelection;
  exclude: ProviderProfileSelection;
};
type RepositoryFilter = ValueFilter & { exactText?: string };
type TextFilter = { contains?: string };
type DateFilter = { from?: string; to?: string; blank?: 'include' | 'exclude' | '' };
type ProgressBucket = (typeof PROGRESS_BUCKET_OPTIONS)[number];
type ProgressSignal = (typeof PROGRESS_SIGNAL_OPTIONS)[number];
type ProgressFilter = {
  pctFrom?: string;
  pctTo?: string;
  bucketIn: ProgressBucket[];
  bucketNotIn: ProgressBucket[];
  signalIn: ProgressSignal[];
  signalNotIn: ProgressSignal[];
  stepTitleContains?: string;
  blank?: 'include' | 'exclude' | '';
};
type ColumnFilters = {
  workflowId: TextFilter;
  status: ValueFilter;
  progress: ProgressFilter;
  repository: RepositoryFilter;
  providerProfile: ProviderProfileFilter;
  targetRuntime: ValueFilter;
  targetSkill: ValueFilter;
  title: TextFilter;
  updatedAt: DateFilter;
  scheduledFor: DateFilter;
  createdAt: DateFilter;
  closedAt: DateFilter;
};

const ProviderProfileSummarySchema = z.object({
  selectionState: z.enum(['recorded', 'pending', 'not_recorded', 'not_applicable']),
  profiles: z
    .array(
      z.object({
        id: z.string(),
        label: z.string().nullable().optional(),
        harness: z.string().nullable().optional(),
      }),
    )
    .optional()
    .default([]),
  profileCount: z.number().optional(),
});

type ProviderProfileSummary = z.infer<typeof ProviderProfileSummarySchema>;

const ExecutionRowSchema = z
  .object({
    taskId: z.string().optional(),
    workflowId: z.string().optional(),
    source: z.string(),
    workflowType: z.string().optional(),
    repository: z.string().nullable().optional(),
    integration: z.string().nullable().optional(),
    targetRuntime: z.string().nullable().optional(),
    agentRequired: z.boolean().nullable().optional(),
    // A malformed summary degrades to "unavailable" instead of failing the page.
    providerProfile: ProviderProfileSummarySchema.nullable().optional().catch(undefined),
    targetSkill: z.string().nullable().optional(),
    taskSkills: z.array(z.string()).nullable().optional(),
    title: z.string(),
    status: z.string(),
    completionDisposition: z.string().nullable().optional(),
    objectiveOutcome: z.enum(WORKFLOW_OBJECTIVE_OUTCOMES).nullable().optional().catch(undefined),
    state: z.string(),
    rawState: z.string().optional(),
    temporalStatus: z.string().optional(),
    scheduledFor: z.string().nullable().optional(),
    closedAt: z.string().nullable().optional(),
    createdAt: z.string(),
    queuedAt: z.string().nullable().optional(),
    updatedAt: z.string().nullable().optional(),
    entry: z.string().optional(),
    dependsOn: z.array(z.string()).optional(),
    blockedOnDependencies: z.boolean().optional(),
    attentionRequired: z.boolean().optional(),
    progress: z
      .object({
        total: z.number().nullable().optional(),
        pending: z.number().nullable().optional(),
        ready: z.number().nullable().optional(),
        executing: z.number().nullable().optional(),
        running: z.number().nullable().optional(),
        awaitingExternal: z.number().nullable().optional(),
        reviewing: z.number().nullable().optional(),
        completed: z.number().nullable().optional(),
        succeeded: z.number().nullable().optional(),
        failed: z.number().nullable().optional(),
        skipped: z.number().nullable().optional(),
        canceled: z.number().nullable().optional(),
        currentStepTitle: z.string().nullable().optional(),
        updatedAt: z.string().nullable().optional(),
      })
      .nullable()
      .optional(),
  })
  .strip();

const ExecutionListResponseSchema = z.object({
  items: z.array(ExecutionRowSchema),
  nextPageToken: z.string().nullable().optional(),
  count: z.number().nullable().optional(),
  countMode: z.string().optional(),
});

type ExecutionRow = z.infer<typeof ExecutionRowSchema>;

function normalizeProgressSignalValue(value: string): ProgressSignal | null {
  const normalized = value === 'running' ? 'executing' : value;
  return (PROGRESS_SIGNAL_OPTIONS as readonly string[]).includes(normalized)
    ? (normalized as ProgressSignal)
    : null;
}

function rowWorkflowId(row: ExecutionRow): string {
  return row.workflowId || row.taskId || '';
}

type ProviderProfileRef = { id: string; label?: string | null | undefined };

type ProviderProfileDisplay = {
  primary: string;
  secondary?: string | undefined;
  title: string;
  // Recorded profiles sort before absence states, then unavailable rows.
  sortRank: number;
  sortKey: string;
  tieBreakId: string;
};

// Labels shared by distinct stable IDs get a compact ID suffix so equal names
// never collapse different accounts.
function providerProfileLabel(
  profile: ProviderProfileRef,
  ambiguousLabels: ReadonlySet<string>,
): string {
  const label = (profile.label || '').trim();
  if (!label) return profile.id;
  return ambiguousLabels.has(label) ? `${label} · ${profile.id}` : label;
}

function providerProfileDisplay(
  summary: ProviderProfileSummary | null | undefined,
  ambiguousLabels: ReadonlySet<string>,
  agentRequired?: boolean | null,
): ProviderProfileDisplay {
  if (!summary || (summary.selectionState === 'recorded' && !summary.profiles.length)) {
    return {
      primary: 'Unavailable',
      title: 'Provider Profile information is unavailable for this row.',
      sortRank: 2,
      sortKey: 'unavailable',
      tieBreakId: '',
    };
  }
  if (summary.selectionState !== 'recorded') {
    const label = PROVIDER_PROFILE_STATE_LABELS[summary.selectionState];
    return { primary: label, title: label, sortRank: 1, sortKey: label.toLowerCase(), tieBreakId: '' };
  }
  const first = summary.profiles[0]!;
  const firstLabel = providerProfileLabel(first, ambiguousLabels);
  const describe = summary.profiles
    .map((profile) => {
      const label = providerProfileLabel(profile, ambiguousLabels);
      return label === profile.id ? label : `${label} (${profile.id})`;
    })
    .join(', ');
  const total = Math.max(summary.profileCount ?? 0, summary.profiles.length);
  if (total > 1) {
    const hidden = total - 1;
    return {
      primary: 'Multiple profiles',
      secondary: `${firstLabel} +${hidden}${agentRequired === false ? ' · Not used · native tools' : ''}`,
      title: `${agentRequired === false ? 'Unused agent configuration' : 'Multiple profiles'}: ${describe}${total > summary.profiles.length ? ' and more' : ''}`,
      sortRank: 0,
      sortKey: `multiple profiles ${firstLabel.toLowerCase()}`,
      tieBreakId: first.id,
    };
  }
  const harness = (first.harness || '').trim();
  return {
    primary: firstLabel,
    secondary: agentRequired === false ? 'Not used · native tools' : harness ? `Harness: ${harness}` : undefined,
    title: agentRequired === false
      ? `Unused agent configuration: ${describe}. This workflow runs native tools.`
      : describe + (harness ? ` · Harness: ${harness}` : ''),
    sortRank: 0,
    sortKey: firstLabel.toLowerCase(),
    tieBreakId: first.id,
  };
}

function ambiguousProviderProfileLabels(
  entries: ProviderProfileRef[],
): Set<string> {
  const idsByLabel = new Map<string, Set<string>>();
  for (const entry of entries) {
    const label = (entry.label || '').trim();
    if (!label) continue;
    const ids = idsByLabel.get(label) ?? new Set<string>();
    ids.add(entry.id);
    idsByLabel.set(label, ids);
  }
  return new Set(
    Array.from(idsByLabel.entries())
      .filter(([, ids]) => ids.size > 1)
      .map(([label]) => label),
  );
}

function ProviderProfileValue({ display }: { display: ProviderProfileDisplay }) {
  return (
    <span className="workflow-list-provider-profile" title={display.title}>
      <span>{display.primary}</span>
      {display.secondary ? (
        <span className="workflow-list-status-supplement small">{display.secondary}</span>
      ) : null}
    </span>
  );
}

function emptyProgressFilter(): ProgressFilter {
  return {
    pctFrom: '',
    pctTo: '',
    bucketIn: [],
    bucketNotIn: [],
    signalIn: [],
    signalNotIn: [],
    stepTitleContains: '',
    blank: '',
  };
}

const FacetItemSchema = z.object({
  value: z.string(),
  label: z.string(),
  count: z.number(),
});

const ExecutionFacetResponseSchema = z.object({
  facet: z.enum([
    'status',
    'providerProfile',
    'targetRuntime',
    'targetSkill',
    'repository',
    'integration',
  ]),
  items: z.array(FacetItemSchema),
  stateItems: z.array(FacetItemSchema).nullable().optional(),
  blankCount: z.number().nullable().optional(),
  countMode: z.string().optional(),
  truncated: z.boolean().optional(),
  nextPageToken: z.string().nullable().optional(),
  source: z.string().optional(),
});

type ExecutionFacetResponse = z.infer<typeof ExecutionFacetResponseSchema>;

function readListDashboardConfig(payload: BootPayload): ListDashboardConfig | undefined {
  const raw = payload.initialData as { dashboardConfig?: ListDashboardConfig } | undefined;
  return raw?.dashboardConfig;
}

function formatWhen(iso: string | null | undefined): string {
  if (!iso) return '—';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString(undefined, {
    year: '2-digit',
    month: 'numeric',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
    second: '2-digit',
  });
}

function hasUnsupportedWorkflowScopeState(params: URLSearchParams): boolean {
  const scope = (params.get('scope') || '').trim().toLowerCase();
  const workflowType = (params.get('workflowType') || '').trim();
  const entry = (params.get('entry') || '').trim().toLowerCase();
  return Boolean(
    scope ||
      (workflowType && workflowType !== TASK_WORKFLOW_TYPE) ||
      (entry && entry !== TASK_ENTRY),
  );
}

function dependencyListSummary(row: ExecutionRow): string {
  const blocked = Boolean(
    row.blockedOnDependencies ||
      String(row.rawState || row.state || '').toLowerCase() === 'waiting_on_dependencies',
  );
  if (!blocked) return '';
  const count = row.dependsOn?.length || 0;
  if (count <= 0) return 'Blocked on dependencies';
  return `Blocked by ${count} prerequisite${count === 1 ? '' : 's'}`;
}

function interventionListSummary(row: ExecutionRow): string {
  const state = String(row.rawState || row.state || row.status || '').toLowerCase();
  if (row.attentionRequired || state === 'intervention_requested') {
    return 'Intervention requested';
  }
  return '';
}

function statusSupplementItems(row: ExecutionRow): string[] {
  const items: string[] = [];
  const intervention = interventionListSummary(row);
  if (intervention) items.push(intervention);
  const deps = dependencyListSummary(row);
  if (deps) items.push(deps);
  return items;
}

const TERMINAL_UPDATED_AT_FALLBACK_STATES = new Set(['completed', 'failed', 'canceled', 'cancelled', 'succeeded']);

function rowLifecycleState(row: ExecutionRow): string {
  return String(row.rawState || row.state || row.status || '').toLowerCase();
}

function laterTimestamp(preferred: string | null | undefined, fallback: string): string {
  if (!preferred) return fallback;
  const preferredMs = Date.parse(preferred);
  const fallbackMs = Date.parse(fallback);
  if (Number.isNaN(preferredMs)) return fallback;
  if (Number.isNaN(fallbackMs)) return preferred;
  return preferredMs >= fallbackMs ? preferred : fallback;
}

function formatProgress(row: ExecutionRow): { text: string; title?: string } {
  const progress = row.progress;
  const total = progress?.total ?? 0;
  if (!progress || total <= 0) return { text: '—' };
  const completed = progress.completed ?? progress.succeeded ?? 0;
  const currentStepTitle = (progress.currentStepTitle || '').trim();
  const state = String(row.rawState || row.state || row.status || '').toLowerCase();
  const isCompleted = state === 'completed' || state === 'succeeded';
  const isFailed = state === 'failed';

  if (isCompleted) {
    return { text: `${completed}/${total} complete` };
  }
  if (isFailed && currentStepTitle) {
    return {
      text: `${completed}/${total} · Failed at ${currentStepTitle}`,
      title: currentStepTitle,
    };
  }
  if (currentStepTitle) {
    return { text: `${completed}/${total} · ${currentStepTitle}`, title: currentStepTitle };
  }
  return { text: `${completed}/${total}` };
}

function progressTotal(row: ExecutionRow): number {
  return row.progress?.total ?? 0;
}

function progressSucceeded(row: ExecutionRow): number {
  return row.progress?.completed ?? row.progress?.succeeded ?? 0;
}

function progressPct(row: ExecutionRow): number | null {
  const total = progressTotal(row);
  if (!row.progress || total <= 0) return null;
  const succeeded = progressSucceeded(row);
  return Math.min(100, Math.max(0, (succeeded / total) * 100));
}

function progressBucket(row: ExecutionRow): ProgressBucket | null {
  const progress = row.progress;
  const total = progressTotal(row);
  if (!progress || total <= 0) return null;
  const succeeded = progressSucceeded(row);
  if (succeeded >= total) return 'complete';
  const active =
    (progress.executing ?? progress.running ?? 0) > 0 ||
    (progress.awaitingExternal ?? 0) > 0 ||
    (progress.reviewing ?? 0) > 0;
  const terminal =
    (progress.failed ?? 0) > 0 ||
    (progress.skipped ?? 0) > 0 ||
    (progress.canceled ?? 0) > 0;
  return succeeded > 0 || active || terminal ? 'in_progress' : 'not_started';
}

function progressSignals(row: ExecutionRow): ProgressSignal[] {
  const progress = row.progress;
  if (!progress) return [];
  const signals: ProgressSignal[] = [];
  if ((progress.executing ?? progress.running ?? 0) > 0) signals.push('executing');
  if ((progress.awaitingExternal ?? 0) > 0) signals.push('awaiting_external');
  if ((progress.reviewing ?? 0) > 0) signals.push('reviewing');
  if ((progress.failed ?? 0) > 0) signals.push('has_failed_steps');
  if ((progress.skipped ?? 0) > 0) signals.push('has_skipped_steps');
  if ((progress.canceled ?? 0) > 0) signals.push('has_canceled_steps');
  return signals;
}

function formatProgressBucket(value: string): string {
  if (value === 'not_started') return 'Not started';
  if (value === 'in_progress') return 'In progress';
  if (value === 'complete') return 'Complete';
  return value;
}

function formatProgressSignal(value: string): string {
  if (value === 'executing') return 'Has executing step';
  if (value === 'awaiting_external') return 'Waiting on external progress';
  if (value === 'reviewing') return 'Reviewing';
  if (value === 'has_failed_steps') return 'Has failed steps';
  if (value === 'has_skipped_steps') return 'Has skipped steps';
  if (value === 'has_canceled_steps') return 'Has canceled steps';
  return value;
}

function parsePercent(value: string | undefined): number | null {
  const trimmed = (value || '').trim();
  if (!trimmed) return null;
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed)) return null;
  return Math.min(100, Math.max(0, parsed));
}

function rowMatchesProgressFilter(row: ExecutionRow, filter: ProgressFilter): boolean {
  const pct = progressPct(row);
  const isBlank = pct === null;
  if (filter.blank === 'include' && !isBlank) return false;
  if (filter.blank === 'exclude' && isBlank) return false;

  const pctFrom = parsePercent(filter.pctFrom);
  const pctTo = parsePercent(filter.pctTo);
  if (pctFrom !== null && (pct === null || pct < pctFrom)) return false;
  if (pctTo !== null && (pct === null || pct > pctTo)) return false;

  if (filter.bucketIn.length > 0) {
    const bucket = progressBucket(row);
    if (!bucket || !filter.bucketIn.includes(bucket)) return false;
  }
  if (filter.bucketNotIn.length > 0) {
    const bucket = progressBucket(row);
    if (bucket && filter.bucketNotIn.includes(bucket)) return false;
  }
  if (filter.signalIn.length > 0) {
    const rowSignals = progressSignals(row);
    if (!filter.signalIn.some((signal) => rowSignals.includes(signal))) return false;
  }
  if (filter.signalNotIn.length > 0) {
    const rowSignals = progressSignals(row);
    if (filter.signalNotIn.some((signal) => rowSignals.includes(signal))) return false;
  }
  const stepNeedle = (filter.stepTitleContains || '').trim().toLowerCase();
  if (stepNeedle) {
    const title = (row.progress?.currentStepTitle || '').toLowerCase();
    if (!title.includes(stepNeedle)) return false;
  }
  return true;
}

function rowUpdatedAt(row: ExecutionRow): string | null | undefined {
  const state = rowLifecycleState(row);
  if (row.closedAt && TERMINAL_UPDATED_AT_FALLBACK_STATES.has(state)) {
    return laterTimestamp(row.updatedAt, row.closedAt);
  }
  if (row.scheduledFor && state === 'scheduled') {
    return laterTimestamp(row.updatedAt, row.scheduledFor);
  }
  return row.updatedAt || row.closedAt || row.scheduledFor || row.createdAt;
}

function rowQueuedAt(row: ExecutionRow): string {
  return row.queuedAt || row.createdAt;
}

const RELATIVE_TIME_UNITS: Array<[string, number]> = [
  ['y', 31536000],
  ['mo', 2592000],
  ['w', 604800],
  ['d', 86400],
  ['h', 3600],
  ['m', 60],
];

function formatRelative(iso: string | null | undefined): string {
  if (!iso) return '—';
  const date = new Date(iso);
  const ms = date.getTime();
  if (Number.isNaN(ms)) return iso;
  const diffSeconds = Math.round((Date.now() - ms) / 1000);
  const absSeconds = Math.abs(diffSeconds);
  if (absSeconds < 45) return 'just now';
  const suffix = diffSeconds >= 0 ? 'ago' : 'from now';
  for (const [label, unitSeconds] of RELATIVE_TIME_UNITS) {
    if (absSeconds >= unitSeconds) {
      return `${Math.floor(absSeconds / unitSeconds)}${label} ${suffix}`;
    }
  }
  return `${absSeconds}s ${suffix}`;
}

function displayTemporalCount(count: number | null | undefined, countMode: string | undefined): string {
  if (typeof count !== 'number') {
    return '';
  }
  return countMode && countMode !== 'exact' ? `${count} (${countMode})` : String(count);
}

function sortRows(
  rows: ExecutionRow[],
  field: string,
  direction: 'asc' | 'desc',
  ambiguousLabels: ReadonlySet<string> = new Set(),
): ExecutionRow[] {
  const dir = direction === 'asc' ? 1 : -1;
  const copy = rows.slice();
  copy.sort((left, right) => {
    let leftVal: string | number;
    let rightVal: string | number;
    if (TIMESTAMP_SORT_FIELDS.has(field)) {
      const getTimestamp = (row: ExecutionRow) => {
        if (field === 'updatedAt') return rowUpdatedAt(row);
        if (field === 'scheduledFor') return row.scheduledFor || row.createdAt;
        return (row as Record<string, unknown>)[field] as string | undefined;
      };
      leftVal = Date.parse(getTimestamp(left) || '') || 0;
      rightVal = Date.parse(getTimestamp(right) || '') || 0;
      if (field === 'updatedAt') {
        const leftBucket = Math.floor(leftVal / UPDATED_AT_SORT_BUCKET_MS);
        const rightBucket = Math.floor(rightVal / UPDATED_AT_SORT_BUCKET_MS);
        if (leftBucket !== rightBucket) return dir * (leftBucket - rightBucket);
        const leftQueued = Date.parse(rowQueuedAt(left) || '') || 0;
        const rightQueued = Date.parse(rowQueuedAt(right) || '') || 0;
        if (leftQueued !== rightQueued) return dir * (leftQueued - rightQueued);
      }
      if (leftVal !== rightVal) return dir * (leftVal - rightVal);
    } else if (field === 'status') {
      const leftStatus = (left.rawState || left.state || '').toLowerCase();
      const rightStatus = (right.rawState || right.state || '').toLowerCase();
      const compare = leftStatus.localeCompare(rightStatus);
      if (compare !== 0) return dir * compare;
    } else if (field === 'progress') {
      const leftPct = progressPct(left);
      const rightPct = progressPct(right);
      if (leftPct === null && rightPct !== null) return 1;
      if (leftPct !== null && rightPct === null) return -1;
      if (leftPct !== null && rightPct !== null && leftPct !== rightPct) {
        return dir * (leftPct - rightPct);
      }
      const leftSucceeded = progressSucceeded(left);
      const rightSucceeded = progressSucceeded(right);
      if (leftSucceeded !== rightSucceeded) return dir * (leftSucceeded - rightSucceeded);
      const leftTotal = progressTotal(left);
      const rightTotal = progressTotal(right);
      if (leftTotal !== rightTotal) return dir * (leftTotal - rightTotal);
      const leftUpdated = Date.parse(left.progress?.updatedAt || rowUpdatedAt(left) || '') || 0;
      const rightUpdated = Date.parse(right.progress?.updatedAt || rowUpdatedAt(right) || '') || 0;
      if (leftUpdated !== rightUpdated) return dir * (leftUpdated - rightUpdated);
    } else if (field === 'providerProfile') {
      // Current-page sort over the recorded display text, then stable ID.
      const leftDisplay = providerProfileDisplay(left.providerProfile, ambiguousLabels);
      const rightDisplay = providerProfileDisplay(right.providerProfile, ambiguousLabels);
      const compare =
        leftDisplay.sortRank - rightDisplay.sortRank ||
        leftDisplay.sortKey.localeCompare(rightDisplay.sortKey) ||
        leftDisplay.tieBreakId.localeCompare(rightDisplay.tieBreakId);
      if (compare !== 0) return dir * compare;
    } else {
      leftVal = String((left as Record<string, unknown>)[field] ?? '').toLowerCase();
      rightVal = String((right as Record<string, unknown>)[field] ?? '').toLowerCase();
      const compare = leftVal.localeCompare(rightVal);
      if (compare !== 0) return dir * compare;
    }
    return rowWorkflowId(right).localeCompare(rowWorkflowId(left));
  });
  return copy;
}

/** The list's shareable URL query; sort stays out of it (it is current-page-only). */
function workflowListUrlQuery(filters: ColumnFilters, pageSize: number, cursor: string | null): string {
  const params = new URLSearchParams();
  appendFilterParams(params, filters);
  params.set('limit', String(pageSize));
  if (cursor) params.set('nextPageToken', cursor);
  return params.toString();
}

function replaceUrlQuery(params: URLSearchParams) {
  const queryText = params.toString();
  const path = window.location.pathname;
  navigateTo(queryText ? `${path}?${queryText}` : path, { replace: true });
}

function emptyValueFilter(): ValueFilter {
  return { mode: 'include', values: [], blank: '' };
}

function emptyProviderProfileFilter(): ProviderProfileFilter {
  return { mode: 'include', include: { values: [], states: [] }, exclude: { values: [], states: [] } };
}

function isProviderProfileAbsenceState(value: string): value is ProviderProfileAbsenceState {
  return (PROVIDER_PROFILE_ABSENCE_STATES as readonly string[]).includes(value);
}

function emptyFilters(): ColumnFilters {
  return {
    workflowId: {},
    status: emptyValueFilter(),
    progress: emptyProgressFilter(),
    repository: { ...emptyValueFilter(), exactText: '' },
    providerProfile: emptyProviderProfileFilter(),
    targetRuntime: emptyValueFilter(),
    targetSkill: emptyValueFilter(),
    title: {},
    updatedAt: {},
    scheduledFor: {},
    createdAt: {},
    closedAt: {},
  };
}

function uniqueValues(values: Array<string | null | undefined>): string[] {
  return Array.from(new Set(values.map((value) => (value || '').trim()).filter(Boolean)));
}

function normalizeRuntimeFilterValue(value: string | null | undefined): string {
  const raw = (value || '').trim();
  if (!raw) return '';
  return raw.toLowerCase().replace(/[\s-]+/g, '_');
}

function uniqueRuntimeValues(values: Array<string | null | undefined>): string[] {
  return uniqueValues(values.map(normalizeRuntimeFilterValue));
}

function splitParamValues(values: string[]): string[] {
  return uniqueValues(values.flatMap((value) => value.split(',')));
}

function splitParam(params: URLSearchParams, key: string): string[] {
  return splitParamValues(params.getAll(key));
}

function providerProfileIdParams(params: URLSearchParams, mode: 'include' | 'exclude'): string[] {
  const suffix = mode === 'include' ? 'In' : 'NotIn';
  // Legacy CSV links retain their meaning. Exact-ID parameters treat every
  // occurrence as one opaque ID, including commas and state-like strings.
  return uniqueValues([
    ...splitParam(params, `providerProfile${suffix}`),
    ...params.getAll(`providerProfileId${suffix}`),
  ]);
}

function progressBucketParams(params: URLSearchParams, key: string): ProgressBucket[] {
  return splitParam(params, key).filter((value): value is ProgressBucket =>
    (PROGRESS_BUCKET_OPTIONS as readonly string[]).includes(value),
  );
}

function progressSignalParams(params: URLSearchParams, key: string): ProgressSignal[] {
  const signals: ProgressSignal[] = [];
  splitParam(params, key).forEach((value) => {
    const signal = normalizeProgressSignalValue(value);
    if (signal && !signals.includes(signal)) signals.push(signal);
  });
  return signals;
}

function validateCanonicalFilterPair(
  params: URLSearchParams,
  includeParam: string,
  excludeParam: string,
): string | null {
  const includeValues = splitParam(params, includeParam);
  const excludeValues = splitParam(params, excludeParam);
  if (includeValues.length > 0 && excludeValues.length > 0) {
    return `Cannot combine ${includeParam} and ${excludeParam}.`;
  }
  return null;
}

function validateProviderProfileParams(params: URLSearchParams): string[] {
  const errors: string[] = [];
  const includedIds = providerProfileIdParams(params, 'include');
  const excludedIds = providerProfileIdParams(params, 'exclude');
  const includedStates = splitParam(params, 'providerProfileStateIn');
  const excludedStates = splitParam(params, 'providerProfileStateNotIn');
  if (includedIds.some((id) => excludedIds.includes(id))) {
    errors.push('Provider Profile IDs cannot be both included and excluded.');
  }
  if (includedStates.some((state) => excludedStates.includes(state))) {
    errors.push('Provider Profile states cannot be both included and excluded.');
  }
  for (const key of ['providerProfileStateIn', 'providerProfileStateNotIn']) {
    if (splitParam(params, key).some((value) => !isProviderProfileAbsenceState(value))) {
      errors.push(`${key} accepts only: ${PROVIDER_PROFILE_ABSENCE_STATES.join(', ')}.`);
    }
  }
  const blank = (params.get('providerProfileBlank') || '').trim();
  if (blank && blank !== 'true' && blank !== 'false') {
    errors.push('providerProfileBlank must be true or false.');
  } else if (blank && (includedIds.length + excludedIds.length + includedStates.length + excludedStates.length > 0)) {
    errors.push('providerProfileBlank cannot be combined with other Provider Profile filters.');
  }
  return errors;
}

function validateInitialFilterParams(params: URLSearchParams): string[] {
  return [
    ...validateProviderProfileParams(params),
    validateCanonicalFilterPair(params, 'stateIn', 'stateNotIn'),
    validateCanonicalFilterPair(params, 'repoIn', 'repoNotIn'),
    validateCanonicalFilterPair(params, 'targetRuntimeIn', 'targetRuntimeNotIn'),
    validateCanonicalFilterPair(params, 'targetSkillIn', 'targetSkillNotIn'),
    validateCanonicalFilterPair(params, 'progressBucketIn', 'progressBucketNotIn'),
    validateCanonicalFilterPair(params, 'progressSignalIn', 'progressSignalNotIn'),
  ].filter((message): message is string => Boolean(message));
}

function parseInitialFilters(params: URLSearchParams): ColumnFilters {
  const filters = emptyFilters();
  const stateIn = splitParam(params, 'stateIn');
  const stateNotIn = splitParam(params, 'stateNotIn');
  const legacyState = (params.get('state') || '').trim().toLowerCase();
  if (stateNotIn.length > 0) {
    filters.status = { mode: 'exclude', values: stateNotIn, blank: '' };
  } else if (stateIn.length > 0 || legacyState) {
    filters.status = { mode: 'include', values: stateIn.length > 0 ? stateIn : [legacyState], blank: '' };
  }

  const repoIn = splitParam(params, 'repoIn');
  const repoNotIn = splitParam(params, 'repoNotIn');
  const repoExact = (params.get('repoContains') || params.get('repoExact') || params.get('repo') || '').trim();
  if (repoNotIn.length > 0) {
    filters.repository = { mode: 'exclude', values: repoNotIn, exactText: repoExact, blank: '' };
  } else {
    filters.repository = { mode: 'include', values: repoIn, exactText: repoExact, blank: '' };
  }
  filters.workflowId = { contains: params.get('workflowIdContains') || params.get('workflowId') || '' };
  filters.title = { contains: params.get('titleContains') || '' };

  const profileIn = providerProfileIdParams(params, 'include');
  const profileNotIn = providerProfileIdParams(params, 'exclude');
  const profileStateIn = splitParam(params, 'providerProfileStateIn').filter(isProviderProfileAbsenceState);
  const profileStateNotIn = splitParam(params, 'providerProfileStateNotIn').filter(
    isProviderProfileAbsenceState,
  );
  const profileBlank = (params.get('providerProfileBlank') || '').trim();
  filters.providerProfile = {
    mode: profileIn.length + profileStateIn.length > 0 ? 'include'
      : profileNotIn.length + profileStateNotIn.length > 0 ? 'exclude' : 'include',
    include: { values: profileIn, states: profileStateIn },
    exclude: { values: profileNotIn, states: profileStateNotIn },
  };
  if (profileBlank === 'true' || profileBlank === 'false') {
    // The blank shortcut is the aggregate of the three absence states; keep
    // its meaning with explicit typed states.
    const mode = profileBlank === 'true' ? 'include' : 'exclude';
    filters.providerProfile.mode = mode;
    filters.providerProfile[mode].states = [...PROVIDER_PROFILE_ABSENCE_STATES];
  }

  // Legacy runtime constraints keep their runtime meaning (never relabeled as
  // Provider Profile IDs) while `targetRuntime*` parameters stay supported.
  const runtimeIn = splitParam(params, 'targetRuntimeIn');
  const runtimeNotIn = splitParam(params, 'targetRuntimeNotIn');
  const normalizedRuntimeIn = uniqueRuntimeValues(runtimeIn);
  const normalizedRuntimeNotIn = uniqueRuntimeValues(runtimeNotIn);
  const legacyRuntime = normalizeRuntimeFilterValue(params.get('targetRuntime'));
  if (normalizedRuntimeNotIn.length > 0) {
    filters.targetRuntime = { mode: 'exclude', values: normalizedRuntimeNotIn, blank: '' };
  } else if (normalizedRuntimeIn.length > 0 || legacyRuntime) {
    filters.targetRuntime = {
      mode: 'include',
      values: normalizedRuntimeIn.length > 0 ? normalizedRuntimeIn : [legacyRuntime],
      blank: '',
    };
  }

  const skillIn = splitParam(params, 'targetSkillIn');
  const skillNotIn = splitParam(params, 'targetSkillNotIn');
  if (skillNotIn.length > 0) {
    filters.targetSkill = { mode: 'exclude', values: skillNotIn, blank: '' };
  } else if (skillIn.length > 0) {
    filters.targetSkill = { mode: 'include', values: skillIn, blank: '' };
  }

  filters.progress = {
    pctFrom: params.get('progressPctFrom') || '',
    pctTo: params.get('progressPctTo') || '',
    bucketIn: progressBucketParams(params, 'progressBucketIn'),
    bucketNotIn: progressBucketParams(params, 'progressBucketNotIn'),
    signalIn: progressSignalParams(params, 'progressSignalIn'),
    signalNotIn: progressSignalParams(params, 'progressSignalNotIn'),
    stepTitleContains: params.get('progressStepTitleContains') || '',
    blank: (params.get('progressBlank') as ProgressFilter['blank']) || '',
  };

  filters.scheduledFor = {
    from: params.get('scheduledFrom') || '',
    to: params.get('scheduledTo') || '',
    blank: (params.get('scheduledBlank') as DateFilter['blank']) || '',
  };
  filters.updatedAt = {
    from: params.get('updatedFrom') || '',
    to: params.get('updatedTo') || '',
  };
  filters.createdAt = {
    from: params.get('createdFrom') || '',
    to: params.get('createdTo') || '',
  };
  filters.closedAt = {
    from: params.get('finishedFrom') || '',
    to: params.get('finishedTo') || '',
    blank: (params.get('finishedBlank') as DateFilter['blank']) || '',
  };
  return filters;
}

function appendValueParams(
  params: URLSearchParams,
  filter: ValueFilter,
  includeParam: string,
  excludeParam: string,
  blankParam?: string,
) {
  if (filter.values.length > 0) {
    params.set(filter.mode === 'exclude' ? excludeParam : includeParam, filter.values.join(','));
  }
  if (blankParam && filter.blank) {
    params.set(blankParam, filter.blank);
  }
}

function appendDateParams(
  params: URLSearchParams,
  filter: DateFilter,
  fromParam: string,
  toParam: string,
  blankParam?: string,
) {
  if (filter.from) params.set(fromParam, filter.from);
  if (filter.to) params.set(toParam, filter.to);
  if (blankParam && filter.blank) params.set(blankParam, filter.blank);
}

function appendProgressParams(params: URLSearchParams, filter: ProgressFilter) {
  if (filter.pctFrom?.trim()) params.set('progressPctFrom', filter.pctFrom.trim());
  if (filter.pctTo?.trim()) params.set('progressPctTo', filter.pctTo.trim());
  if (filter.bucketIn.length > 0) params.set('progressBucketIn', filter.bucketIn.join(','));
  if (filter.bucketNotIn.length > 0) params.set('progressBucketNotIn', filter.bucketNotIn.join(','));
  if (filter.signalIn.length > 0) params.set('progressSignalIn', filter.signalIn.join(','));
  if (filter.signalNotIn.length > 0) params.set('progressSignalNotIn', filter.signalNotIn.join(','));
  if (filter.stepTitleContains?.trim()) {
    params.set('progressStepTitleContains', filter.stepTitleContains.trim());
  }
  if (filter.blank) params.set('progressBlank', filter.blank);
}

function appendProviderProfileParams(params: URLSearchParams, filter: ProviderProfileFilter) {
  for (const mode of ['include', 'exclude'] as const) {
    const suffix = mode === 'include' ? 'In' : 'NotIn';
    for (const id of filter[mode].values) params.append(`providerProfileId${suffix}`, id);
    if (filter[mode].states.length > 0) {
      params.set(`providerProfileState${suffix}`, filter[mode].states.join(','));
    }
  }
}

function appendFilterParams(params: URLSearchParams, filters: ColumnFilters) {
  if (filters.workflowId.contains?.trim()) params.set('workflowIdContains', filters.workflowId.contains.trim());
  appendValueParams(params, filters.status, 'stateIn', 'stateNotIn');
  appendProgressParams(params, filters.progress);
  if (filters.repository.exactText?.trim()) {
    params.set('repoContains', filters.repository.exactText.trim());
  }
  appendValueParams(params, filters.repository, 'repoIn', 'repoNotIn', 'repoBlank');
  appendProviderProfileParams(params, filters.providerProfile);
  appendValueParams(params, filters.targetRuntime, 'targetRuntimeIn', 'targetRuntimeNotIn', 'targetRuntimeBlank');
  appendValueParams(params, filters.targetSkill, 'targetSkillIn', 'targetSkillNotIn', 'targetSkillBlank');
  if (filters.title.contains?.trim()) params.set('titleContains', filters.title.contains.trim());
  appendDateParams(params, filters.scheduledFor, 'scheduledFrom', 'scheduledTo', 'scheduledBlank');
  appendDateParams(params, filters.updatedAt, 'updatedFrom', 'updatedTo');
  appendDateParams(params, filters.createdAt, 'createdFrom', 'createdTo');
  appendDateParams(params, filters.closedAt, 'finishedFrom', 'finishedTo', 'finishedBlank');
}

// The four value fields that resolve to a server-side facet. `integration` is a
// valid response facet but is not a workflow-list filter field, so it is not
// part of this map.
type FacetField = 'status' | 'providerProfile' | 'targetSkill' | 'repository';

function facetForFilterField(field: FilterField | null): FacetField | null {
  if (field === 'status') return 'status';
  if (field === 'providerProfile') return 'providerProfile';
  if (field === 'targetSkill') return 'targetSkill';
  if (field === 'repository') return 'repository';
  return null;
}

// Repository names wrap at the owner/name separator instead of mid-word.
function RepositoryName({ value }: { value: string | null | undefined }) {
  if (!value) return <>—</>;
  const [owner, ...rest] = value.split('/');
  if (rest.length === 0) return <>{value}</>;
  return (
    <>
      {owner}/<wbr />
      {rest.join('/')}
    </>
  );
}

const SORT_DIRECTION_LABELS: Record<string, { asc: string; desc: string }> = {
  title: { asc: 'Workflow A–Z', desc: 'Workflow Z–A' },
  status: { asc: 'Status A–Z', desc: 'Status Z–A' },
  progress: { asc: 'Least complete first', desc: 'Most complete first' },
  repository: { asc: 'Repo A–Z', desc: 'Repo Z–A' },
  providerProfile: { asc: 'Provider Profile A–Z', desc: 'Provider Profile Z–A' },
  updatedAt: { asc: 'Oldest update', desc: 'Newest update' },
};

function sortOptionLabel(field: string, direction: 'asc' | 'desc'): string {
  return SORT_DIRECTION_LABELS[field]?.[direction] ?? `${field} (${direction === 'asc' ? 'ascending' : 'descending'})`;
}

/** Compact closed-state sort label for the mobile toolbar, e.g. "Updated ↓". */
function sortButtonLabel(field: string, direction: 'asc' | 'desc'): string {
  const column = TABLE_COLUMNS.find((candidate) => candidate.field === field);
  return `${column?.label ?? field} ${direction === 'asc' ? '↑' : '↓'}`;
}

type FacetMoreValuesProps = {
  apiBase: string;
  facet: 'targetSkill' | 'repository';
  label: string;
  /** Applied list filters, serialized, so found values match the current scope. */
  filterParams: string;
  selected: string[];
  disabled?: boolean;
  onSelect: (value: string) => void;
};

// The first facet page is capped. "More values…" searches the same facet
// endpoint and pages through it on request, so values past the cap stay reachable.
function FacetMoreValues({ apiBase, facet, label, filterParams, selected, disabled, onSelect }: FacetMoreValuesProps) {
  const [open, setOpen] = useState(false);
  const [searchText, setSearchText] = useState('');
  const [search, setSearch] = useState('');
  useEffect(() => {
    const timer = window.setTimeout(() => setSearch(searchText.trim()), 250);
    return () => window.clearTimeout(timer);
  }, [searchText]);
  const query = useInfiniteQuery({
    queryKey: ['workflow-list-facet-more', facet, filterParams, search] as const,
    enabled: open && !disabled,
    initialPageParam: null as string | null,
    queryFn: async ({ signal, pageParam }) => {
      const params = new URLSearchParams(filterParams);
      params.set('source', 'temporal');
      params.set('facet', facet);
      params.set('pageSize', '50');
      if (search) params.set('search', search);
      if (pageParam) params.set('nextPageToken', pageParam);
      const response = await fetch(`${apiBase}/executions/facets?${params}`, { signal });
      if (!response.ok) {
        throw await responseError(response, `Failed to fetch ${label} values`);
      }
      return ExecutionFacetResponseSchema.parse(await response.json());
    },
    getNextPageParam: (lastPage) => lastPage.nextPageToken || undefined,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  if (!open) {
    return (
      <button
        type="button"
        className="workflow-list-facet-more"
        disabled={disabled}
        onClick={() => setOpen(true)}
      >
        More values…
      </button>
    );
  }
  const values = uniqueValues((query.data?.pages || []).flatMap((page) => page.items.map((item) => item.value)))
    .filter((value) => !selected.includes(value));
  return (
    <div className="workflow-list-facet-more-panel">
      <label>
        Search {label} values
        <input
          type="search"
          value={searchText}
          disabled={disabled}
          placeholder="contains text…"
          onChange={(event) => setSearchText(event.target.value)}
        />
      </label>
      {query.isError ? (
        <p className="small workflow-list-facet-notice" role="status">
          More {label} values are unavailable right now.
        </p>
      ) : query.isPending ? (
        <p className="small workflow-list-facet-notice">Loading values…</p>
      ) : values.length === 0 ? (
        <p className="small workflow-list-facet-notice">No other matching values.</p>
      ) : (
        <ul className="workflow-list-facet-more-list" aria-label={`More ${label} values`}>
          {values.map((value) => (
            <li key={value}>
              <Button variant="secondary"
                type="button"
                disabled={disabled}
                aria-label={`Add ${value}`}
                onClick={() => onSelect(value)}
              >
                {value}
              </Button>
            </li>
          ))}
        </ul>
      )}
      {query.hasNextPage ? (
        <Button variant="secondary"
          type="button"
          disabled={disabled || query.isFetchingNextPage}
          onClick={() => void query.fetchNextPage({ cancelRefetch: false })}
        >
          Load more values
        </Button>
      ) : null}
    </div>
  );
}

type PillMultiSelectProps = {
  id?: string;
  values: string[];
  options: string[];
  formatValue?: (value: string) => string;
  renderValue?: (value: string) => ReactNode;
  disabled?: boolean;
  ariaLabelAdd: string;
  ariaLabelSelected: string;
  addPlaceholder?: string;
  emptyMessage?: string;
  onChange: (next: string[]) => void;
};

function FilterPillMultiSelect({
  id,
  values,
  options,
  formatValue,
  renderValue,
  disabled,
  ariaLabelAdd,
  ariaLabelSelected,
  addPlaceholder = 'Add value',
  emptyMessage = 'No values selected',
  onChange,
}: PillMultiSelectProps) {
  const fmt = formatValue || ((value: string) => value);
  const available = options.filter((option) => !values.includes(option));
  const noneSelected = values.length === 0;
  return (
    <div className="workflow-list-pill-multiselect">
      <ul
        className={`workflow-list-pill-list${noneSelected ? ' is-empty' : ''}`}
        aria-label={ariaLabelSelected}
      >
        {noneSelected ? (
          <li className="workflow-list-pill-empty small">{emptyMessage}</li>
        ) : (
          values.map((value) => (
            <li key={value} className="workflow-list-pill">
              <span className="workflow-list-pill-label">{renderValue ? renderValue(value) : fmt(value)}</span>
              <button
                type="button"
                className="workflow-list-pill-remove"
                disabled={disabled}
                aria-label={`Remove ${fmt(value)}`}
                onClick={() => onChange(values.filter((entry) => entry !== value))}
              >
                <span aria-hidden="true">×</span>
              </button>
            </li>
          ))
        )}
      </ul>
      <select
        id={id}
        aria-label={ariaLabelAdd}
        value=""
        disabled={disabled || available.length === 0}
        onChange={(event) => {
          const next = event.target.value;
          if (!next) return;
          onChange([...values, next]);
        }}
      >
        <option value="">
          {available.length === 0 ? 'All values selected' : addPlaceholder}
        </option>
        {available.map((option) => (
          <option key={option} value={option}>
            {fmt(option)}
          </option>
        ))}
      </select>
    </div>
  );
}

function summarizeValues(
  filter: ValueFilter,
  formatter = (value: string) => value,
  options: { maxVisibleValues?: number } = {},
): string {
  if (filter.blank === 'include' && filter.values.length === 0) return 'blank';
  if (filter.blank === 'exclude' && filter.values.length === 0) return 'not blank';
  if (filter.values.length === 0) return '';

  const maxVisibleValues = Math.max(1, options.maxVisibleValues ?? 1);
  const visibleLabels = filter.values
    .slice(0, maxVisibleValues)
    .map((value) => formatter(value));
  const hiddenCount = filter.values.length - visibleLabels.length;
  const label = `${visibleLabels.join(', ')}${hiddenCount > 0 ? ` +${hiddenCount}` : ''}`;
  if (filter.mode !== 'exclude') return label;
  return filter.values.length > 1 ? `not (${label})` : `not ${label}`;
}

function summarizeProviderProfileFilter(
  filter: ProviderProfileFilter,
  formatProfile: (id: string) => string,
): string {
  return (['include', 'exclude'] as const).map((mode) => {
    const labels = [
      ...filter[mode].values.map(formatProfile),
      ...filter[mode].states.map((state) => PROVIDER_PROFILE_STATE_LABELS[state]),
    ];
    return summarizeValues({ mode, values: labels, blank: '' });
  }).filter(Boolean).join('; ');
}

function filterSummary(
  field: FilterField,
  filters: ColumnFilters,
  formatProfile: (id: string) => string = (id) => id,
): string {
  if (field === 'workflowId') return filters.workflowId.contains?.trim() || '';
  if (field === 'status') return summarizeValues(filters.status, formatStatusLabel, { maxVisibleValues: 3 });
  if (field === 'progress') {
    const progressFilter = filters.progress;
    const parts: string[] = [];
    const from = progressFilter.pctFrom?.trim();
    const to = progressFilter.pctTo?.trim();
    if (from || to) parts.push(`${from || '0'}-${to || '100'}%`);
    if (progressFilter.bucketIn.length > 0) {
      parts.push(progressFilter.bucketIn.map(formatProgressBucket).join(', '));
    }
    if (progressFilter.bucketNotIn.length > 0) {
      const bucketLabels = progressFilter.bucketNotIn.map(formatProgressBucket).join(', ');
      parts.push(progressFilter.bucketNotIn.length > 1 ? `not (${bucketLabels})` : `not ${bucketLabels}`);
    }
    if (progressFilter.signalIn.length > 0) {
      parts.push(progressFilter.signalIn.map(formatProgressSignal).join(', '));
    }
    if (progressFilter.signalNotIn.length > 0) {
      const signalLabels = progressFilter.signalNotIn.map(formatProgressSignal).join(', ');
      parts.push(progressFilter.signalNotIn.length > 1 ? `not (${signalLabels})` : `not ${signalLabels}`);
    }
    if (progressFilter.stepTitleContains?.trim()) {
      parts.push(`step ${progressFilter.stepTitleContains.trim()}`);
    }
    if (progressFilter.blank === 'include') parts.push('No progress data');
    if (progressFilter.blank === 'exclude') parts.push('has progress data');
    return parts.join(', ');
  }
  if (field === 'providerProfile') {
    return summarizeProviderProfileFilter(filters.providerProfile, formatProfile);
  }
  if (field === 'targetRuntime') return summarizeValues(filters.targetRuntime, formatRuntimeLabel);
  if (field === 'targetSkill') return summarizeValues(filters.targetSkill);
  if (field === 'repository') {
    if (filters.repository.exactText?.trim()) return filters.repository.exactText.trim();
    return summarizeValues(filters.repository);
  }
  if (field === 'title') return filters.title.contains?.trim() || '';
  const dateFilter =
    field === 'scheduledFor'
      ? filters.scheduledFor
      : field === 'updatedAt'
        ? filters.updatedAt
        : field === 'createdAt'
          ? filters.createdAt
          : filters.closedAt;
  if (dateFilter.blank === 'include' && !dateFilter.from && !dateFilter.to) return 'blank';
  if (dateFilter.blank === 'exclude' && !dateFilter.from && !dateFilter.to) return 'not blank';
  const parts = [];
  if (dateFilter.from) parts.push(`from ${dateFilter.from}`);
  if (dateFilter.to) parts.push(`to ${dateFilter.to}`);
  if (dateFilter.blank === 'include') parts.push('blank');
  if (dateFilter.blank === 'exclude') parts.push('not blank');
  return parts.join(', ');
}

function facetScopeParams(filters: ColumnFilters): string {
  const params = new URLSearchParams();
  appendFilterParams(params, filters);
  return params.toString();
}

function clearFilterField(filters: ColumnFilters, field: FilterField): ColumnFilters {
  const next = { ...filters };
  if (field === 'workflowId' || field === 'title') next[field] = {};
  else if (field === 'progress') next.progress = emptyProgressFilter();
  else if (field === 'repository') next.repository = { ...emptyValueFilter(), exactText: '' };
  else if (field === 'providerProfile') next.providerProfile = emptyProviderProfileFilter();
  else if (field === 'scheduledFor' || field === 'updatedAt' || field === 'createdAt' || field === 'closedAt') next[field] = {};
  else next[field] = emptyValueFilter();
  return next;
}

export function WorkflowListPage({ payload }: { payload: BootPayload }) {
  useDocumentTitle('Workflows');
  const dashboardCfg = useMemo(() => readListDashboardConfig(payload), [payload.initialData]);
  const listPollMs = useMemo(() => {
    const candidate = dashboardCfg?.pollIntervalsMs?.list;
    return typeof candidate === 'number' && candidate > 0 ? candidate : POLL_MS_DEFAULT;
  }, [dashboardCfg]);
  const actionsEnabled = Boolean(dashboardCfg?.features?.temporalDashboard?.actionsEnabled);
  const taskEditingEnabled = Boolean(
    dashboardCfg?.features?.temporalDashboard?.temporalWorkflowEditing ??
      dashboardCfg?.features?.temporalDashboard?.temporalTaskEditing,
  );

  const initial = useMemo(() => new URLSearchParams(window.location.search), []);
  // The URL the applied filters came from: the mount URL, or a later URL this
  // page did not write (the Workflows nav link, Back/Forward).
  const [filterUrlParams, setFilterUrlParams] = useState(initial);

  const initialFilterValidationErrors = useMemo(
    () => validateInitialFilterParams(filterUrlParams),
    [filterUrlParams],
  );
  const focusListOnWorkspaceReturn = useMemo(
    () => consumeWorkflowListReturnFocusIntent(initial),
    [initial],
  );
  const [workspaceCursorResetNotice, setWorkspaceCursorResetNotice] = useState(false);
  const [workspaceReturnFromDetail, setWorkspaceReturnFromDetail] = useState(() =>
    initial.get(WORKFLOW_LIST_CONTEXT_RETURN_PARAM) === '1',
  );
  const [ignoredWorkflowScopeState] = useState(() => hasUnsupportedWorkflowScopeState(initial));
  const [filters, setFilters] = useState(() => parseInitialFilters(initial));
  const [draftFilters, setDraftFilters] = useState(() => parseInitialFilters(initial));
  const [hasEditedFilters, setHasEditedFilters] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [desktopFilterField, setDesktopFilterField] = useState<FilterField | null>(null);
  const drawerRef = useRef<HTMLDivElement | null>(null);
  const drawerToggleRef = useRef<HTMLButtonElement | null>(null);
  const desktopFilterRef = useRef<HTMLDivElement | null>(null);
  const workflowListRegionRef = useRef<HTMLElement | null>(null);
  const didFocusWorkspaceReturnRef = useRef(false);
  // The element that opened the drawer (the Filters trigger or a chip). Focus is
  // returned here when the drawer closes so keyboard users keep their place.
  const filterTriggerRef = useRef<HTMLElement | null>(null);
  // Field whose first control should receive focus when the drawer opens.
  const pendingDrawerFocusRef = useRef<FilterField | null>(null);
  // Drawer sections start collapsed unless they hold an active filter or were
  // opened from a chip, so the drawer leads with what is already applied.
  const [expandedDrawerSections, setExpandedDrawerSections] = useState<ReadonlySet<FilterField>>(
    () => new Set(),
  );
  // MM-964: local-first dashboard preferences. Read once on mount; mutations are
  // mirrored back to localStorage so they survive reload. An explicit `limit`,
  // or API-style `pageSize` from workflow context, still wins over the stored
  // page-size preference so shared links keep their page size.
  const initialPrefs = useMemo(() => readDashboardPreferences(), []);
  const queryClient = useQueryClient();
  const [density, setDensity] = useState<WorkflowListDensity>(initialPrefs.workflowListDensity);
  const [columnVisibility, setColumnVisibility] = useState(
    initialPrefs.workflowListColumnVisibility,
  );
  const [liveUpdatesPref, setLiveUpdatesPref] = useState(initialPrefs.liveUpdatesEnabled);
  const [prefsMenuOpen, setPrefsMenuOpen] = useState(false);
  const prefsMenuRef = useRef<HTMLDivElement | null>(null);
  // The desktop table and the mobile card list are separate surfaces. On desktop
  // the per-column filter buttons replace the Filters trigger and the "View
  // options" control moves into the Actions header, so the results header row
  // above the table is dropped entirely. matchMedia is unavailable under jsdom;
  // fall back to the mobile layout there so the test surface keeps the Filters
  // trigger, sort control, and "View options" button.
  const [isDesktop, setIsDesktop] = useState(() =>
    typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia(DESKTOP_MEDIA_QUERY).matches
      : false,
  );
  const [pageSize, setPageSize] = useState(() => {
    const limitParam = initial.get('limit') ?? initial.get('pageSize');
    return limitParam !== null ? parsePageSize(limitParam) : initialPrefs.workflowListPageSize;
  });
  const [listCursor, setListCursor] = useState<string | null>(() =>
    ignoredWorkflowScopeState ? null : initial.get('nextPageToken')?.trim() || null,
  );
  const [cursorStack, setCursorStack] = useState<string[]>([]);
  // MM-954: sorting is current-page-only. The sort field/direction live in
  // the existing dashboard preferences so a list/detail round trip keeps the
  // operator's order. They never enter the URL or list API: sorting stays local
  // to the currently loaded page.
  const [sortField, setSortField] = useState(initialPrefs.workflowListSort.field);
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>(initialPrefs.workflowListSort.direction);
  useEffect(() => {
    const saved = readDashboardPreferences().workflowListSort;
    if (saved.field !== sortField || saved.direction !== sortDir) {
      updateDashboardPreferences({ workflowListSort: { field: sortField, direction: sortDir } });
    }
  }, [sortField, sortDir]);
  const filterValidationErrors = useMemo(() => {
    if (!hasEditedFilters) return initialFilterValidationErrors;
    const params = new URLSearchParams();
    appendFilterParams(params, filters);
    return validateInitialFilterParams(params);
  }, [filters, hasEditedFilters, initialFilterValidationErrors]);

  const syncUrl = useCallback(() => {
    if (filterValidationErrors.length > 0) return;
    // MM-954: do not persist sort/sortDir to the URL. Sorting only reorders the
    // currently loaded page, so writing it to the URL would falsely imply a
    // global server-side sort across the full filtered result set.
    replaceUrlQuery(new URLSearchParams(workflowListUrlQuery(filters, pageSize, listCursor)));
  }, [
    filters,
    filterValidationErrors.length,
    pageSize,
    listCursor,
  ]);

  useEffect(() => {
    syncUrl();
  }, [syncUrl]);

  // URL -> filters: adopt a query this page did not write. Its own writes
  // round-trip to the same canonical query and are ignored.
  const adoptUrlSearch = (search: string) => {
    const params = new URLSearchParams(search);
    const nextFilters = parseInitialFilters(params);
    const limitParam = params.get('limit') ?? params.get('pageSize');
    const nextPageSize = limitParam !== null
      ? parsePageSize(limitParam)
      : readDashboardPreferences().workflowListPageSize;
    const nextCursor = hasUnsupportedWorkflowScopeState(params)
      ? null
      : params.get('nextPageToken')?.trim() || null;
    if (
      workflowListUrlQuery(nextFilters, nextPageSize, nextCursor)
      === workflowListUrlQuery(filters, pageSize, listCursor)
    ) {
      // The same filters can arrive with a different validity (a conflicting
      // include dropped), so adopt the URL as the validation source anyway.
      if (filterValidationErrors.length > 0 || validateInitialFilterParams(params).length > 0) {
        setFilterUrlParams(params);
        setHasEditedFilters(false);
      }
      return;
    }
    setFilterUrlParams(params);
    setHasEditedFilters(false);
    setFilters(nextFilters);
    setDraftFilters(nextFilters);
    setPageSize(nextPageSize);
    setListCursor(nextCursor);
    setCursorStack([]);
  };

  const listQueryParams = useMemo(() => {
    const params = new URLSearchParams();
    params.set('source', 'temporal');
    params.set('pageSize', String(pageSize));
    if (listCursor) params.set('nextPageToken', listCursor);
    appendFilterParams(params, filters);
    return buildWorkflowListQueryParams(params);
  }, [filters, listCursor, pageSize]);
  const listQueryKey = useMemo(() => buildWorkflowListQueryKey(listQueryParams), [listQueryParams]);
  const listQuery = useMemo(() => workflowListQueryString(listQueryParams), [listQueryParams]);

  const { data, isLoading, isError, error } = useQuery({
    queryKey: listQueryKey,
    enabled: filterValidationErrors.length === 0,
    queryFn: async () => {
      const response = await fetch(`${payload.apiBase}/executions?${listQuery}`);
      if (!response.ok) {
        throw await responseError(response, 'Failed to fetch workflows');
      }
      return ExecutionListResponseSchema.parse(await response.json());
    },
    refetchInterval:
      liveUpdatesPref && !drawerOpen && desktopFilterField === null
        ? listPollMs
        : false,
    // Honour the live-updates pause on tab focus too: without this the shared
    // dashboard query client falls back to React Query's stale-on-focus default
    // and would refetch /executions when returning to the tab even while paused.
    refetchOnWindowFocus: liveUpdatesPref,
    staleTime: listPollMs,
  });

  // Facets enrich the include/exclude dropdowns. The mobile drawer can show
  // every value field at once; desktop column popovers request the active field.
  // This reuses the existing single-facet backend contract.
  const providerProfileFacetFilters = useMemo(
    () => ({ ...filters, providerProfile: emptyProviderProfileFilter() }),
    [filters],
  );
  const getFacetQueryOptions = (facet: ExecutionFacetResponse['facet']) => {
    // A facet describes values outside its own selection, so the Provider
    // Profile facet omits every Provider Profile ID/state parameter.
    const facetFilters =
      facet === 'providerProfile'
        ? providerProfileFacetFilters
        : filters;
    return {
      queryKey: ['workflow-list-facet', facet, facetFilters] as const,
      enabled:
        filterValidationErrors.length === 0 &&
        (drawerOpen || facetForFilterField(desktopFilterField) === facet),
      queryFn: async ({ signal, pageParam }: { signal: AbortSignal; pageParam?: unknown }) => {
        const params = new URLSearchParams();
        params.set('source', 'temporal');
        params.set('facet', facet);
        params.set('pageSize', '50');
        if (typeof pageParam === 'string' && pageParam) params.set('nextPageToken', pageParam);
        appendFilterParams(params, facetFilters);
        const response = await fetch(`${payload.apiBase}/executions/facets?${params}`, { signal });
        if (!response.ok) {
          throw await responseError(response, 'Failed to fetch facets');
        }
        return ExecutionFacetResponseSchema.parse(await response.json());
      },
      staleTime: listPollMs,
      retry: false,
    };
  };

  const providerProfileFacetOptions = getFacetQueryOptions('providerProfile');
  const providerProfileFacetQuery = useInfiniteQuery({
    ...providerProfileFacetOptions,
    initialPageParam: null as string | null,
    getNextPageParam: (lastPage) => lastPage.nextPageToken || undefined,
    // Keep the opened checklist stable. Only the explicit continuation action
    // fetches another page; reopening a stale editor refreshes page one below.
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const providerProfileFacetData = useMemo(() => {
    const pages = providerProfileFacetQuery.data?.pages;
    const first = pages?.[0];
    if (!pages || !first) return undefined;
    const latest = pages[pages.length - 1] || first;
    const items = new Map<string, ExecutionFacetResponse['items'][number]>();
    for (const page of pages) {
      for (const item of page.items) if (!items.has(item.value)) items.set(item.value, item);
    }
    return { ...first, ...latest, stateItems: first.stateItems, items: [...items.values()] };
  }, [providerProfileFacetQuery.data]);
  const providerProfileFacetOpen = drawerOpen || desktopFilterField === 'providerProfile';
  useEffect(() => {
    if (!providerProfileFacetOpen) return;
    const queryKey = ['workflow-list-facet', 'providerProfile', providerProfileFacetFilters] as const;
    return () => {
      // Closing or changing scope cancels outstanding work for that snapshot.
      // Retaining only page one prevents automatic continuation-chain replays
      // on a stale reopen without changing any applied or staged selections.
      void queryClient.cancelQueries({ queryKey, exact: true });
      const current = queryClient.getQueryData<InfiniteData<ExecutionFacetResponse, string | null>>(queryKey);
      if (current && current.pages.length > 1) {
        queryClient.setQueryData(queryKey, {
          pages: current.pages.slice(0, 1),
          pageParams: current.pageParams.slice(0, 1),
        }, { updatedAt: queryClient.getQueryState(queryKey)?.dataUpdatedAt ?? 0 });
      }
    };
  }, [providerProfileFacetOpen, providerProfileFacetFilters, queryClient]);

  const facetByField = {
    status: useQuery(getFacetQueryOptions('status')),
    providerProfile: { ...providerProfileFacetQuery, data: providerProfileFacetData },
    targetSkill: useQuery(getFacetQueryOptions('targetSkill')),
    repository: useQuery(getFacetQueryOptions('repository')),
  } as const;

  const resetToFirstPage = useCallback(() => {
    setListCursor(null);
    setCursorStack([]);
  }, []);

  useEffect(() => {
    if (!workspaceReturnFromDetail || !listCursor || isLoading || isError || !data) return;
    if (data.items.length > 0 || data.nextPageToken) {
      setWorkspaceReturnFromDetail(false);
      return;
    }
    setWorkspaceReturnFromDetail(false);
    setWorkspaceCursorResetNotice(true);
    resetToFirstPage();
  }, [
    data,
    isError,
    isLoading,
    listCursor,
    resetToFirstPage,
    workspaceReturnFromDetail,
  ]);

  useEffect(() => {
    if (!focusListOnWorkspaceReturn || didFocusWorkspaceReturnRef.current) return;
    didFocusWorkspaceReturnRef.current = true;
    const frame = window.requestAnimationFrame(() => {
      workflowListRegionRef.current?.focus({ preventScroll: true });
    });
    return () => window.cancelAnimationFrame(frame);
  }, [focusListOnWorkspaceReturn]);

  // MM-964: column visibility. The workflow title column is the primary anchor
  // and is always shown; every other column honors the stored preference.
  const isColumnVisible = useCallback(
    (field: string): boolean => {
      if (field === 'title') return true;
      if (!(TOGGLEABLE_WORKFLOW_LIST_COLUMNS as readonly string[]).includes(field)) return true;
      return columnVisibility[field as ToggleableWorkflowListColumn] !== false;
    },
    [columnVisibility],
  );
  const visibleColumns = useMemo(
    () => TABLE_COLUMNS.filter((column) => isColumnVisible(column.field)),
    [isColumnVisible],
  );

  const handleDensityChange = useCallback((next: WorkflowListDensity) => {
    setDensity(next);
    updateDashboardPreferences({ workflowListDensity: next });
  }, []);

  const handleToggleColumn = useCallback((field: ToggleableWorkflowListColumn, visible: boolean) => {
    setColumnVisibility((current) => {
      const next = { ...current, [field]: visible };
      updateDashboardPreferences({ workflowListColumnVisibility: next });
      return next;
    });
  }, []);

  const handleLiveUpdatesChange = useCallback((enabled: boolean) => {
    setLiveUpdatesPref(enabled);
    updateDashboardPreferences({ liveUpdatesEnabled: enabled });
  }, []);

  const rememberExplicitWorkflowSelection = useCallback((workflowId: string) => {
    if (workflowId) {
      updateDashboardPreferences({ lastSelectedWorkflowId: workflowId });
    }
  }, []);

  const handlePageSizeChange = useCallback(
    (size: number) => {
      setPageSize(size);
      updateDashboardPreferences({ workflowListPageSize: size });
      resetToFirstPage();
    },
    [resetToFirstPage],
  );

  const handleResetPreferences = useCallback(() => {
    const defaults = resetDashboardPreferences();
    setSortField(defaults.workflowListSort.field);
    setSortDir(defaults.workflowListSort.direction);
    setDensity(defaults.workflowListDensity);
    setColumnVisibility(defaults.workflowListColumnVisibility);
    setLiveUpdatesPref(defaults.liveUpdatesEnabled);
    setPageSize(defaults.workflowListPageSize);
    resetToFirstPage();
  }, [resetToFirstPage]);

  const restoreTriggerFocus = useCallback(() => {
    const trigger = filterTriggerRef.current;
    window.requestAnimationFrame(() => {
      if (trigger?.isConnected) {
        trigger.focus();
      } else {
        drawerToggleRef.current?.focus();
      }
    });
  }, []);

  const closeDesktopFilter = useCallback(() => {
    setDesktopFilterField(null);
    setDraftFilters(filters);
  }, [filters]);

  const openDrawer = useCallback(
    (field: FilterField | null, trigger: HTMLElement | null) => {
      filterTriggerRef.current = trigger;
      pendingDrawerFocusRef.current = field;
      setDraftFilters(filters);
      setExpandedDrawerSections(
        new Set(
          DRAWER_FILTER_FIELDS.map(([drawerField]) => drawerField).filter(
            (drawerField) => drawerField === field || Boolean(filterSummary(drawerField, filters)),
          ),
        ),
      );
      setDrawerOpen(true);
    },
    [filters],
  );

  const closeDrawer = useCallback(
    (options: { restoreFocus?: boolean } = {}) => {
      setDrawerOpen(false);
      setDraftFilters(filters);
      if (options.restoreFocus !== false) {
        restoreTriggerFocus();
      }
    },
    [filters, restoreTriggerFocus],
  );

  const applyDraftFilters = useCallback(() => {
    setHasEditedFilters(true);
    setFilters(draftFilters);
    resetToFirstPage();
    setDrawerOpen(false);
    setDesktopFilterField(null);
    restoreTriggerFocus();
  }, [draftFilters, resetToFirstPage, restoreTriggerFocus]);

  const resetDraftFilters = useCallback(() => {
    const cleared = emptyFilters();
    setHasEditedFilters(true);
    queryClient.removeQueries({ queryKey: ['workflow-list'] });
    setDraftFilters(cleared);
    setFilters(cleared);
    resetToFirstPage();
    setDesktopFilterField(null);
  }, [queryClient, resetToFirstPage]);

  const removeActiveFilter = useCallback(
    (field: FilterField) => {
      setHasEditedFilters(true);
      const next = clearFilterField(filters, field);
      setFilters(next);
      setDraftFilters(next);
      resetToFirstPage();
      setDesktopFilterField(null);
    },
    [filters, resetToFirstPage],
  );

  useEffect(() => {
    if (desktopFilterField === null) return;
    const onMouseDown = (event: MouseEvent) => {
      const root = desktopFilterRef.current;
      if (root && !root.contains(event.target as Node)) {
        closeDesktopFilter();
      }
    };
    document.addEventListener('mousedown', onMouseDown);
    return () => document.removeEventListener('mousedown', onMouseDown);
  }, [closeDesktopFilter, desktopFilterField]);

  // Track the desktop breakpoint so the toolbar layout (Filters trigger vs.
  // per-column filters, results header vs. Actions-header "View options") stays
  // in sync with the active responsive surface. Leaving desktop unmounts the
  // table, so an open column filter closes too rather than pausing polling
  // behind a popover nobody can see or dismiss.
  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const query = window.matchMedia(DESKTOP_MEDIA_QUERY);
    const onChange = (event: MediaQueryListEvent) => {
      setIsDesktop(event.matches);
      if (!event.matches) setDesktopFilterField(null);
    };
    setIsDesktop(query.matches);
    query.addEventListener('change', onChange);
    return () => query.removeEventListener('change', onChange);
  }, []);

  // MM-964: close the dashboard preferences popover on an outside click.
  useEffect(() => {
    if (!prefsMenuOpen) return;
    const onMouseDown = (event: MouseEvent) => {
      const root = prefsMenuRef.current;
      if (root && !root.contains(event.target as Node)) {
        setPrefsMenuOpen(false);
      }
    };
    document.addEventListener('mousedown', onMouseDown);
    return () => document.removeEventListener('mousedown', onMouseDown);
  }, [prefsMenuOpen]);

  // The filter wrapper holds both the trigger and the popover, so focus is
  // scoped to the popover itself. Closing returns focus to the originating
  // filter button unless focus already moved elsewhere (e.g. an outside click).
  useEffect(() => {
    if (desktopFilterField === null) return;
    const root = desktopFilterRef.current;
    const trigger = root?.querySelector<HTMLElement>('.workflow-list-column-filter-button') ?? null;
    const frame = window.requestAnimationFrame(() => {
      root
        ?.querySelector('.workflow-list-column-filter-popover')
        ?.querySelector<HTMLElement>('input:not([disabled]), select:not([disabled]), button:not([disabled])')
        ?.focus();
    });
    return () => {
      window.cancelAnimationFrame(frame);
      const active = document.activeElement;
      const focusLeftWithPopover = !active || active === document.body || !active.isConnected;
      if (trigger?.isConnected && focusLeftWithPopover) trigger.focus();
    };
  }, [desktopFilterField]);

  // When the drawer opens, move focus to the first control of the requested
  // field (or the first control overall). This drives the keyboard "open the
  // drawer" and "navigate fields" behaviors.
  useEffect(() => {
    if (!drawerOpen) return;
    const frame = window.requestAnimationFrame(() => {
      const field = pendingDrawerFocusRef.current;
      pendingDrawerFocusRef.current = null;
      const root = drawerRef.current;
      if (!root) return;
      // Focus the requested field's first control, or fall back to the first
      // control in the filter body (not the header close button).
      const scope =
        (field && root.querySelector<HTMLElement>(`[data-filter-section="${field}"]`)) ||
        root.querySelector<HTMLElement>('.workflow-list-filter-drawer-body') ||
        root;
      const focusTarget = scope.querySelector<HTMLElement>(
        'input:not([disabled]), select:not([disabled]), button:not([disabled])',
      );
      // A control inside a collapsed section cannot take focus; use its summary.
      const collapsed = focusTarget?.closest('details:not([open])');
      (collapsed?.querySelector<HTMLElement>('summary') ?? focusTarget)?.focus();
    });
    return () => window.cancelAnimationFrame(frame);
  }, [drawerOpen]);

  const pageItems = useMemo(() => {
    const items = data?.items || [];
    return items.filter((row) => rowMatchesProgressFilter(row, filters.progress));
  }, [data?.items, filters.progress]);

  // Recorded Provider Profile labels seen on loaded pages and facets during this
  // visit, so chips stay readable while a filtered page refetches. IDs never
  // seen with a label render by stable ID.
  const providerProfileFacetItems = facetByField.providerProfile.data?.items;
  const seenProviderProfileLabelsRef = useRef(new Map<string, string>());
  const knownProviderProfiles = useMemo(() => {
    const labels = seenProviderProfileLabelsRef.current;
    const remember = (entry: ProviderProfileRef) => {
      const label = (entry.label || '').trim();
      if (label) labels.set(entry.id, label);
    };
    for (const row of data?.items || []) {
      for (const profile of row.providerProfile?.profiles || []) remember(profile);
    }
    for (const item of providerProfileFacetItems || []) {
      remember({ id: item.value, label: item.label === item.value ? null : item.label });
    }
    const entries = Array.from(labels, ([id, label]) => ({ id, label }));
    return { labels: new Map(labels), ambiguous: ambiguousProviderProfileLabels(entries) };
  }, [data?.items, providerProfileFacetItems]);
  const formatProviderProfileId = useCallback(
    (id: string) =>
      providerProfileLabel(
        { id, label: knownProviderProfiles.labels.get(id) },
        knownProviderProfiles.ambiguous,
      ),
    [knownProviderProfiles],
  );

  const sortedItems = useMemo(() => {
    return sortRows(pageItems, sortField, sortDir, knownProviderProfiles.ambiguous);
  }, [pageItems, sortField, sortDir, knownProviderProfiles.ambiguous]);
  const visibleWorkflowIds = useMemo(
    () => (data ? sortedItems.map(rowWorkflowId).filter(Boolean) : null),
    [data, sortedItems],
  );
  usePublishVisibleCollectionItems('workflow', visibleWorkflowIds);
  const detailListContext = useMemo(() => {
    const params = new URLSearchParams();
    appendFilterParams(params, filters);
    params.set('limit', String(pageSize));
    if (listCursor) params.set('nextPageToken', listCursor);
    return params;
  }, [filters, listCursor, pageSize]);

  const pageIndex = cursorStack.length;
  const pageStart = sortedItems.length > 0 ? pageIndex * pageSize + 1 : 0;
  const pageEnd = pageIndex * pageSize + sortedItems.length;
  const countSummary = displayTemporalCount(data?.count, data?.countMode);
  const hasPaginationContext = cursorStack.length > 0 || Boolean(listCursor);

  const onHeaderClick = (field: string) => {
    if (sortField === field) {
      setSortDir((current) => (current === 'asc' ? 'desc' : 'asc'));
      return;
    }
    setSortField(field);
    setSortDir(TIMESTAMP_SORT_FIELDS.has(field) || field === 'progress' ? 'desc' : 'asc');
  };

  const sortIndicator = (field: string) =>
    sortField === field ? (sortDir === 'asc' ? ' ▲' : ' ▼') : '';

  const sortAccessibilityProps = (field: string, label: string) => {
    const isSorted = sortField === field;
    const ariaSort: 'none' | 'ascending' | 'descending' = !isSorted
      ? 'none'
      : sortDir === 'asc'
        ? 'ascending'
        : 'descending';
    const defaultDirection = TIMESTAMP_SORT_FIELDS.has(field) || field === 'progress' ? 'descending' : 'ascending';
    const sortHint = !isSorted
      ? `Not sorted. Activate to sort the current page ${defaultDirection}.`
      : sortDir === 'asc'
        ? 'Sorted ascending, current page only. Activate to sort descending.'
        : 'Sorted descending, current page only. Activate to sort ascending.';
    return {
      ariaSort,
      ariaLabel: `${label}. ${sortHint}`,
      sortHint,
    };
  };

  const goNext = () => {
    const token = data?.nextPageToken?.trim();
    if (!token) return;
    setCursorStack((stack) => [...stack, listCursor ?? '']);
    setListCursor(token);
  };

  const goPrev = () => {
    if (cursorStack.length === 0) return;
    const previousStack = cursorStack.slice(0, -1);
    const previousCursor = cursorStack[cursorStack.length - 1];
    setCursorStack(previousStack);
    setListCursor(previousCursor === undefined || previousCursor === '' ? null : previousCursor);
  };

  const pageRangeSummary = sortedItems.length > 0 ? `${pageStart} - ${pageEnd}` : '0 - 0';
  const totalEntriesSummary = countSummary ? `${countSummary} total entries` : '';
  const resultsFooter = (
    <div className="queue-results-toolbar workflow-list-results-footer">
      <div className="workflow-list-footer-live">
        {!liveUpdatesPref ? (
          <span className="small">Live updates paused.</span>
        ) : null}
        {sortedItems.length > 0 ? (
          <span className="small workflow-list-sort-scope-note">{CURRENT_PAGE_SORT_NOTICE}</span>
        ) : null}
      </div>
      <div className="queue-pagination workflow-list-footer-pagination">
        <PageSizeSelector
          pageSize={pageSize}
          onPageSizeChange={handlePageSizeChange}
        />
        <div className="workflow-list-footer-page-summary" aria-label="Pagination summary">
          <span className="small">{pageRangeSummary}</span>
          {totalEntriesSummary ? <span className="small">{totalEntriesSummary}</span> : null}
        </div>
        <nav aria-label="Pagination" style={{ display: 'inline-flex', gap: '0.45rem' }}>
          <Button variant="secondary"
            type="button"
            className="queue-pagination-button"
            disabled={cursorStack.length === 0}
            onClick={goPrev}
            aria-label="Previous page"
          >
            <span aria-hidden="true">&larr;</span>
          </Button>
          <Button variant="secondary"
            type="button"
            className="queue-pagination-button"
            disabled={!data?.nextPageToken}
            onClick={goNext}
            aria-label="Next page"
          >
            <span aria-hidden="true">&rarr;</span>
          </Button>
        </nav>
      </div>
    </div>
  );
  const activeFilters = useMemo(
    () =>
      FILTER_FIELDS.map(([field, label]) => {
        if (!isFilterField(field)) return null;
        const value = filterSummary(field, filters, formatProviderProfileId);
        return value ? { field, label, value } : null;
      }).filter(
        (filter): filter is { field: FilterField; label: FilterColumn[1]; value: string } => Boolean(filter),
      ),
    [filters, formatProviderProfileId],
  );
  const hasActiveFilters = activeFilters.length > 0;
  const hasWorkflowListNotices =
    Boolean(ignoredWorkflowScopeState) ||
    filterValidationErrors.length > 0 ||
    workspaceCursorResetNotice;

  const updateDraftText = (field: 'workflowId' | 'title', value: string) => {
    setDraftFilters((current) => ({
      ...current,
      [field]: { contains: value },
    }));
  };

  const updateDraftValues = (
    field: 'status' | 'targetSkill',
    values: string[],
  ) => {
    setDraftFilters((current) => {
      const dedupedValues = uniqueValues(values);
      if (dedupedValues.length === 0) {
        return { ...current, [field]: { ...emptyValueFilter(), mode: current[field].mode } };
      }
      return {
        ...current,
        [field]: { ...current[field], values: dedupedValues, blank: '' },
      };
    });
  };

  const updateDraftValueMode = (
    field: 'status' | 'targetSkill',
    mode: ValueFilter['mode'],
  ) => {
    setDraftFilters((current) => ({
      ...current,
      [field]: { ...current[field], mode },
    }));
  };

  const updateDraftProviderProfile = (patch: Partial<ProviderProfileFilter>) => {
    setDraftFilters((current) => ({
      ...current,
      providerProfile: { ...current.providerProfile, ...patch },
    }));
  };

  const updateDraftProviderProfileSelection = (patch: Partial<ProviderProfileSelection>) => {
    setDraftFilters((current) => {
      const profile = current.providerProfile;
      return {
        ...current,
        providerProfile: { ...profile, [profile.mode]: { ...profile[profile.mode], ...patch } },
      };
    });
  };

  const updateDraftRepository = (value: string) => {
    setDraftFilters((current) => ({
      ...current,
      repository: { ...current.repository, mode: 'include', values: [], exactText: value },
    }));
  };

  const updateDraftDate = (field: 'scheduledFor' | 'updatedAt' | 'createdAt' | 'closedAt', patch: DateFilter) => {
    setDraftFilters((current) => ({ ...current, [field]: { ...current[field], ...patch } }));
  };

  const updateDraftProgress = (patch: Partial<ProgressFilter>) => {
    setDraftFilters((current) => ({
      ...current,
      progress: { ...current.progress, ...patch },
    }));
  };

  const valueOptionsForField = (field: FilterField): string[] => {
    const facetKey = facetForFilterField(field);
    const facetData = facetKey ? facetByField[facetKey].data : undefined;
    const facetValues =
      facetData && facetData.facet === facetKey ? facetData.items.map((item) => item.value) : [];
    if (field === 'status') return uniqueValues([...facetValues, ...TEMPORAL_STATUSES]);
    if (field === 'providerProfile') {
      // Applied and staged IDs stay selectable even when a facet fails,
      // truncates, or omits them.
      return uniqueValues([
        ...filters.providerProfile.include.values,
        ...filters.providerProfile.exclude.values,
        ...draftFilters.providerProfile.include.values,
        ...draftFilters.providerProfile.exclude.values,
        ...facetValues,
        ...(data?.items || []).flatMap((row) =>
          (row.providerProfile?.profiles || []).map((profile) => profile.id),
        ),
      ]);
    }
    if (field === 'targetSkill') {
      return uniqueValues([
        ...filters.targetSkill.values,
        ...draftFilters.targetSkill.values,
        ...facetValues,
        ...(data?.items || []).flatMap((row) => [row.targetSkill, ...(row.taskSkills || [])]),
      ]);
    }
    if (field === 'repository') {
      return uniqueValues([
        ...filters.repository.values,
        ...draftFilters.repository.values,
        ...facetValues,
        ...(data?.items || []).map((row) => row.repository),
      ]);
    }
    return [];
  };

  const renderFacetNotice = (field: FilterField) => {
    const facetKey = facetForFilterField(field);
    if (!facetKey) return null;
    const facetQuery = facetByField[facetKey];
    if (field === 'providerProfile' && providerProfileFacetQuery.isFetchNextPageError) {
      return (
        <p className="small workflow-list-facet-notice" role="status">
          More Provider Profile values unavailable. Previously loaded values are still available.
        </p>
      );
    }
    if (facetQuery.isError || facetQuery.data?.source === 'current_page_fallback') {
      return (
        <p className="small workflow-list-facet-notice" role="status">
          Facet values unavailable. Showing current page values only.
        </p>
      );
    }
    if (facetQuery.isFetching) {
      return <p className="small workflow-list-facet-notice">Loading facet values...</p>;
    }
    // Status values are a fixed list and Provider Profiles page with their own
    // "Load more" action; Skill and Repo search past the first page here.
    if ((field === 'targetSkill' || field === 'repository') && facetQuery.data?.truncated) {
      const selected = field === 'targetSkill' ? draftFilters.targetSkill.values : draftFilters.repository.values;
      return (
        <FacetMoreValues
          apiBase={payload.apiBase}
          facet={field}
          label={field === 'targetSkill' ? 'Skill' : 'Repo'}
          filterParams={facetScopeParams(clearFilterField(filters, field))}
          selected={selected}
          onSelect={(value) => {
            if (field === 'targetSkill') {
              updateDraftValues('targetSkill', [...draftFilters.targetSkill.values, value]);
              return;
            }
            setDraftFilters((current) => ({
              ...current,
              repository: { ...current.repository, mode: 'include', values: [value], exactText: '' },
            }));
          }}
        />
      );
    }
    return null;
  };

  // Renders one filter's controls bound to the draft filter state. Edits stage
  // into `draftFilters` until the user applies them.
  const renderFilterControl = (field: FilterField) => {
    if (field === 'workflowId' || field === 'title') {
      const label = field === 'workflowId' ? 'ID' : 'Title';
      const draft = draftFilters[field];
      return (
        <div className="queue-inline-filter workflow-list-filter-control">
          <label>
            {label} filter value
            <input
              type="text"
              value={draft.contains || ''}
              placeholder={field === 'workflowId' ? 'id starts with…' : 'title contains…'}
              title={
                field === 'workflowId'
                  ? 'Prefix match: finds workflow IDs that start with this text.'
                  : 'Finds titles that contain this text anywhere (case-insensitive). ' +
                    'One or two characters match whole words only.'
              }
              onChange={(event) => updateDraftText(field, event.target.value)}
            />
          </label>
        </div>
      );
    }

    if (field === 'status') {
      const draft = draftFilters.status;
      return (
        <div className="queue-inline-filter workflow-list-filter-control">
          <label>
            Status filter mode
            <select
              value={draft.mode}
              onChange={(event) => updateDraftValueMode('status', event.target.value as ValueFilter['mode'])}
            >
              <option value="include">Include selected</option>
              <option value="exclude">Exclude selected</option>
            </select>
          </label>
          <FilterPillMultiSelect
            values={draft.values}
            options={[...TEMPORAL_STATUSES]}
            formatValue={formatStatusLabel}
            renderValue={(value) => <WorkflowLifecycleStatusPill status={value} enableMotion={false} />}
            ariaLabelAdd="Status filter value"
            ariaLabelSelected="Selected status filters"
            addPlaceholder="Add status"
            emptyMessage="No status filters selected"
            onChange={(next) => updateDraftValues('status', next.map((value) => value.toLowerCase()))}
          />
          {renderFacetNotice('status')}
        </div>
      );
    }

    if (field === 'progress') {
      const draft = draftFilters.progress;
      return (
        <div className="queue-inline-filter workflow-list-filter-control">
          <div className="workflow-list-progress-range">
            <label>
              Completion from percent
              <input
                type="number"
                min="0"
                max="100"
                value={draft.pctFrom || ''}
                onChange={(event) => updateDraftProgress({ pctFrom: event.target.value })}
              />
            </label>
            <label>
              Completion to percent
              <input
                type="number"
                min="0"
                max="100"
                value={draft.pctTo || ''}
                onChange={(event) => updateDraftProgress({ pctTo: event.target.value })}
              />
            </label>
          </div>
          <fieldset className="workflow-list-progress-filter-group">
            <legend>Buckets</legend>
            {PROGRESS_BUCKET_OPTIONS.map((bucket) => (
              <label className="checkbox" key={bucket}>
                <input
                  type="checkbox"
                  checked={draft.bucketIn.includes(bucket)}
                  onChange={(event) => {
                    const bucketIn = event.target.checked
                      ? ([...draft.bucketIn, bucket].filter((value, index, values) => values.indexOf(value) === index) as ProgressBucket[])
                      : draft.bucketIn.filter((value) => value !== bucket);
                    updateDraftProgress({ bucketIn });
                  }}
                />
                {formatProgressBucket(bucket)}
              </label>
            ))}
          </fieldset>
          <fieldset className="workflow-list-progress-filter-group">
            <legend>Signals</legend>
            {PROGRESS_SIGNAL_OPTIONS.map((signal) => (
              <label className="checkbox" key={signal}>
                <input
                  type="checkbox"
                  checked={draft.signalIn.includes(signal)}
                  onChange={(event) => {
                    const signalIn = event.target.checked
                      ? ([...draft.signalIn, signal].filter((value, index, values) => values.indexOf(value) === index) as ProgressSignal[])
                      : draft.signalIn.filter((value) => value !== signal);
                    updateDraftProgress({ signalIn });
                  }}
                />
                {formatProgressSignal(signal)}
              </label>
            ))}
          </fieldset>
          <label>
            Current step title
            <input
              type="text"
              value={draft.stepTitleContains || ''}
              placeholder="contains text..."
              onChange={(event) => updateDraftProgress({ stepTitleContains: event.target.value })}
            />
          </label>
          <label>
            Progress blank values
            <select
              value={draft.blank || ''}
              onChange={(event) =>
                updateDraftProgress({
                  blank: event.target.value as NonNullable<ProgressFilter['blank']>,
                })
              }
            >
              <option value="">Ignore blanks</option>
              <option value="include">Include no progress data</option>
              <option value="exclude">Exclude no progress data</option>
            </select>
          </label>
        </div>
      );
    }

    if (field === 'repository') {
      const repositoryOptions = valueOptionsForField('repository');
      return (
        <div className="queue-inline-filter workflow-list-filter-control">
          <label>
            Repository filter value
            <input
              type="text"
              value={draftFilters.repository.exactText || ''}
              placeholder="repo starts with…"
              title="Prefix match: finds repository names that start with this text."
              onChange={(event) => updateDraftRepository(event.target.value)}
            />
          </label>
          {repositoryOptions.length > 0 ? (
            <label>
              Repository values
              <select
                aria-label="Repository value selection"
                value={draftFilters.repository.values[0] || ''}
                onChange={(event) => {
                  setDraftFilters((current) => ({
                    ...current,
                    repository: {
                      ...current.repository,
                      mode: 'include',
                      values: event.target.value ? [event.target.value] : [],
                      exactText: event.target.value ? '' : current.repository.exactText || '',
                    },
                  }));
                }}
              >
                <option value="">Repository values</option>
                {repositoryOptions.map((repo) => (
                  <option key={repo} value={repo}>
                    {repo}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
          {renderFacetNotice('repository')}
        </div>
      );
    }

    if (field === 'providerProfile') {
      const draft = draftFilters.providerProfile;
      const selection = draft[draft.mode];
      const opposite = draft[draft.mode === 'include' ? 'exclude' : 'include'];
      const profileOptions = valueOptionsForField('providerProfile').filter((id) => !opposite.values.includes(id));
      const facetData = facetByField.providerProfile.data;
      const profileCounts = new Map(
        (facetData?.facet === 'providerProfile' ? facetData.items : []).map((item) => [
          item.value,
          item.count,
        ]),
      );
      const stateCounts = new Map(
        (facetData?.facet === 'providerProfile' ? facetData.stateItems || [] : []).map((item) => [
          item.value,
          item.count,
        ]),
      );
      return (
        <div className="queue-inline-filter workflow-list-filter-control">
          <label>
            Provider Profile filter mode
            <select
              value={draft.mode}
              onChange={(event) =>
                updateDraftProviderProfile({ mode: event.target.value as ProviderProfileFilter['mode'] })
              }
            >
              <option value="include">Include selected</option>
              <option value="exclude">Exclude selected</option>
            </select>
          </label>
          <FilterPillMultiSelect
            values={selection.values}
            options={profileOptions}
            formatValue={(id) => {
              const label = formatProviderProfileId(id);
              const count = profileCounts.get(id);
              return typeof count === 'number' ? `${label} (${count})` : label;
            }}
            ariaLabelAdd="Provider Profile filter value"
            ariaLabelSelected="Selected Provider Profile filters"
            addPlaceholder="Add Provider Profile"
            emptyMessage="No Provider Profiles selected"
            onChange={(next) => updateDraftProviderProfileSelection({ values: uniqueValues(next) })}
          />
          <fieldset className="workflow-list-progress-filter-group">
            <legend>Selection states</legend>
            {PROVIDER_PROFILE_ABSENCE_STATES.map((state) => {
              const count = stateCounts.get(state);
              return (
                <label className="checkbox" key={state}>
                  <input
                    type="checkbox"
                    checked={selection.states.includes(state)}
                    disabled={opposite.states.includes(state)}
                    onChange={(event) =>
                      updateDraftProviderProfileSelection({
                        states: event.target.checked
                          ? [...selection.states.filter((entry) => entry !== state), state]
                          : selection.states.filter((entry) => entry !== state),
                      })
                    }
                  />
                  {PROVIDER_PROFILE_STATE_LABELS[state]}
                  {typeof count === 'number' ? ` (${count})` : ''}
                </label>
              );
            })}
          </fieldset>
          <p className="small">Include and exclude selections apply together. Switch modes to edit each selection.</p>
          {renderFacetNotice('providerProfile')}
          {providerProfileFacetQuery.hasNextPage ? (
            <Button variant="secondary"
              type="button"
              disabled={providerProfileFacetQuery.isFetching}
              onClick={() => {
                if (!providerProfileFacetQuery.isFetching) {
                  void providerProfileFacetQuery.fetchNextPage({ cancelRefetch: false });
                }
              }}
            >
              {providerProfileFacetQuery.isFetchNextPageError
                ? 'Retry loading Provider Profiles'
                : 'Load more Provider Profiles'}
            </Button>
          ) : null}
        </div>
      );
    }

    if (field === 'targetRuntime') {
      // Legacy runtime constraints from older links stay visible with their
      // original runtime meaning; new runtime constraints cannot be authored.
      return (
        <div className="queue-inline-filter workflow-list-filter-control">
          <p className="small workflow-list-facet-notice" role="note">
            Legacy runtime constraint from an older link:{' '}
            <strong>{summarizeValues(draftFilters.targetRuntime, formatRuntimeLabel, { maxVisibleValues: 3 })}</strong>.
            Runtime is not a Provider Profile; remove this constraint to filter by Provider Profile.
          </p>
          <Button variant="secondary"
            type="button"
            onClick={() =>
              setDraftFilters((current) => ({ ...current, targetRuntime: emptyValueFilter() }))
            }
          >
            Remove legacy runtime constraint
          </Button>
        </div>
      );
    }

    if (field === 'targetSkill') {
      const skillOptions = valueOptionsForField('targetSkill');
      const draft = draftFilters.targetSkill;
      return (
        <div className="queue-inline-filter workflow-list-filter-control">
          <label>
            Skill filter mode
            <select
              value={draft.mode}
              onChange={(event) => updateDraftValueMode('targetSkill', event.target.value as ValueFilter['mode'])}
            >
              <option value="include">Include selected</option>
              <option value="exclude">Exclude selected</option>
            </select>
          </label>
          <FilterPillMultiSelect
            values={draft.values}
            options={skillOptions}
            ariaLabelAdd="Skill filter value"
            ariaLabelSelected="Selected skill filters"
            addPlaceholder="Add skill"
            emptyMessage="No skill filters selected"
            onChange={(next) => updateDraftValues('targetSkill', next)}
          />
          {renderFacetNotice('targetSkill')}
        </div>
      );
    }

    if (field === 'scheduledFor' || field === 'updatedAt' || field === 'createdAt' || field === 'closedAt') {
      const label =
        field === 'scheduledFor'
          ? 'Scheduled'
          : field === 'updatedAt'
            ? 'Updated'
            : field === 'createdAt'
              ? 'Created'
              : 'Finished';
      const draft = draftFilters[field];
      return (
        <div className="queue-inline-filter workflow-list-filter-control">
          <label>
            {label} from
            <input
              type="date"
              value={draft.from || ''}
              onChange={(event) => updateDraftDate(field, { from: event.target.value })}
            />
          </label>
          <label>
            {label} to
            <input
              type="date"
              value={draft.to || ''}
              onChange={(event) => updateDraftDate(field, { to: event.target.value })}
            />
          </label>
          {field !== 'createdAt' && field !== 'updatedAt' ? (
            <label>
              {label} blank values
              <select
                value={draft.blank || ''}
                onChange={(event) =>
                  updateDraftDate(field, { blank: event.target.value as NonNullable<DateFilter['blank']> })
                }
              >
                <option value="">Ignore blanks</option>
                <option value="include">Include blanks</option>
                <option value="exclude">Exclude blanks</option>
              </select>
            </label>
          ) : null}
        </div>
      );
    }

    return null;
  };

  // The "View options" control is a single instance whose placement follows the
  // active surface: an icon button in the Actions header on desktop, a compact
  // overflow button in the mobile toolbar, and the labelled button in the
  // desktop results header otherwise.
  const renderViewOptions = (variant: 'text' | 'icon' | 'overflow') => (
    <div
      className={`workflow-list-view-options${variant === 'text' ? '' : ` workflow-list-view-options--${variant}`}`}
      ref={prefsMenuRef}
    >
      <Button variant={variant === 'overflow' ? 'ghost' : 'secondary'}
        type="button"
        className={
          variant === 'text'
            ? ' workflow-list-view-options-trigger'
            : `workflow-list-view-options-trigger workflow-list-view-options-trigger--${variant}`
        }
        aria-haspopup="dialog"
        aria-expanded={prefsMenuOpen}
        aria-label="View options"
        title={variant === 'text' ? undefined : 'View options'}
        onClick={() => setPrefsMenuOpen((open) => !open)}
      >
        {variant === 'overflow' ? (
          <svg
            aria-hidden="true"
            className="workflow-list-view-options-icon"
            viewBox="0 0 16 16"
            focusable="false"
          >
            <g fill="currentColor">
              <circle cx="3" cy="8" r="1.5" />
              <circle cx="8" cy="8" r="1.5" />
              <circle cx="13" cy="8" r="1.5" />
            </g>
          </svg>
        ) : variant === 'icon' ? (
          <svg
            aria-hidden="true"
            className="workflow-list-view-options-icon"
            viewBox="0 0 16 16"
            focusable="false"
          >
            <g fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round">
              <line x1="2.5" y1="4.5" x2="13.5" y2="4.5" />
              <line x1="2.5" y1="8" x2="13.5" y2="8" />
              <line x1="2.5" y1="11.5" x2="13.5" y2="11.5" />
              <circle cx="6" cy="4.5" r="1.7" fill="currentColor" stroke="none" />
              <circle cx="10.5" cy="8" r="1.7" fill="currentColor" stroke="none" />
              <circle cx="5" cy="11.5" r="1.7" fill="currentColor" stroke="none" />
            </g>
          </svg>
        ) : (
          'View options'
        )}
      </Button>
      {prefsMenuOpen ? (
        <div
          className="workflow-list-view-options-popover"
          role="dialog"
          aria-label="Workflow list view options"
          onKeyDown={(event) => {
            if (event.key === 'Escape') {
              event.stopPropagation();
              setPrefsMenuOpen(false);
            }
          }}
        >
          <fieldset className="workflow-list-view-options-group">
            <legend>Density</legend>
            <label className="checkbox">
              <input
                type="radio"
                name="workflow-list-density"
                checked={density === 'comfortable'}
                onChange={() => handleDensityChange('comfortable')}
              />
              Comfortable
            </label>
            <label className="checkbox">
              <input
                type="radio"
                name="workflow-list-density"
                checked={density === 'compact'}
                onChange={() => handleDensityChange('compact')}
              />
              Compact
            </label>
          </fieldset>
          <fieldset className="workflow-list-view-options-group">
            <legend>Columns</legend>
            {TABLE_COLUMNS.filter((column) =>
              (TOGGLEABLE_WORKFLOW_LIST_COLUMNS as readonly string[]).includes(column.field),
            ).map((column) => (
              <label className="checkbox" key={column.field}>
                <input
                  type="checkbox"
                  checked={isColumnVisible(column.field)}
                  onChange={(event) =>
                    handleToggleColumn(
                      column.field as ToggleableWorkflowListColumn,
                      event.target.checked,
                    )
                  }
                />
                {column.label}
              </label>
            ))}
          </fieldset>
          <fieldset className="workflow-list-view-options-group">
            <legend>Live updates</legend>
            <label className="checkbox">
              <input
                type="checkbox"
                checked={liveUpdatesPref}
                onChange={(event) => handleLiveUpdatesChange(event.target.checked)}
              />
              Poll for live updates
            </label>
          </fieldset>
          <div className="workflow-list-view-options-actions">
            <Button variant="ghost"
              type="button"
              onClick={handleResetPreferences}
              aria-label="Reset dashboard preferences to defaults"
            >
              Reset to defaults
            </Button>
          </div>
        </div>
      ) : null}
    </div>
  );

  // Cards have no column headers, so narrow layouts sort from this toolbar
  // control instead of the filter drawer. The visible face shows the current
  // sort compactly ("Updated ↓"); a transparent native select covers it so a
  // tap opens the platform list with full labels ("Newest update").
  const renderSortControl = () => {
    const current = `${sortField}:${sortDir}`;
    const options = TABLE_COLUMNS.filter((column) => column.sortable).flatMap((column) =>
      (['desc', 'asc'] as const).map((direction) => ({
        value: `${column.field}:${direction}`,
        label: sortOptionLabel(column.field, direction),
      })),
    );
    if (!options.some((option) => option.value === current)) {
      options.unshift({ value: current, label: sortOptionLabel(sortField, sortDir) });
    }
    return (
      <div className="workflow-list-sort-control">
        <span className="workflow-list-sort-face" aria-hidden="true">
          {sortButtonLabel(sortField, sortDir)}
        </span>
        <select
          aria-label="Sort workflows"
          value={current}
          title={CURRENT_PAGE_SORT_NOTICE}
          onChange={(event) => {
            const [field, direction] = event.target.value.split(':');
            if (!field || (direction !== 'asc' && direction !== 'desc')) return;
            setSortField(field);
            setSortDir(direction);
          }}
        >
          {options.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      </div>
    );
  };

  // Desktop entry point to the full advanced-filters drawer. When the results
  // header row is dropped on desktop, the per-column buttons only cover
  // TABLE_COLUMN_FILTER_FIELDS, so this keeps every drawer-only field (ID, Skill,
  // Scheduled, Created, Finished, and any column hidden via View options)
  // reachable and surfaces the active-filter count so those filters can still be
  // reviewed and cleared without hand-editing the URL.
  const renderAdvancedFiltersTrigger = () => (
    <button
      type="button"
      className={`workflow-list-advanced-filters-trigger${hasActiveFilters ? ' is-active' : ''}`}
      ref={drawerToggleRef}
      aria-haspopup="dialog"
      aria-expanded={drawerOpen}
      aria-label={
        hasActiveFilters
          ? `Advanced filters. ${activeFilters.length} active.`
          : 'Advanced filters'
      }
      title="Advanced filters"
      onClick={(event) => openDrawer(null, event.currentTarget)}
    >
      <svg
        aria-hidden="true"
        className="workflow-list-advanced-filters-icon"
        viewBox="0 0 16 16"
        focusable="false"
      >
        <path d="M2 4h12v1.6H2V4ZM4.5 7.2h7v1.6h-7V7.2ZM6.5 10.4h3v1.6h-3v-1.6Z" />
      </svg>
      {hasActiveFilters ? (
        <span className="workflow-list-advanced-filters-count" aria-hidden="true">
          {activeFilters.length}
        </span>
      ) : null}
    </button>
  );

  // Desktop promotes the per-column filter buttons and an Actions-header "View
  // options" icon when that header is available. Keep the labelled header
  // controls as a fallback for active-filter empty/loading states and for
  // desktop tables without the Actions column.
  const visibleDrawerFields = DRAWER_FILTER_FIELDS.filter(
    ([field]) =>
      field !== 'targetRuntime' ||
      filters.targetRuntime.values.length > 0 ||
      draftFilters.targetRuntime.values.length > 0,
  );
  const activeDrawerSectionCount = visibleDrawerFields.filter(([field]) =>
    Boolean(filterSummary(field, draftFilters, formatProviderProfileId)),
  ).length;

  const filterTrigger = (
    <button
      type="button"
      className={`workflow-list-filter-trigger${hasActiveFilters ? ' is-active' : ''}`}
      ref={drawerToggleRef}
      aria-haspopup="dialog"
      aria-expanded={drawerOpen}
      onClick={(event) => openDrawer(null, event.currentTarget)}
    >
      <svg
        aria-hidden="true"
        className="workflow-list-filter-trigger-icon"
        viewBox="0 0 16 16"
        focusable="false"
      >
        <path d="M2 4h12v1.6H2V4ZM4.5 7.2h7v1.6h-7V7.2ZM6.5 10.4h3v1.6h-3v-1.6Z" />
      </svg>
      <span>Filters</span>
      {hasActiveFilters ? (
        <span className="workflow-list-filter-trigger-count" aria-hidden="true">
          {activeFilters.length}
        </span>
      ) : null}
    </button>
  );
  const activeFilterChips = hasActiveFilters ? (
    <div className="workflow-list-filter-chips" aria-label="Active filters" aria-live="polite">
      {activeFilters.map(({ field, label, value }) => (
        <span className="workflow-list-filter-chip" key={`${label}:${value}`}>
          <button
            type="button"
            className="workflow-list-filter-chip-open"
            data-filter-field={field}
            onClick={(event) => openDrawer(field, event.currentTarget)}
            aria-label={`${label} filter: ${value}`}
          >
            <span>{label}</span>
            <strong>{value}</strong>
          </button>
          <button
            type="button"
            className="workflow-list-filter-chip-remove"
            onClick={() => removeActiveFilter(field)}
            aria-label={`Remove ${label} filter`}
          >
            ×
          </button>
        </span>
      ))}
    </div>
  ) : null;

  const tableHasRows = !isLoading && !isError && sortedItems.length > 0;
  const showViewOptionsIcon = isDesktop && actionsEnabled && tableHasRows;
  const showResultsHeader =
    !isDesktop || (!showViewOptionsIcon && (hasActiveFilters || (tableHasRows && !actionsEnabled)));

  return (
    <div className="stack">
      <h1 className="sr-only">Workflows</h1>
      <RouterSearchListener onSearchChange={adoptUrlSearch} />
      {hasWorkflowListNotices ? (
        <section className="workflow-list-notices-deck" aria-label="Workflow list notices">
          {ignoredWorkflowScopeState ? (
            <div className="notice warning">
              Workflow scope filters are not available on Workflows. Showing workflow runs only.
            </div>
          ) : null}
          {filterValidationErrors.length > 0 ? (
            <div className="notice error" role="alert">
              {filterValidationErrors.map((message) => (
                <div key={message}>{message}</div>
              ))}
            </div>
          ) : null}
          {workspaceCursorResetNotice ? (
            <div className="notice" role="status">
              Saved pagination was no longer available. Showing the first page.
              <Button variant="secondary"
                type="button"
                onClick={() => setWorkspaceCursorResetNotice(false)}
              >
                Dismiss
              </Button>
            </div>
          ) : null}
        </section>
      ) : null}

      {drawerOpen ? (
        <div
          className="workflow-list-filter-drawer-overlay"
          onMouseDown={(event) => {
            if (event.target === event.currentTarget) closeDrawer();
          }}
        >
          <div
            className="workflow-list-filter-drawer"
            role="dialog"
            aria-modal="true"
            aria-label="Advanced filters"
            ref={drawerRef}
            onKeyDown={(event) => {
              if (event.key === 'Escape') {
                event.stopPropagation();
                closeDrawer();
                return;
              }
              if (event.key === 'Tab') {
                // Trap focus inside the modal drawer so keyboard users cannot
                // Tab/Shift+Tab into the inert background while it is open.
                const root = drawerRef.current;
                if (!root) return;
                const focusable = Array.from(
                  root.querySelectorAll<HTMLElement>(
                    'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])',
                  ),
                ).filter(
                  (element) => element.tagName === 'SUMMARY' || !element.closest('details:not([open])'),
                );
                const first = focusable[0];
                const last = focusable[focusable.length - 1];
                if (!first || !last) {
                  event.preventDefault();
                  return;
                }
                const active = document.activeElement as HTMLElement | null;
                if (event.shiftKey) {
                  if (active === first || !root.contains(active)) {
                    event.preventDefault();
                    last.focus();
                  }
                } else if (active === last || !root.contains(active)) {
                  event.preventDefault();
                  first.focus();
                }
                return;
              }
              if (
                event.key === 'Enter' &&
                event.target instanceof HTMLInputElement &&
                !event.defaultPrevented
              ) {
                event.preventDefault();
                applyDraftFilters();
              }
            }}
          >
            <header className="workflow-list-filter-drawer-header">
              <div>
                <h2 className="workflow-list-filter-drawer-title">Advanced filters</h2>
                {activeDrawerSectionCount > 0 ? (
                  <p className="small workflow-list-filter-drawer-count">
                    {activeDrawerSectionCount === 1 ? '1 section active' : `${activeDrawerSectionCount} sections active`}
                  </p>
                ) : null}
              </div>
              <button
                type="button"
                className="workflow-list-filter-drawer-close"
                onClick={() => closeDrawer()}
                aria-label="Close filters"
              >
                <span aria-hidden="true">×</span>
              </button>
            </header>
            <div className="workflow-list-filter-drawer-body">
              {visibleDrawerFields.map(([field, label]) => {
                const summary = filterSummary(field, draftFilters, formatProviderProfileId);
                return (
                  <section
                    key={field}
                    className="workflow-list-filter-section"
                    data-filter-section={field}
                    aria-label={`${label} filter`}
                  >
                    <details
                      className="workflow-list-filter-section-disclosure"
                      open={expandedDrawerSections.has(field)}
                      onToggle={(event) => {
                        const isOpen = event.currentTarget.open;
                        setExpandedDrawerSections((current) => {
                          if (current.has(field) === isOpen) return current;
                          const next = new Set(current);
                          if (isOpen) next.add(field);
                          else next.delete(field);
                          return next;
                        });
                      }}
                    >
                      <summary className="workflow-list-filter-section-summary">
                        <span className="workflow-list-filter-section-label">{label}</span>
                        <span
                          className={`workflow-list-filter-section-value${summary ? ' is-active' : ''}`}
                        >
                          {summary || 'Any'}
                        </span>
                      </summary>
                      {renderFilterControl(field)}
                    </details>
                  </section>
                );
              })}
            </div>
            <footer className="workflow-list-filter-drawer-actions workflow-list-filter-actions">
              {isDesktop ? (
                <>
                  <Button variant="ghost"
                    type="button"
                    onClick={resetDraftFilters}
                    disabled={!hasActiveFilters}
                    aria-label="Reset filters"
                  >
                    Reset
                  </Button>
                  <Button variant="ghost"
                    type="button"
                    onClick={() => closeDrawer()}
                    aria-label="Cancel filters"
                  >
                    Cancel
                  </Button>
                  <Button variant="secondary"
                    type="button"
                    onClick={applyDraftFilters}
                    aria-label="Apply filters"
                  >
                    Apply
                  </Button>
                </>
              ) : (
                // The mobile bottom sheet dismisses through its close button,
                // Escape, or the backdrop, so its footer carries only the two
                // decisions: clear everything or see the filtered list.
                <>
                  <Button variant="ghost"
                    type="button"
                    onClick={resetDraftFilters}
                    disabled={!hasActiveFilters && activeDrawerSectionCount === 0}
                  >
                    Clear all
                  </Button>
                  <Button variant="primary" type="button" onClick={applyDraftFilters}>
                    Show results
                  </Button>
                </>
              )}
            </footer>
          </div>
        </div>
      ) : null}

      <section
        ref={workflowListRegionRef}
        className="queue-layouts panel--data workflow-list-data-slab"
        aria-label="Workflow list"
        tabIndex={focusListOnWorkspaceReturn ? -1 : undefined}
      >
        {showResultsHeader ? (
          // Mobile gets one row of Filters, the current sort, and a compact View
          // options overflow, with active chips on their own row below.
          isDesktop ? (
            <header className="workflow-list-results-header">
              <div className="workflow-list-filter-bar">
                {filterTrigger}
                {activeFilterChips}
              </div>
              {renderViewOptions('text')}
            </header>
          ) : (
            <header className="workflow-list-results-header">
              <div className="workflow-list-mobile-toolbar">
                {filterTrigger}
                {renderSortControl()}
                {renderViewOptions('overflow')}
              </div>
              {activeFilterChips}
            </header>
          )
        ) : null}
        {isLoading ? (
          <LoadingPlaceholder
            surface="workflow-list"
            region="results"
            variant="table"
            density={density === 'compact' ? 'compact' : 'normal'}
            preserveContext
            className="workflow-list-empty-message"
          />
        ) : isError ? (
          <>
            <div className="notice error workflow-list-empty-message">{(error as Error).message}</div>
            {resultsFooter}
          </>
        ) : (
          <>
            {/* Mount only the layout this viewport shows; list state lives above
                both, so a breakpoint change keeps sort, filters and density. */}
            {isDesktop ? (
            <div className="queue-table-wrapper" data-layout="table" data-density={density}>
                <table>
                  <colgroup>
                    {visibleColumns.map((column) => (
                      <col key={column.field} className={column.colClassName} data-column={column.field} />
                    ))}
                    {actionsEnabled ? <col className="queue-table-column-actions" /> : null}
                  </colgroup>
                  <thead>
                    <tr>
                      {visibleColumns.map(({ field, label, sortable }) => {
                        const { ariaSort, ariaLabel, sortHint } = sortAccessibilityProps(field, label);
                        const filterField = TABLE_COLUMN_FILTER_FIELDS[field];
                        const filterValue = filterField
                          ? filterSummary(filterField, filters, formatProviderProfileId)
                          : '';
                        const isFilterOpen = filterField === desktopFilterField;
                        return (
                          <th
                            key={field}
                            aria-sort={sortable ? ariaSort : undefined}
                            className="workflow-list-header-cell"
                            data-column={field}
                          >
                            {filterField ? (
                              <WorkflowColumnHeader
                                label={
                                  sortable ? (
                                    <button
                                      type="button"
                                      className="table-sort-button"
                                      onClick={() => onHeaderClick(field)}
                                      aria-label={ariaLabel}
                                      title={CURRENT_PAGE_SORT_NOTICE}
                                    >
                                      {label}
                                      {sortIndicator(field)}
                                      <span className="sr-only">{sortHint}</span>
                                    </button>
                                  ) : (
                                    <span className="workflow-list-static-header">{label}</span>
                                  )
                                }
                                filterButton={
                                  <WorkflowColumnFilterButton
                                    active={Boolean(filterValue)}
                                    expanded={isFilterOpen}
                                    ariaLabel={
                                      filterValue
                                        ? `${label} column filter: ${filterValue}`
                                        : `${label} filter. No filter applied.`
                                    }
                                    onClick={() => {
                                      setDraftFilters(filters);
                                      setDesktopFilterField((current) => (current === filterField ? null : filterField));
                                    }}
                                  />
                                }
                                filterRef={isFilterOpen ? desktopFilterRef : null}
                              >
                                  {isFilterOpen ? (
                                    <div
                                      className="workflow-list-column-filter-popover"
                                      role="dialog"
                                      aria-label={`${label} filter`}
                                      onKeyDown={(event) => {
                                        if (event.key === 'Escape') {
                                          event.stopPropagation();
                                          closeDesktopFilter();
                                        }
                                        if (
                                          event.key === 'Enter' &&
                                          event.target instanceof HTMLInputElement &&
                                          !event.defaultPrevented
                                        ) {
                                          event.preventDefault();
                                          applyDraftFilters();
                                        }
                                      }}
                                    >
                                      <div className="workflow-list-column-filter-title">{label} filter</div>
                                      {renderFilterControl(filterField)}
                                      <div className="workflow-list-filter-actions">
                                        <Button variant="ghost"
                                          type="button"
                                          onClick={() => removeActiveFilter(filterField)}
                                          disabled={!filterValue}
                                          aria-label={`Reset ${label} filter`}
                                        >
                                          Reset
                                        </Button>
                                        <Button variant="ghost"
                                          type="button"
                                          onClick={closeDesktopFilter}
                                          aria-label={`Cancel ${label} filter`}
                                        >
                                          Cancel
                                        </Button>
                                        <Button variant="secondary"
                                          type="button"
                                          onClick={applyDraftFilters}
                                          aria-label={`Apply ${label} filter`}
                                        >
                                          Apply
                                        </Button>
                                      </div>
                                    </div>
                                  ) : null}
                              </WorkflowColumnHeader>
                            ) : sortable ? (
                              <button
                                type="button"
                                className="table-sort-button"
                                onClick={() => onHeaderClick(field)}
                                aria-label={ariaLabel}
                                title={CURRENT_PAGE_SORT_NOTICE}
                              >
                                {label}
                                {sortIndicator(field)}
                                <span className="sr-only">{sortHint}</span>
                              </button>
                            ) : (
                              <span className="workflow-list-static-header">{label}</span>
                            )}
                          </th>
                        );
                      })}
                      {actionsEnabled ? (
                        <th scope="col" className="queue-table-actions-header">
                          <div className="queue-table-actions-header-inner">
                            <span>Actions</span>
                            {showViewOptionsIcon ? renderAdvancedFiltersTrigger() : null}
                            {showViewOptionsIcon ? renderViewOptions('icon') : null}
                          </div>
                        </th>
                      ) : null}
                    </tr>
                  </thead>
                  <tbody>
                    {sortedItems.map((row) => {
                      const statusSupplements = statusSupplementItems(row);
                      const progress = formatProgress(row);
                      const updatedAt = rowUpdatedAt(row);
                      return (
                        <tr key={rowWorkflowId(row)}>
                          <td className="queue-table-cell-workflow">
                            <a
                              href={workflowDetailHref(rowWorkflowId(row), detailListContext)}
                              className="workflow-list-row-title"
                              onClick={() => rememberExplicitWorkflowSelection(rowWorkflowId(row))}
                            >
                              {row.title}
                            </a>
                          </td>
                          {isColumnVisible('status') ? (
                            <td className="queue-table-cell-status">
                              <WorkflowLifecycleStatusPill status={resolveWorkflowDisplayStatus(row.rawState, row.state, row.status)} completionDisposition={row.completionDisposition} objectiveOutcome={row.objectiveOutcome} />
                              {statusSupplements.map((item) => (
                                <div key={item} className="workflow-list-status-supplement small">
                                  {item}
                                </div>
                              ))}
                            </td>
                          ) : null}
                          {isColumnVisible('progress') ? (
                            <td className="queue-table-cell-progress">
                              <span className="workflow-list-progress" title={progress.title}>
                                {progress.text}
                              </span>
                            </td>
                          ) : null}
                          {isColumnVisible('repository') ? (
                            <td className="queue-table-cell-compact" data-column="repository">
                              <RepositoryName value={row.repository} />
                            </td>
                          ) : null}
                          {isColumnVisible('providerProfile') ? (
                            <td className="queue-table-cell-compact queue-table-cell-provider-profile">
                              <ProviderProfileValue
                                display={providerProfileDisplay(
                                  row.providerProfile,
                                  knownProviderProfiles.ambiguous,
                                  row.agentRequired,
                                )}
                              />
                            </td>
                          ) : null}
                          {isColumnVisible('updatedAt') ? (
                            <td className="queue-table-cell-date" title={formatWhen(updatedAt)}>
                              {formatRelative(updatedAt)}
                            </td>
                          ) : null}
                          {actionsEnabled ? (
                            <td className="queue-table-cell-actions">
                              <WorkflowRowActionsMenu
                                workflowId={rowWorkflowId(row)}
                                apiBase={payload.apiBase}
                                actionsEnabled={actionsEnabled}
                                taskEditingEnabled={taskEditingEnabled}
                              />
                            </td>
                          ) : null}
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            ) : (
              <ul className="queue-card-list" data-layout="card" role="list">
                {sortedItems.map((row) => {
                      const statusSupplements = statusSupplementItems(row);
                      const progress = formatProgress(row);
                      const updatedAt = rowUpdatedAt(row);
                      return (
                  <li
                    key={rowWorkflowId(row)}
                    className={`queue-card${actionsEnabled ? ' queue-card--with-actions' : ''}`}
                  >
                    <div className="queue-card-header">
                      <div>
                        <a
                          href={workflowDetailHref(rowWorkflowId(row), detailListContext)}
                          className="queue-card-title"
                          onClick={() => rememberExplicitWorkflowSelection(rowWorkflowId(row))}
                        >
                          {row.title}
                        </a>
                      </div>
                      <div className="queue-card-status">
                        <WorkflowLifecycleStatusPill status={resolveWorkflowDisplayStatus(row.rawState, row.state, row.status)} completionDisposition={row.completionDisposition} objectiveOutcome={row.objectiveOutcome} />
                        {statusSupplements.map((item) => (
                          <div key={item} className="workflow-list-status-supplement small">
                            {item}
                          </div>
                        ))}
                      </div>
                    </div>
                    <dl className="queue-card-fields">
                      <div>
                        <dt>Progress</dt>
                        <dd title={progress.title}>
                          <span className="workflow-list-progress">{progress.text}</span>
                        </dd>
                      </div>
                      <div>
                        <dt>Updated</dt>
                        <dd title={formatWhen(updatedAt)}>{formatRelative(updatedAt)}</dd>
                      </div>
                      <div>
                        <dt>Provider Profile</dt>
                        <dd>
                          <ProviderProfileValue
                            display={providerProfileDisplay(
                              row.providerProfile,
                              knownProviderProfiles.ambiguous,
                              row.agentRequired,
                            )}
                          />
                        </dd>
                      </div>
                      <div>
                        <dt>Repo</dt>
                        <dd>
                          <RepositoryName value={row.repository} />
                        </dd>
                      </div>
                    </dl>
                    {actionsEnabled ? (
                      // The title is the detail link; the menu is a sibling target,
                      // never nested inside it.
                      <div className="queue-card-actions">
                        <WorkflowRowActionsMenu
                          workflowId={rowWorkflowId(row)}
                          apiBase={payload.apiBase}
                          actionsEnabled={actionsEnabled}
                          taskEditingEnabled={taskEditingEnabled}
                        />
                      </div>
                    ) : null}
                  </li>
                      );
                    })}
              </ul>
            )}
              {sortedItems.length === 0 ? (
                data?.nextPageToken ? (
                  // MoonLadderStudios/MoonMind#3947 (R2): an excluded-only page
                  // legitimately returns zero product items with a continuation
                  // token. This is not an empty repository or end of results —
                  // the Next page control below stays enabled.
                  <div className="card small workflow-list-empty-message">
                    No product workflows on this page. More results may follow —{' '}
                    use Next page to continue.
                  </div>
                ) : !hasPaginationContext ? (
                  <p className="small workflow-list-empty-message">
                    No workflows found for the current filters.{' '}
                    <a href="/workflows/new">Create a workflow</a>
                  </p>
                ) : (
                  <div className="card small workflow-list-empty-message">
                    No workflows found for the current filters.{' '}
                    <a href="/workflows/new">Create a workflow</a>
                  </div>
                )
              ) : null}
              {resultsFooter}
            </>
          )}
        </section>
    </div>
  );
}
export default WorkflowListPage;
