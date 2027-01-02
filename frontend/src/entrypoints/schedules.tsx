import { CirclePlay, ListFilter, Pause, Plus } from 'lucide-react';
import { AssessmentEngagementReview } from '../components/workflows/AssessmentEngagementReview';
import { ScheduleAgentSelectionFields } from '../components/workflows/ScheduleAgentSelectionFields';
import { ScheduleConversionField } from '../components/workflows/ScheduleConversionField';
import { savedScheduleAgent, scheduleAgentPatch, type ScheduleAgentDraft } from '../lib/scheduleAgentSelection';
import { copyAssessmentReview, reviewAssessmentProposal, reviewScheduleAssessmentProposal, type AssessmentEngagementReview as EngagementReview } from '../lib/assessmentEngagement';
import { Button } from '../components/Button';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { FormEvent, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { LoadingPlaceholder } from '../components/dashboard/LoadingPlaceholder';
import { PageHeader, useDocumentTitle } from '../components/dashboard/PageHeader';
import { PageSizeSelector } from '../components/PageSizeSelector';
import {
  activeRecurringFilterEntries,
  cleanCursor,
  recurringListUrlQuery,
  recurringListUrlStateFromSearch,
  type RecurringFilterKey,
  type RecurringFilters,
  type RecurringSortDirection,
  type RecurringSortKey,
} from '../lib/recurringListQuery';
import { DataTable, type Column } from '../components/tables/DataTable';
import { DashboardActionDialog } from '../components/DashboardActionDialog';
import { EntityDetailFrame } from '../components/EntityDetailFrame';
import { CollectionSidebar, type CollectionSidebarRow } from '../components/CollectionSidebar';
import { CollectionWorkspace } from '../components/CollectionWorkspace';
import { RouterSearchListener } from '../components/RouterSearchListener';
import { WorkflowColumnFilterButton, WorkflowColumnHeader } from '../components/WorkflowColumnHeader';
import { WorkflowLifecycleStatusPill } from '../components/ExecutionStatusPill';
import { fetchApiResponse, type ApiErrorMessage } from '../lib/api/client';

import { z } from 'zod';
import { BootPayload } from '../boot/parseBootPayload';
import { navigateTo } from '../lib/navigation';
import { usePublishVisibleCollectionItems } from '../lib/visibleCollectionItems';
import { newRequestId } from '../lib/requestId';
import {
  clearRecurringScheduleFocusRequest,
  readRecurringScheduleFocusRequest,
} from '../lib/recurringScheduleFocus';
import { formatStatusLabel } from '../utils/formatters';
import {
  readDashboardPreferences, updateDashboardPreferences,
  SCHEDULE_SETUP_COLUMNS, type ScheduleSetupColumn,
} from '../utils/dashboardPreferences';
import { describeCadence, describeCron } from '../lib/cronCadence';

const SCHEDULES_MOBILE_MEDIA_QUERY = '(max-width: 720px)';

const ScheduleSchema = z.object({
  id: z.string(),
  name: z.string(),
  description: z.string().nullable().optional(),
  enabled: z.boolean(),
  scheduleType: z.string().optional(),
  cron: z.string(),
  timezone: z.string(),
  lastDispatchStatus: z.string().nullable().optional(),
  lastResult: z.object({
    available: z.boolean(),
    workflowId: z.string().nullable().optional(),
    endedAt: z.string().nullable().optional(),
    state: z.string().nullable().optional(),
    objectiveOutcome: z.string().nullable().optional(),
    completionDisposition: z.string().nullable().optional(),
    newerRunGoing: z.boolean().optional(),
  }).nullable().optional(),
  lastDispatchError: z.string().nullable().optional(),
  providerReadinessWait: z.object({
    waiting: z.boolean(), count: z.number(), since: z.string(),
    lastOccurrence: z.string(), reason: z.string(),
  }).passthrough().nullable().optional(),
  nextRunAt: z.string().nullable().optional(),
  lastScheduledFor: z.string().nullable().optional(),
  scopeType: z.string().optional(),
  scopeRef: z.string().nullable().optional(),
  // Resolved by the server, which filters and sorts the list by this value.
  providerProfile: z.string().nullable().optional(),
  target: z.record(z.string(), z.unknown()).optional(),
  policy: z.record(z.string(), z.unknown()).optional(),
  temporalScheduleId: z.string().nullable().optional(),
  version: z.number().int().positive(),
  updatedAt: z.string().optional(),
}).passthrough();

const SchedulesResponseSchema = z.object({
  items: z.array(ScheduleSchema),
  count: z.number().optional(),
  nextPageToken: z.string().nullable().optional(),
  activeCount: z.number().optional(),
  next24hCount: z.number().optional(),
  attentionCount: z.number().optional(),
});

const ScheduleRunSchema = z.object({
  id: z.string(),
  definitionId: z.string(),
  scheduledFor: z.string(),
  trigger: z.string(),
  outcome: z.string(),
  dispatchAttempts: z.number(),
  dispatchAfter: z.string().nullable().optional(),
  startedAt: z.string().nullable().optional(),
  temporalWorkflowId: z.string().nullable().optional(),
  temporalRunId: z.string().nullable().optional(),
  message: z.string().nullable().optional(),
  createdAt: z.string(),
  updatedAt: z.string(),
  // `outcome` is the dispatch result; `execution` is the recorded lifecycle of
  // the workflow that dispatch started, when one is known.
  execution: z.object({
    state: z.string(),
    objectiveOutcome: z.string().nullable().optional(),
    completionDisposition: z.string().nullable().optional(),
  }).nullable().optional(),
}).passthrough();

const ScheduleRunsResponseSchema = z.object({
  items: z.array(ScheduleRunSchema),
});

type Schedule = z.infer<typeof ScheduleSchema>;
type ScheduleRun = z.infer<typeof ScheduleRunSchema>;
const EMPTY_RECURRING_FILTERS: RecurringFilters = {
  schedule: '',
  state: '',
  providerProfile: '',
  target: '',
  repository: '',
  cadence: '',
  nextRun: '',
  lastScheduled: '',
  dispatch: '',
  updated: '',
};

const RECURRING_FILTER_LABELS: Record<RecurringFilterKey, string> = {
  schedule: 'Schedule',
  state: 'State',
  providerProfile: 'Provider Profile',
  target: 'Target',
  repository: 'Repository',
  cadence: 'Cadence / Timezone',
  nextRun: 'Next run',
  lastScheduled: 'Last scheduled',
  dispatch: 'Dispatch',
  updated: 'Updated',
};

type ScheduleSources = {
  list?: string | undefined;
  detail?: string | undefined;
  update?: string | undefined;
  runNow?: string | undefined;
  runs?: string | undefined;
  delete?: string | undefined;
};

const SchedulesBootDataSchema = z
  .object({
    initialPath: z.string().optional(),
    recurringListDisplayMode: z.enum(['hidden', 'sidebar', 'table']).optional(),
    recurringListDisplayStatus: z.string().nullable().optional(),
    dashboardConfig: z
      .object({
        initialPath: z.string().optional(),
        sources: z
          .object({
            schedules: z
              .object({
                list: z.string().optional(),
                detail: z.string().optional(),
                update: z.string().optional(),
                runNow: z.string().optional(),
                runs: z.string().optional(),
                delete: z.string().optional(),
              })
              .partial()
              .optional(),
          })
          .partial()
          .optional(),
        system: z
          .object({
            providerProfiles: z.object({ list: z.string().optional() }).partial().optional(),
          })
          .partial()
          .optional(),
      })
      .partial()
      .optional(),
    sources: z
      .object({
        schedules: z
          .object({
            list: z.string().optional(),
            detail: z.string().optional(),
            update: z.string().optional(),
            runNow: z.string().optional(),
            runs: z.string().optional(),
            delete: z.string().optional(),
          })
          .partial()
          .optional(),
      })
      .partial()
      .optional(),
  })
  .passthrough();

function RunNowResult({ run }: { run: ScheduleRun }) {
  const href = run.temporalWorkflowId
    ? `/workflows/${encodeURIComponent(run.temporalWorkflowId)}?source=temporal`
    : `/schedules/${encodeURIComponent(run.definitionId)}`;
  const label = run.outcome === 'enqueued' ? 'Execution started'
    : run.outcome === 'skipped' ? 'Already running; no new execution started'
      : run.outcome === 'dispatch_error' ? run.message || 'Request unconfirmed; check schedule history before retrying'
        : 'Waiting for execution evidence';
  return <p role="status"><a href={href}>{label}</a></p>;
}

function scheduleBootData(payload: BootPayload) {
  const parsed = SchedulesBootDataSchema.safeParse(payload.initialData || {});
  return parsed.success ? parsed.data : undefined;
}

function scheduleSources(payload: BootPayload): ScheduleSources | undefined {
  const bootData = scheduleBootData(payload);
  return bootData?.dashboardConfig?.sources?.schedules || bootData?.sources?.schedules;
}

/**
 * Account-free cutover (MoonLadderStudios/MoonMind#4353): schedule queries
 * are instance resources and must not be partitioned by user identity.
 * Stale account-era boot payloads may still carry `scope`, so it is dropped
 * at the use site instead of being reused.
 */
export function stripLegacyAccountScopeParam(endpoint: string): string {
  const [base, hash = ''] = endpoint.split('#', 2);
  const [path, query = ''] = (base || '').split('?', 2);
  if (!query) {
    return endpoint;
  }
  const params = new URLSearchParams(query);
  if (!params.has('scope')) {
    return endpoint;
  }
  params.delete('scope');
  const serialized = params.toString();
  return `${path}${serialized ? `?${serialized}` : ''}${hash ? `#${hash}` : ''}`;
}

function providerProfilesEndpoint(payload: BootPayload): string {
  return scheduleBootData(payload)?.dashboardConfig?.system?.providerProfiles?.list || '/api/v1/provider-profiles';
}

function scheduleListEndpoint(payload: BootPayload): string {
  const schedules = scheduleSources(payload);
  const raw = schedules?.list || `${payload.apiBase || '/api'}/recurring-workflows`;
  return stripLegacyAccountScopeParam(raw);
}

function safeRecurringSearchParams(): URLSearchParams {
  if (typeof window === 'undefined') {
    return new URLSearchParams();
  }
  return new URLSearchParams(window.location.search);
}

function appendScheduleListParams(
  endpoint: string,
  filters: RecurringFilters,
  {
    pageSize,
    cursor,
    sort,
    sortDir,
  }: {
    pageSize: number;
    cursor: string;
    sort: RecurringSortKey;
    sortDir: RecurringSortDirection;
  },
): string {
  const activeFilters = activeRecurringFilterEntries(filters);
  if (
    activeFilters.length === 0
    && !cursor
    && pageSize === 50
    && sort === 'updatedAt'
    && sortDir === 'desc'
    && hasActiveScheduleListFilters(endpoint)
  ) {
    return endpoint;
  }

  const [base, hash = ''] = endpoint.split('#', 2);
  const [path, query = ''] = (base || '').split('?', 2);
  const params = new URLSearchParams(query);
  params.set('limit', String(pageSize));
  params.set('sort', sort);
  params.set('sortDir', sortDir);
  if (cursor) {
    params.set('cursor', cursor);
  } else {
    params.delete('cursor');
  }
  for (const [key, value] of activeFilters) {
    params.set(key, value);
  }
  const serialized = params.toString();
  return `${path}${serialized ? `?${serialized}` : ''}${hash ? `#${hash}` : ''}`;
}

function scheduleRouteDefinitionId(payload: BootPayload): string | null {
  const bootData = scheduleBootData(payload);
  const rawPath = bootData?.dashboardConfig?.initialPath || bootData?.initialPath || '';
  const path = rawPath.split('?')[0]?.split('#')[0] || '';
  const match = path.match(/^\/schedules\/([^/]+)$/);
  if (!match) {
    return null;
  }
  try {
    const definitionId = decodeURIComponent(match[1] || '').trim();
    return definitionId && definitionId.toLowerCase() !== 'new' ? definitionId : null;
  } catch {
    return null;
  }
}

function recurringListDisplayMode(payload: BootPayload, hasRouteDefinition: boolean): 'hidden' | 'sidebar' | 'table' {
  const mode = scheduleBootData(payload)?.recurringListDisplayMode;
  if (mode) {
    return mode;
  }
  return hasRouteDefinition ? 'sidebar' : 'table';
}

function scheduleEndpoint(
  payload: BootPayload,
  key: 'detail' | 'update' | 'runNow' | 'runs' | 'delete',
  definitionId: string,
): string {
  const fallbackPath = key === 'runNow'
    ? '/recurring-workflows/{definitionId}/run'
    : key === 'runs'
      ? '/recurring-workflows/{definitionId}/runs?limit=200'
      : '/recurring-workflows/{definitionId}';
  const template = scheduleSources(payload)?.[key] || `${payload.apiBase || '/api'}${fallbackPath}`;
  const encoded = encodeURIComponent(definitionId);
  return template.replaceAll('{definitionId}', encoded);
}

function formatWhen(value: string | null | undefined): string {
  const raw = String(value || '').trim();
  if (!raw) {
    return '-';
  }
  const date = new Date(raw);
  if (Number.isNaN(date.getTime())) {
    return raw;
  }
  return date.toLocaleString();
}

function cronPreview(cron: string, timezone: string): string {
  const description = describeCron(cron);
  const zone = timezone.trim();
  const text = description
    ? `Runs ${description.charAt(0).toLowerCase()}${description.slice(1)}`
    : 'Custom cron expression';
  return zone ? `${text} (${zone})` : text;
}

function displayValue(value: string | null | undefined): string {
  const normalized = String(value || '').trim();
  return normalized || '-';
}

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : String(error || fallback);
}

function hasActiveScheduleListFilters(endpoint: string): boolean {
  try {
    const parsed = new URL(endpoint, 'http://moonmind.local');
    for (const [key, value] of parsed.searchParams.entries()) {
      const normalizedKey = key.trim().toLowerCase().replace(/_/g, '');
      const normalizedValue = value.trim();
      if (
        !normalizedValue
        || normalizedKey === 'scope'
        || normalizedKey === 'limit'
        || normalizedKey === 'cursor'
        || normalizedKey === 'sort'
        || normalizedKey === 'sortdir'
      ) {
        continue;
      }
      if (
        normalizedKey === 'q'
        || normalizedKey === 'search'
        || normalizedKey === 'state'
        || normalizedKey === 'providerprofile'
        || normalizedKey === 'target'
        || normalizedKey === 'repository'
        || normalizedKey === 'repo'
        || normalizedKey === 'cadence'
        || normalizedKey === 'timezone'
        || normalizedKey === 'dispatch'
        || normalizedKey === 'updated'
        || normalizedKey.startsWith('filter')
        || normalizedKey.startsWith('next')
        || normalizedKey.startsWith('lastscheduled')
      ) {
        return true;
      }
    }
  } catch {
    return false;
  }
  return false;
}

function focusRecurringElement(element: HTMLElement | null | undefined): boolean {
  if (!element) {
    return false;
  }
  element.focus({ preventScroll: true });
  clearRecurringScheduleFocusRequest();
  return true;
}

function findRecurringScheduleFocusElement(attribute: string, definitionId: string): HTMLElement | null {
  const candidates = document.querySelectorAll<HTMLElement>(`[${attribute}]`);
  for (const candidate of candidates) {
    if (candidate.getAttribute(attribute) === definitionId) {
      return candidate;
    }
  }
  return null;
}

function scheduleDetailErrorMessage(status: number, statusText: string): string {
  if (status === 403) {
    return 'You do not have access to this recurring schedule.';
  }
  if (status === 404) {
    return 'Recurring schedule not found.';
  }
  return `Failed to fetch schedule: ${statusText || status}`;
}

function scheduleListErrorMessage(status: number, statusText: string): string {
  if (status === 403) {
    return 'You do not have access to recurring schedules.';
  }
  return `Failed to fetch schedules: ${statusText || status}`;
}

function titleCaseLabel(value: string): string {
  return value.replace(/\b[a-z]/g, (match) => match.toUpperCase());
}

function scheduleState(schedule: Schedule): 'active' | 'paused' | 'attention' {
  if (!schedule.enabled) {
    return 'paused';
  }
  const status = String(schedule.lastDispatchStatus || '').toLowerCase();
  return status === 'deferred' || status.includes('error') || status.includes('failed') ? 'attention' : 'active';
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null;
}

function booleanValue(record: Record<string, unknown> | null, keys: string[]): boolean | undefined {
  if (!record) {
    return undefined;
  }
  for (const key of keys) {
    const value = record[key];
    if (typeof value === 'boolean') {
      return value;
    }
  }
  return undefined;
}

function stringValue(record: Record<string, unknown> | null, keys: string[]): string | undefined {
  if (!record) {
    return undefined;
  }
  for (const key of keys) {
    const value = record[key];
    if (typeof value === 'string' && value.trim()) {
      return value;
    }
  }
  return undefined;
}

function explicitScheduleBoolean(schedule: Schedule, keys: string[]): boolean | undefined {
  const root = asRecord(schedule);
  const containers = [
    root,
    asRecord(root?.permissions),
    asRecord(root?.actions),
    asRecord(root?.actionAvailability),
  ];
  for (const container of containers) {
    const value = booleanValue(container, keys);
    if (typeof value === 'boolean') {
      return value;
    }
  }
  return undefined;
}

function explicitScheduleReason(schedule: Schedule, keys: string[]): string | undefined {
  const root = asRecord(schedule);
  const disabledReasons = asRecord(root?.disabledReasons);
  const containers = [
    disabledReasons,
    asRecord(asRecord(root?.actions)?.disabledReasons),
    asRecord(asRecord(root?.actionAvailability)?.disabledReasons),
    asRecord(asRecord(root?.permissions)?.disabledReasons),
  ];
  for (const container of containers) {
    const value = stringValue(container, keys);
    if (value) {
      return value;
    }
  }
  return undefined;
}

function scheduleActionAvailability(schedule: Schedule, sources: ScheduleSources | undefined) {
  const canEdit = explicitScheduleBoolean(schedule, ['canEdit', 'canUpdate', 'canManage', 'edit', 'update']);
  const canRun = explicitScheduleBoolean(schedule, ['canRunNow', 'canRun', 'runNow', 'run']);
  const canDelete = explicitScheduleBoolean(schedule, ['canDelete', 'delete']);
  const deleteContractAvailable = Boolean(sources?.delete);
  return {
    canEdit: canEdit ?? true,
    canRun: canRun ?? true,
    canDelete: deleteContractAvailable && Boolean(canDelete),
    deleteContractAvailable,
    editReason: explicitScheduleReason(schedule, ['canEdit', 'canUpdate', 'edit', 'update']) || 'You can view this schedule, but you do not have permission to edit it.',
    runReason: explicitScheduleReason(schedule, ['canRunNow', 'canRun', 'runNow', 'run']) || 'You can view this schedule, but you do not have permission to run it manually.',
    deleteReason: explicitScheduleReason(schedule, ['canDelete', 'delete']) || (
      deleteContractAvailable
        ? 'You can view this schedule, but you do not have permission to delete it.'
        : 'Schedule deletion is not available yet.'
    ),
  };
}

function stateLabel(schedule: Schedule): string {
  const state = scheduleState(schedule);
  if (state === 'attention') {
    if (schedule.lastDispatchStatus === 'deferred') return 'Waiting for provider';
    return 'Needs attention';
  }
  return state === 'active' ? 'Active' : 'Paused';
}

function targetKind(schedule: Schedule): string {
  const raw = schedule.target?.kind;
  return typeof raw === 'string' && raw.trim() ? titleCaseLabel(formatStatusLabel(raw)) : 'Queue task';
}

function targetParameters(schedule: Schedule): Record<string, unknown> | null {
  const target = schedule.target;
  return asRecord(target?.initialParameters) ?? asRecord(target?.initial_parameters)
    ?? asRecord(asRecord(target?.job)?.payload);
}

function targetRepository(schedule: Schedule): string {
  const repository = targetParameters(schedule)?.repository;
  if (typeof repository === 'string') return repository.trim() || '-';
  return stringValue(asRecord(asRecord(repository)?.repository), ['name']) || '-';
}

function targetRuntime(schedule: Schedule): Record<string, unknown> | null {
  const parameters = targetParameters(schedule);
  const workflow = asRecord(parameters?.workflow) ?? asRecord(parameters?.task);
  return asRecord(workflow?.runtime);
}

function targetModel(schedule: Schedule): string {
  const runtime = targetRuntime(schedule);
  const model = stringValue(targetParameters(schedule), ['model']) || stringValue(runtime, ['model']);
  if (model) return model;
  if (typeof runtime?.modelTier === 'number') return `Tier ${runtime.modelTier}`;
  return '-';
}

function targetEffort(schedule: Schedule): string {
  return stringValue(targetParameters(schedule), ['effort'])
    || stringValue(targetRuntime(schedule), ['effort']) || '-';
}

function policySummary(schedule: Schedule): string {
  const overlap = schedule.policy?.overlap;
  const catchup = schedule.policy?.catchup;
  const overlapMode = overlap && typeof overlap === 'object' && 'mode' in overlap
    ? String((overlap as { mode?: unknown }).mode || '').trim()
    : '';
  const catchupMode = catchup && typeof catchup === 'object' && 'mode' in catchup
    ? String((catchup as { mode?: unknown }).mode || '').trim()
    : '';
  return [overlapMode, catchupMode].filter(Boolean).map((value) => titleCaseLabel(formatStatusLabel(value))).join(' / ') || '-';
}

function formatJsonValue(value: unknown): string {
  if (!value || (typeof value === 'object' && Object.keys(value as Record<string, unknown>).length === 0)) {
    return '-';
  }
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function runWorkflowHref(run: ScheduleRun): string | null {
  return run.temporalWorkflowId ? `/workflows/${encodeURIComponent(run.temporalWorkflowId)}?source=temporal` : null;
}

type ScheduleEditForm = {
  name: string;
  description: string;
  enabled: boolean;
  cron: string;
  timezone: string;
  overlapMode: string;
  catchupMode: string;
  jitterSeconds: string;
  targetJson: string;
  /** Null when the target has no agent to choose (tool-only or another workflow type). */
  agent: ScheduleAgentDraft | null;
};

const SUPPORTED_CATCHUP_MODES = new Set(['none', 'last', 'all']);

function editFormFromSchedule(schedule: Schedule): ScheduleEditForm {
  const overlap = schedule.policy?.overlap;
  const catchup = schedule.policy?.catchup;
  const jitterSeconds = schedule.policy?.jitterSeconds;
  const catchupMode = catchup && typeof catchup === 'object' && 'mode' in catchup
    ? String((catchup as { mode?: unknown }).mode || 'last')
    : 'last';
  return {
    name: schedule.name,
    description: schedule.description || '',
    enabled: schedule.enabled,
    cron: schedule.cron,
    timezone: schedule.timezone,
    overlapMode: overlap && typeof overlap === 'object' && 'mode' in overlap
      ? String((overlap as { mode?: unknown }).mode || 'skip')
      : 'skip',
    catchupMode,
    jitterSeconds: typeof jitterSeconds === 'number' || typeof jitterSeconds === 'string'
      ? String(jitterSeconds)
      : '0',
    targetJson: JSON.stringify(schedule.target || {}, null, 2),
    agent: savedScheduleAgent(schedule.target),
  };
}

type ScheduleEditErrors = Partial<Record<keyof ScheduleEditForm, string | undefined>>;

function parseCronField(
  raw: string,
  min: number,
  max: number,
  fieldName: string,
  allowSundaySeven = false,
): string | null {
  for (const part of raw.split(',')) {
    const segment = part.trim();
    if (!segment) {
      return `${fieldName} contains an empty segment`;
    }
    const [rangePart, stepPart] = segment.split('/');
    if (!rangePart || segment.split('/').length > 2) {
      return `${fieldName} contains an invalid step`;
    }
    if (stepPart !== undefined) {
      const step = Number(stepPart);
      if (!Number.isInteger(step) || step <= 0) {
        return `${fieldName} step must be a positive integer`;
      }
    }
    const bounds = rangePart === '*' ? [String(min), String(max)] : rangePart.split('-');
    if (bounds.length > 2 || !bounds[0] || !bounds[bounds.length - 1]) {
      return `${fieldName} contains an invalid range`;
    }
    const start = Number(bounds[0]);
    const end = Number(bounds[bounds.length - 1]);
    if (!Number.isInteger(start) || !Number.isInteger(end) || start > end) {
      return `${fieldName} contains an invalid value`;
    }
    const normalizedStart = allowSundaySeven && start === 7 ? 0 : start;
    const normalizedEnd = allowSundaySeven && end === 7 ? 0 : end;
    if (
      normalizedStart < min
      || normalizedStart > max
      || normalizedEnd < min
      || normalizedEnd > max
    ) {
      return `${fieldName} value is out of range`;
    }
  }
  return null;
}

function validateCronExpression(value: string): string | null {
  const parts = value.trim().split(/\s+/).filter(Boolean);
  if (parts.length !== 5) {
    return 'Cron must contain exactly 5 fields.';
  }
  return parseCronField(parts[0] || '', 0, 59, 'Minute')
    || parseCronField(parts[1] || '', 0, 23, 'Hour')
    || parseCronField(parts[2] || '', 1, 31, 'Day')
    || parseCronField(parts[3] || '', 1, 12, 'Month')
    || parseCronField(parts[4] || '', 0, 6, 'Weekday', true);
}

function validateTimezone(value: string): string | null {
  const timezone = value.trim();
  if (!timezone) {
    return 'Timezone is required.';
  }
  try {
    new Intl.DateTimeFormat('en-US', { timeZone: timezone }).format(new Date());
    return null;
  } catch {
    return `Timezone '${timezone}' is invalid.`;
  }
}

function parseTargetJson(value: string): { value?: Record<string, unknown>; error?: string } {
  try {
    const parsed = JSON.parse(value);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { error: 'Target must be a JSON object.' };
    }
    return { value: parsed as Record<string, unknown> };
  } catch {
    return { error: 'Target must be valid JSON.' };
  }
}

function validateScheduleEditForm(form: ScheduleEditForm): ScheduleEditErrors {
  const errors: ScheduleEditErrors = {};
  if (!form.name.trim()) {
    errors.name = 'Name is required.';
  }
  const cronError = validateCronExpression(form.cron);
  if (cronError) {
    errors.cron = cronError;
  }
  const timezoneError = validateTimezone(form.timezone);
  if (timezoneError) {
    errors.timezone = timezoneError;
  }
  const jitter = Number(form.jitterSeconds);
  if (!Number.isInteger(jitter) || jitter < 0) {
    errors.jitterSeconds = 'Jitter seconds must be a non-negative integer.';
  }
  if (!SUPPORTED_CATCHUP_MODES.has(form.catchupMode)) {
    errors.catchupMode = `Catchup policy '${form.catchupMode}' is not supported for editing.`;
  }
  const targetResult = parseTargetJson(form.targetJson);
  if (targetResult.error) {
    errors.targetJson = targetResult.error;
  }
  if (form.agent?.harness && !form.agent.profileId) {
    errors.agent = 'Choose a Provider Profile for the selected Harness.';
  }
  return errors;
}

function hasFormErrors(errors: ScheduleEditErrors): boolean {
  return Object.values(errors).some(Boolean);
}

function stableJson(value: unknown): string {
  return JSON.stringify(value, (_, candidate) => {
    if (candidate && typeof candidate === 'object' && !Array.isArray(candidate)) {
      return Object.keys(candidate as Record<string, unknown>)
        .sort()
        .reduce<Record<string, unknown>>((result, key) => {
          result[key] = (candidate as Record<string, unknown>)[key];
          return result;
        }, {});
    }
    return candidate;
  });
}

function buildPolicyPayload(schedule: Schedule, form: ScheduleEditForm): Record<string, unknown> {
  const policy = { ...(schedule.policy || {}) };
  const overlap = policy.overlap && typeof policy.overlap === 'object'
    ? { ...(policy.overlap as Record<string, unknown>) }
    : {};
  overlap.mode = form.overlapMode;
  policy.overlap = overlap;
  const catchup = policy.catchup && typeof policy.catchup === 'object'
    ? { ...(policy.catchup as Record<string, unknown>) }
    : {};
  catchup.mode = form.catchupMode;
  policy.catchup = catchup;
  policy.jitterSeconds = Number(form.jitterSeconds);
  return policy;
}

/** The agent change an edit form holds against its saved schedule, if any. */
function scheduleAgentChange(schedule: Schedule, form: ScheduleEditForm): Record<string, unknown> | null {
  const saved = savedScheduleAgent(schedule.target);
  return saved && form.agent ? scheduleAgentPatch(saved, form.agent) : null;
}

function buildSchedulePatchPayload(schedule: Schedule, form: ScheduleEditForm): Record<string, unknown> {
  const payload: Record<string, unknown> = {};
  if (form.name !== schedule.name) {
    payload.name = form.name;
  }
  if (form.description !== (schedule.description || '')) {
    payload.description = form.description;
  }
  if (form.enabled !== schedule.enabled) {
    payload.enabled = form.enabled;
  }
  if (form.cron !== schedule.cron) {
    payload.cron = form.cron;
  }
  if (form.timezone !== schedule.timezone) {
    payload.timezone = form.timezone;
  }
  const initialForm = editFormFromSchedule(schedule);
  if (
    form.overlapMode !== initialForm.overlapMode
    || form.catchupMode !== initialForm.catchupMode
    || form.jitterSeconds !== initialForm.jitterSeconds
  ) {
    payload.policy = buildPolicyPayload(schedule, form);
  }
  const target = parseTargetJson(form.targetJson).value || {};
  if (stableJson(target) !== stableJson(schedule.target || {})) {
    payload.target = target;
  }
  const runtime = scheduleAgentChange(schedule, form);
  if (runtime) {
    // The server replaces the saved selection and admits the schedule again;
    // the target JSON keeps what the previous admission compiled.
    payload.runtime = runtime;
  }
  if (Object.keys(payload).length > 0) {
    payload.version = schedule.version;
  }
  return payload;
}

function detailErrorMessage(fallback: string): ApiErrorMessage {
  return ({ detail, statusText }) => {
    if (typeof detail === 'string' && detail.trim()) {
      return detail;
    }
    if (detail && typeof detail === 'object') {
      const record = detail as { message?: unknown; error?: unknown };
      const message = record.message || record.error;
      if (typeof message === 'string' && message.trim()) {
        return message;
      }
    }
    return `${fallback}: ${statusText}`;
  };
}

function RecurringScheduleStateIcon({ schedule }: { schedule: Schedule }) {
  const Icon = schedule.enabled ? CirclePlay : Pause;
  const label = schedule.enabled ? 'Active' : 'Paused';
  return <span className={`schedules-sidebar-state schedules-sidebar-state--${label.toLowerCase()}`} role="img" aria-label={label} title={label}>
    <Icon size={16} aria-hidden="true" />
  </span>;
}

function RecurringTableTitle() {
  useDocumentTitle('Recurring Schedules');
  return <h1 className="sr-only" tabIndex={-1} data-recurring-table-title>Recurring Schedules</h1>;
}

function RecurringScheduleSidebar({
  definitionId,
  schedules,
  isLoading,
  error,
  pinnedSchedule,
  onRetry,
}: {
  definitionId: string;
  schedules: Schedule[];
  isLoading: boolean;
  error: unknown;
  pinnedSchedule?: Schedule | null | undefined;
  onRetry?: (() => void) | undefined;
}) {
  const rows = useMemo(() => schedules.map((schedule): CollectionSidebarRow => ({
    id: schedule.id,
    href: `/schedules/${encodeURIComponent(schedule.id)}`,
    primaryText: schedule.name,
    metadata: <RecurringScheduleStateIcon schedule={schedule} />,
  })), [schedules]);
  const pinnedRow = useMemo(
    (): CollectionSidebarRow | null => (pinnedSchedule ? {
      id: pinnedSchedule.id,
      href: `/schedules/${encodeURIComponent(pinnedSchedule.id)}`,
      primaryText: pinnedSchedule.name,
      metadata: <RecurringScheduleStateIcon schedule={pinnedSchedule} />,
    } : null),
    [pinnedSchedule],
  );
  return (
    <CollectionSidebar
      landmarkLabel="Recurring schedule navigation"
      tableLabel="Recurring schedule list table slice"
      header="Recurring"
      className="recurring-collection-sidebar"
      headerContent={(
        <div role="rowgroup" className="workflow-workspace-sidebar-header">
          <div role="row" className="workflow-workspace-sidebar-header-row">
            <div role="columnheader" className="workflow-workspace-sidebar-header-cell recurring-sidebar-heading">
              <span className="workflow-workspace-sidebar-header-title">Recurring</span>
              <a href="/workflows/new?scheduleMode=recurring" className="mm-button mm-button--primary skills-create-nav-button" aria-label="Create recurring schedule" title="Create recurring schedule">
                <Plus size={18} aria-hidden="true" />
              </a>
            </div>
          </div>
        </div>
      )}
      filterLabel="Recurring schedule sidebar filter"
      filterPlaceholder="Filter recurring schedules"
      rows={rows}
      activeId={definitionId}
      pinnedRow={pinnedRow}
      isLoading={isLoading}
      error={error}
      {...(onRetry ? { onRetry } : {})}
      loadingCopy="Loading recurring schedules..."
      emptyCopy="No recurring schedules yet."
      filteredEmptyCopy="No recurring schedules match the current filter."
      errorCopy="Recurring schedule navigation is unavailable."
      currentRowCopy="Current recurring schedule"
      rowFocusAttribute="data-recurring-sidebar-row-focus"
    />
  );
}

function RecurringScheduleWorkspace({
  definitionId,
  listDisplayMode,
  schedules,
  isLoading,
  error,
  pinnedSchedule,
  onRetry,
  children,
}: {
  definitionId: string;
  listDisplayMode: 'hidden' | 'sidebar' | 'table';
  schedules: Schedule[];
  isLoading: boolean;
  error: unknown;
  pinnedSchedule?: Schedule | null | undefined;
  onRetry?: (() => void) | undefined;
  children: ReactNode;
}) {
  if (listDisplayMode !== 'sidebar') {
    return <>{children}</>;
  }
  return (
    <CollectionWorkspace
      collection="recurring"
      mode="sidebar"
      className="workflow-workspace-shell"
      primaryAs="div"
      primaryClassName="workflow-workspace-detail"
      data-recurring-list-display-mode="sidebar"
      sidebar={<RecurringScheduleSidebar
        definitionId={definitionId}
        schedules={schedules}
        isLoading={isLoading}
        error={error}
        pinnedSchedule={pinnedSchedule ?? null}
        {...(onRetry ? { onRetry } : {})}
      />}
    >
      {children}
    </CollectionWorkspace>
  );
}

function ScheduleDetailPage({
  payload,
  definitionId,
  listDisplayMode = 'sidebar',
  sidebarSchedules = [],
  isSidebarLoading = false,
  sidebarError = null,
  onSidebarRetry,
}: {
  payload: BootPayload;
  definitionId: string;
  listDisplayMode?: 'hidden' | 'sidebar' | 'table';
  sidebarSchedules?: Schedule[];
  isSidebarLoading?: boolean;
  sidebarError?: unknown;
  onSidebarRetry?: () => void;
}) {
  const queryClient = useQueryClient();
  const [isEditing, setIsEditing] = useState(false);
  const [assessmentProposal, setAssessmentProposal] = useState<{ targetJson: string; agentChange: string; review: EngagementReview } | null>(null);
  const [reviewingAssessment, setReviewingAssessment] = useState(false);
  const assessmentReviewRequest = useRef(0);
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [editForm, setEditForm] = useState<ScheduleEditForm | null>(null);
  const [submitErrors, setSubmitErrors] = useState<ScheduleEditErrors>({});
  const isEditingRef = useRef(false);

  useEffect(() => {
    isEditingRef.current = isEditing;
    if (!isEditing) {
      assessmentReviewRequest.current += 1;
      setAssessmentProposal(null);
      setReviewingAssessment(false);
    }
  }, [isEditing]);
  const detailEndpoint = useMemo(() => scheduleEndpoint(payload, 'detail', definitionId), [payload, definitionId]);
  const updateEndpoint = useMemo(() => scheduleEndpoint(payload, 'update', definitionId), [payload, definitionId]);
  const assessmentProposalEndpoint = useMemo(() => {
    const [path, query] = updateEndpoint.split('?');
    return `${path}/assessment-proposal${query ? `?${query}` : ''}`;
  }, [updateEndpoint]);
  const runNowEndpoint = useMemo(() => scheduleEndpoint(payload, 'runNow', definitionId), [payload, definitionId]);
  const runsEndpoint = useMemo(() => scheduleEndpoint(payload, 'runs', definitionId), [payload, definitionId]);
  const deleteEndpoint = useMemo(() => scheduleEndpoint(payload, 'delete', definitionId), [payload, definitionId]);
  const listEndpoint = useMemo(() => scheduleListEndpoint(payload), [payload]);
  const profilesEndpoint = useMemo(() => providerProfilesEndpoint(payload), [payload]);
  const sources = useMemo(() => scheduleSources(payload), [payload]);

  const detailQuery = useQuery({
    queryKey: ['schedule-detail', definitionId, detailEndpoint],
    queryFn: async () => {
      const response = await fetchApiResponse(
        detailEndpoint,
        { credentials: 'include' },
        ({ status, statusText }) => scheduleDetailErrorMessage(status, statusText),
      );
      return ScheduleSchema.parse(await response.json());
    },
  });

  const runsQuery = useQuery({
    queryKey: ['schedule-runs', definitionId, runsEndpoint],
    refetchInterval: (query) => query.state.data?.items.some((run) => run.outcome === 'pending_dispatch') ? 5000 : false,
    queryFn: async () => {
      const response = await fetchApiResponse(runsEndpoint, { credentials: 'include' }, 'Failed to fetch schedule runs');
      return ScheduleRunsResponseSchema.parse(await response.json());
    },
  });

  useEffect(() => {
    if (detailQuery.data && !isEditing) {
      setEditForm(editFormFromSchedule(detailQuery.data));
    }
  }, [detailQuery.data, isEditing]);

  const refreshDetail = async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ['schedule-detail', definitionId] }),
      queryClient.invalidateQueries({ queryKey: ['schedule-runs', definitionId] }),
      queryClient.invalidateQueries({ queryKey: ['schedules', listEndpoint] }),
    ]);
  };

  const updateMutation = useMutation({
    mutationFn: async ({ patchPayload }: { patchPayload: Record<string, unknown> }) => {
      const response = await fetchApiResponse(updateEndpoint, {
        method: 'PATCH',
        credentials: 'include',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(patchPayload),
      }, detailErrorMessage('Failed to update schedule'));
      return ScheduleSchema.parse(await response.json());
    },
    onSuccess: async (updated) => {
      queryClient.setQueryData(['schedule-detail', definitionId, detailEndpoint], updated);
      setEditForm(editFormFromSchedule(updated));
      setSubmitErrors({});
      isEditingRef.current = false;
      setIsEditing(false);
      await refreshDetail();
    },
  });

  const runNowRequestId = useRef<string | null>(null);
  const runNowMutation = useMutation({
    mutationFn: async () => {
      runNowRequestId.current ??= newRequestId();
      const response = await fetchApiResponse(runNowEndpoint, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Idempotency-Key': runNowRequestId.current },
      }, detailErrorMessage('Failed to run schedule'));
      const run = ScheduleRunSchema.parse(await response.json());
      runNowRequestId.current = null;
      return run;
    },
    onSuccess: async () => {
      await refreshDetail();
    },
  });

  const deleteMutation = useMutation({
    mutationFn: async () => {
      await fetchApiResponse(deleteEndpoint, {
        method: 'DELETE',
        credentials: 'include',
      }, detailErrorMessage('Failed to delete schedule'));
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['schedules', listEndpoint] });
      navigateTo('/schedules');
    },
  });

  const pauseResumeMutation = useMutation({
    mutationFn: async ({ enabled, version }: { enabled: boolean; version: number }) => {
      const response = await fetchApiResponse(updateEndpoint, {
        method: 'PATCH',
        credentials: 'include',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ enabled, version }),
      }, `Failed to ${enabled ? 'resume' : 'pause'} schedule`);
      return ScheduleSchema.parse(await response.json());
    },
    onSuccess: async (updated) => {
      queryClient.setQueryData(['schedule-detail', definitionId, detailEndpoint], updated);
      setEditForm((previous) => {
        if (isEditingRef.current && previous) {
          return { ...previous, enabled: updated.enabled };
        }
        return editFormFromSchedule(updated);
      });
      await refreshDetail();
    },
  });

  const schedule = detailQuery.data;
  const runs = runsQuery.data?.items || [];
  const currentForm = editForm || (schedule ? editFormFromSchedule(schedule) : null);
  const actions = schedule ? scheduleActionAvailability(schedule, sources) : null;
  const visibleFormErrors = submitErrors;

  useEffect(() => {
    const request = readRecurringScheduleFocusRequest();
    if (!request || (request.definitionId && request.definitionId !== definitionId)) {
      return;
    }
    if (request.target === 'detail-heading' && schedule) {
      focusRecurringElement(document.querySelector<HTMLElement>('[data-recurring-detail-heading]'));
    } else if (request.target === 'sidebar-row' && listDisplayMode === 'sidebar') {
      focusRecurringElement(
        findRecurringScheduleFocusElement('data-recurring-sidebar-row-focus', definitionId),
      );
    }
  }, [definitionId, listDisplayMode, schedule, sidebarSchedules]);

  const onSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (currentForm && schedule && actions?.canEdit) {
      const errors = validateScheduleEditForm(currentForm);
      setSubmitErrors(errors);
      if (hasFormErrors(errors)) {
        return;
      }
      const patchPayload = buildSchedulePatchPayload(schedule, currentForm);
      if (Object.keys(patchPayload).length === 0) {
        isEditingRef.current = false;
        setIsEditing(false);
        return;
      }
      updateMutation.mutate({ patchPayload });
    }
  };

  if (detailQuery.isLoading) {
    return (
      <RecurringScheduleWorkspace
        definitionId={definitionId}
        listDisplayMode={listDisplayMode}
        schedules={sidebarSchedules}
        isLoading={isSidebarLoading}
        error={sidebarError}
        onRetry={onSidebarRetry}
      >
        <div className="schedules-page stack">
          <p className="loading">Loading recurring schedule...</p>
        </div>
      </RecurringScheduleWorkspace>
    );
  }

  if (detailQuery.isError || !schedule) {
    return (
      <RecurringScheduleWorkspace
        definitionId={definitionId}
        listDisplayMode={listDisplayMode}
        schedules={sidebarSchedules}
        isLoading={isSidebarLoading}
        error={sidebarError}
        onRetry={onSidebarRetry}
      >
        <div className="schedules-page stack">
          <a href="/schedules" className="secondary">Back to recurring schedules</a>
          <div className="schedules-error" role="alert">{errorMessage(detailQuery.error, 'Schedule not found')}</div>
        </div>
      </RecurringScheduleWorkspace>
    );
  }

  return (
    <RecurringScheduleWorkspace
      definitionId={definitionId}
      listDisplayMode={listDisplayMode}
      schedules={sidebarSchedules}
      isLoading={isSidebarLoading}
      error={sidebarError}
      pinnedSchedule={schedule}
      onRetry={onSidebarRetry}
    >
    <EntityDetailFrame entity="recurring" main={(
      <div className="schedules-page schedules-detail-page stack">
      <div className="schedules-detail-title">
        {listDisplayMode === 'sidebar' ? <p className="schedules-detail-context">Schedule</p> : null}
        <nav className="page-meta" aria-label="Breadcrumb">
          <a href="/schedules">Recurring</a>
          <span>/</span>
          <span>{schedule.name}</span>
        </nav>
      </div>
      <PageHeader
        className="schedules-toolbar"
        title={schedule.name}
        description={schedule.description?.trim() || undefined}
        headingProps={{ tabIndex: -1, 'data-recurring-detail-heading': '' }}
        actions={(
        <>
          <span className={`schedules-state schedules-state--${scheduleState(schedule)}`}>
            {stateLabel(schedule)}
          </span>
          <Button variant="secondary"
            type="button"
            onClick={() => void refreshDetail()}
            disabled={detailQuery.isFetching || runsQuery.isFetching}
          >
            {detailQuery.isFetching || runsQuery.isFetching ? 'Refreshing' : 'Refresh'}
          </Button>
          <Button variant="secondary"
            type="button"
            onClick={() => {
              setEditForm(editFormFromSchedule(schedule));
              setSubmitErrors({});
              setIsEditing((value) => {
                const next = !value;
                isEditingRef.current = next;
                return next;
              });
            }}
            disabled={!actions?.canEdit}
            title={!actions?.canEdit ? actions?.editReason : undefined}
          >
            {isEditing ? 'Cancel edit' : 'Edit schedule'}
          </Button>
          <Button variant="secondary"
            type="button"
            onClick={() => runNowMutation.mutate()}
            disabled={runNowMutation.isPending || !actions?.canRun}
            title={!actions?.canRun ? actions?.runReason : undefined}
          >
            {runNowMutation.isPending ? 'Requesting' : 'Run now'}
          </Button>
          {actions?.canDelete ? (
            <Button variant="secondary"
              type="button"
              onClick={() => setDeleteDialogOpen(true)}
              disabled={deleteMutation.isPending}
            >
              {deleteMutation.isPending ? 'Deleting' : 'Delete schedule'}
            </Button>
          ) : null}
          <Button variant="secondary"
            type="button"
            onClick={() => pauseResumeMutation.mutate({
              enabled: !schedule.enabled,
              version: schedule.version,
            })}
            disabled={pauseResumeMutation.isPending || isEditing || updateMutation.isPending || !actions?.canEdit}
            title={!actions?.canEdit ? actions?.editReason : undefined}
          >
            {pauseResumeMutation.isPending
              ? (schedule.enabled ? 'Pausing' : 'Resuming')
              : (schedule.enabled ? 'Pause schedule' : 'Resume schedule')}
          </Button>
        </>
        )}
      />

      <DashboardActionDialog
        open={deleteDialogOpen}
        title="Delete schedule"
        subject={schedule.name}
        compactId={definitionId}
        consequence="Delete this recurring schedule. Future runs will stop, but prior workflow executions and artifacts remain available."
        confirmLabel={deleteMutation.isPending ? 'Deleting' : 'Delete schedule'}
        confirmPending={deleteMutation.isPending}
        danger
        destructive
        confirmationText="DELETE"
        disabledReason={actions?.canDelete ? null : actions?.deleteReason}
        error={deleteMutation.isError ? errorMessage(deleteMutation.error, 'Failed to delete schedule') : null}
        onCancel={() => setDeleteDialogOpen(false)}
        onConfirm={() => deleteMutation.mutate()}
      />

      {actions && (!actions.canEdit || !actions.canRun || (actions.deleteContractAvailable && !actions.canDelete)) ? (
        <div className="schedules-error" role="note">
          {[
            !actions.canEdit ? actions.editReason : null,
            !actions.canRun ? actions.runReason : null,
            actions.deleteContractAvailable && !actions.canDelete ? actions.deleteReason : null,
          ].filter(Boolean).join(' ')}
        </div>
      ) : null}

      {updateMutation.isError && (
        <div className="schedules-error" role="alert">
          {errorMessage(updateMutation.error, 'Failed to update schedule')}
        </div>
      )}
      {runNowMutation.data && <RunNowResult run={runs.find((run) => run.id === runNowMutation.data?.id) || runNowMutation.data} />}
      {runNowMutation.isError && (
        <div className="schedules-error" role="alert">
          {errorMessage(runNowMutation.error, 'Failed to run schedule')}
        </div>
      )}
      {deleteMutation.isError && (
        <div className="schedules-error" role="alert">
          {errorMessage(deleteMutation.error, 'Failed to delete schedule')}
        </div>
      )}
      {pauseResumeMutation.isError && (
        <div className="schedules-error" role="alert">
          {errorMessage(pauseResumeMutation.error, schedule.enabled ? 'Failed to pause schedule' : 'Failed to resume schedule')}
        </div>
      )}

      <section id="schedule-overview" className="schedules-summary-grid" aria-label="Schedule detail summary">
        <div className="schedules-summary-item">
          <span>Next Run</span>
          <strong>{formatWhen(schedule.nextRunAt)}</strong>
        </div>
        <div className="schedules-summary-item">
          <span>Cadence</span>
          <strong title={schedule.cron}>{describeCadence(schedule.cron, schedule.timezone)}</strong>
        </div>
        <div className="schedules-summary-item">
          <span>Last Run</span>
          <strong>{formatWhen(schedule.lastScheduledFor)}</strong>
        </div>
        <div className="schedules-summary-item">
          <span>Dispatch</span>
          <strong>{schedule.lastDispatchStatus ? titleCaseLabel(formatStatusLabel(schedule.lastDispatchStatus)) : '-'}</strong>
        </div>
      </section>

      <nav className="entity-detail-frame__tabs" aria-label="Schedule detail sections">
        <a href="#schedule-overview">Overview</a>
        <a href="#schedule-runs">Runs</a>
        <a href="#schedule-configuration">Configuration</a>
      </nav>

      {(() => {
        const parameters = schedule.target?.initialParameters ?? schedule.target;
        const review = parameters && typeof parameters === 'object' ? copyAssessmentReview((parameters as Record<string, unknown>).assessmentReview) : null;
        return review ? <AssessmentEngagementReview review={review} historical /> : null;
      })()}
      <div className="schedules-detail-grid">
        <section id="schedule-configuration" className="panel--data schedules-detail-panel" aria-label="Schedule configuration">
          <div className="section-heading-row">
            <h3>Configuration</h3>
          </div>
          {isEditing && currentForm ? (
            <form className="schedules-edit-form" onSubmit={onSubmit}>
              <label>
                <span>Name</span>
                <input
                  value={currentForm.name}
                  onChange={(event) => {
                    const value = event.currentTarget.value;
                    setEditForm((previous) => previous ? { ...previous, name: value } : null);
                  }}
                  required
                />
                {visibleFormErrors.name && <span className="schedules-field-error">{visibleFormErrors.name}</span>}
              </label>
              <label>
                <span>Description</span>
                <textarea
                  value={currentForm.description}
                  onChange={(event) => {
                    const value = event.currentTarget.value;
                    setEditForm((previous) => previous ? { ...previous, description: value } : null);
                  }}
                  rows={3}
                />
              </label>
              <ScheduleConversionField
                executionsEndpoint={`${payload.apiBase || '/api'}/executions`}
                timezone={currentForm.timezone}
                profileId={currentForm.agent?.profileId || null}
                onConverted={(cron, timezone) => {
                  setEditForm((previous) => previous ? { ...previous, cron, timezone } : null);
                  setSubmitErrors((previous) => ({ ...previous, cron: undefined, timezone: undefined }));
                }}
              />
              <label>
                <span>Cron</span>
                <input
                  value={currentForm.cron}
                  onChange={(event) => {
                    const value = event.currentTarget.value;
                    setEditForm((previous) => previous ? { ...previous, cron: value } : null);
                    setSubmitErrors((previous) => ({ ...previous, cron: undefined }));
                  }}
                  required
                  aria-invalid={Boolean(visibleFormErrors.cron)}
                  aria-describedby="schedule-cron-preview"
                />
                {visibleFormErrors.cron && <span className="schedules-field-error">{visibleFormErrors.cron}</span>}
              </label>
              <p id="schedule-cron-preview" className="page-meta" aria-live="polite">
                {cronPreview(currentForm.cron, currentForm.timezone)}
              </p>
              <label>
                <span>Timezone</span>
                <input
                  value={currentForm.timezone}
                  onChange={(event) => {
                    const value = event.currentTarget.value;
                    setEditForm((previous) => previous ? { ...previous, timezone: value } : null);
                    setSubmitErrors((previous) => ({ ...previous, timezone: undefined }));
                  }}
                  required
                  aria-invalid={Boolean(visibleFormErrors.timezone)}
                />
                {visibleFormErrors.timezone && <span className="schedules-field-error">{visibleFormErrors.timezone}</span>}
              </label>
              <label>
                <span>Overlap Policy</span>
                <select
                  value={currentForm.overlapMode}
                  onChange={(event) => {
                    const value = event.currentTarget.value;
                    setEditForm((previous) => previous ? { ...previous, overlapMode: value } : null);
                  }}
                >
                  <option value="skip">Skip overlapping run</option>
                  <option value="allow">Allow overlapping runs</option>
                  <option value="buffer_one">Buffer one run</option>
                  <option value="cancel_previous">Cancel previous run</option>
                </select>
              </label>
              <label>
                <span>Catchup Policy</span>
                <select
                  value={currentForm.catchupMode}
                  onChange={(event) => {
                    const value = event.currentTarget.value;
                    setEditForm((previous) => previous ? { ...previous, catchupMode: value } : null);
                    setSubmitErrors((previous) => ({ ...previous, catchupMode: undefined }));
                  }}
                  aria-invalid={Boolean(visibleFormErrors.catchupMode)}
                >
                  <option value="none">Do not catch up</option>
                  <option value="last">Run latest missed occurrence</option>
                  <option value="all">Run all missed occurrences</option>
                </select>
                {visibleFormErrors.catchupMode && <span className="schedules-field-error">{visibleFormErrors.catchupMode}</span>}
              </label>
              <label>
                <span>Jitter Seconds</span>
                <input
                  type="number"
                  min="0"
                  step="1"
                  value={currentForm.jitterSeconds}
                  onChange={(event) => {
                    const value = event.currentTarget.value;
                    setEditForm((previous) => previous ? { ...previous, jitterSeconds: value } : null);
                    setSubmitErrors((previous) => ({ ...previous, jitterSeconds: undefined }));
                  }}
                  aria-invalid={Boolean(visibleFormErrors.jitterSeconds)}
                />
                {visibleFormErrors.jitterSeconds && <span className="schedules-field-error">{visibleFormErrors.jitterSeconds}</span>}
              </label>
              {(() => {
                const target = parseTargetJson(currentForm.targetJson).value;
                const parameters = target?.initialParameters ?? target;
                const ref = parameters && typeof parameters === 'object' ? (parameters as Record<string, unknown>).assessmentAuthorizationRef : null;
                if (typeof ref !== 'string' || !target) return null;
                // Runtime choices are part of the reviewed plan, so a review covers one agent.
                const runtime = schedule ? scheduleAgentChange(schedule, currentForm) : null;
                const agentChange = JSON.stringify(runtime);
                return <section className="stack" aria-label="Review recurring assessment changes">
                  <p>Renewed or changed authority, including a different agent, needs a current proposal review. Equivalent authorized runs do not need repeated confirmation.</p>
                  <Button type="button" disabled={reviewingAssessment} onClick={async () => {
                    const request = ++assessmentReviewRequest.current;
                    const targetJson = currentForm.targetJson;
                    setReviewingAssessment(true); setAssessmentProposal(null);
                    try {
                      const review = runtime
                        ? await reviewScheduleAssessmentProposal(assessmentProposalEndpoint, { target, runtime }, ref)
                        : await reviewAssessmentProposal(target, ref);
                      if (assessmentReviewRequest.current === request) setAssessmentProposal({ targetJson, agentChange, review });
                    } catch (error) {
                      if (assessmentReviewRequest.current === request) setSubmitErrors(previous => ({ ...previous, targetJson: error instanceof Error ? error.message : 'Could not review authority.' }));
                    } finally { if (assessmentReviewRequest.current === request) setReviewingAssessment(false); }
                  }}>Review current assessment authority</Button>
                  {assessmentProposal?.targetJson === currentForm.targetJson && assessmentProposal.agentChange === agentChange ? <>
                    <AssessmentEngagementReview review={assessmentProposal.review} />
                    <Button type="button" onClick={() => {
                      const reviewed = structuredClone(target);
                      const values = (reviewed.initialParameters ?? reviewed) as Record<string, unknown>;
                      values.assessmentReview = assessmentProposal.review;
                      delete values.assessmentScope;
                      setEditForm(previous => previous?.targetJson === assessmentProposal.targetJson ? { ...previous, targetJson: JSON.stringify(reviewed, null, 2) } : previous);
                      setAssessmentProposal(null);
                    }}>Use reviewed authority</Button>
                  </> : null}
                </section>;
              })()}
              {currentForm.agent ? (
                <ScheduleAgentSelectionFields
                  providerProfilesEndpoint={profilesEndpoint}
                  value={currentForm.agent}
                  error={visibleFormErrors.agent}
                  onChange={(agent) => {
                    setEditForm((previous) => previous ? { ...previous, agent } : null);
                    setSubmitErrors((previous) => ({ ...previous, agent: undefined }));
                  }}
                />
              ) : null}
              <label>
                <span>Target Workflow Parameters</span>
                <textarea
                  value={currentForm.targetJson}
                  onChange={(event) => {
                    const value = event.currentTarget.value;
                    setEditForm((previous) => previous ? { ...previous, targetJson: value } : null);
                    setSubmitErrors((previous) => ({ ...previous, targetJson: undefined }));
                  }}
                  rows={9}
                  spellCheck={false}
                  aria-invalid={Boolean(visibleFormErrors.targetJson)}
                />
                {visibleFormErrors.targetJson && <span className="schedules-field-error">{visibleFormErrors.targetJson}</span>}
              </label>
              <label className="schedules-checkbox-label">
                <input
                  type="checkbox"
                  checked={currentForm.enabled}
                  onChange={(event) => {
                    const value = event.currentTarget.checked;
                    setEditForm((previous) => previous ? { ...previous, enabled: value } : null);
                  }}
                />
                <span>Enabled</span>
              </label>
              <div className="toolbar-controls">
                <Button variant="primary" type="submit" disabled={updateMutation.isPending}>
                  {updateMutation.isPending ? 'Saving' : 'Save schedule'}
                </Button>
                <Button variant="ghost"
                  type="button"
                  onClick={() => {
                    setEditForm(editFormFromSchedule(schedule));
                    setSubmitErrors({});
                    isEditingRef.current = false;
                    setIsEditing(false);
                  }}
                >
                  Cancel
                </Button>
              </div>
            </form>
          ) : (
            <dl className="schedules-detail-list">
              <div>
                <dt>Cadence</dt>
                <dd title={schedule.cron}>{describeCadence(schedule.cron, schedule.timezone)}</dd>
              </div>
              <div>
                <dt>Target</dt>
                <dd>{targetKind(schedule)}</dd>
              </div>
              <div>
                <dt>Repository</dt>
                <dd>{targetRepository(schedule)}</dd>
              </div>
              <div>
                <dt>Policy</dt>
                <dd>{policySummary(schedule)}</dd>
              </div>
              <div>
                <dt>Last Dispatch Error</dt>
                <dd>{displayValue(schedule.lastDispatchError)}</dd>
              </div>
              {schedule.providerReadinessWait?.waiting && (
                <div>
                  <dt>Deferred occurrences</dt>
                  <dd>{schedule.providerReadinessWait.count} since {schedule.providerReadinessWait.since}</dd>
                </div>
              )}
            </dl>
          )}
        </section>

        <aside className="panel--data schedules-detail-panel" aria-label="Schedule details">
          <details>
          <summary>Details</summary>
          <dl className="schedules-detail-list">
            <div>
              <dt>Cron Expression</dt>
              <dd><code>{schedule.cron}</code></dd>
            </div>
            <div>
              <dt>Timezone</dt>
              <dd>{displayValue(schedule.timezone)}</dd>
            </div>
            <div>
              <dt>Definition ID</dt>
              <dd title={definitionId}>{definitionId}</dd>
            </div>
            <div>
              <dt>Temporal Schedule ID</dt>
              <dd>{displayValue(schedule.temporalScheduleId)}</dd>
            </div>
            <div>
              <dt>Scope</dt>
              <dd>{displayValue(schedule.scopeType)} / {displayValue(schedule.scopeRef)}</dd>
            </div>
            <div>
              <dt>Type</dt>
              <dd>{displayValue(schedule.scheduleType)}</dd>
            </div>
            <div>
              <dt>Updated</dt>
              <dd>{formatWhen(schedule.updatedAt)}</dd>
            </div>
          </dl>
          </details>
        </aside>
      </div>

      <section id="schedule-runs" className="panel--data schedules-detail-panel" aria-label="Schedule run history">
        <div className="section-heading-row">
          <h3>Runs</h3>
        </div>
        <DataTable
            data={runs}
            isLoading={runsQuery.isLoading}
            loadingMessage={
              <LoadingPlaceholder
                surface="schedules"
                region="runs"
                variant="table"
                density="compact"
                preserveContext
              />
            }
            isError={runsQuery.isError}
            errorMessage={errorMessage(runsQuery.error, 'Failed to fetch schedule runs')}
            columns={[
              {
                key: 'scheduledFor',
                header: 'Scheduled For',
                render: (item) => formatWhen(item.scheduledFor),
              },
              {
                key: 'startedAt',
                header: 'Actual Start',
                render: (item) => formatWhen(item.startedAt),
              },
              {
                key: 'outcome',
                header: 'Dispatch',
                render: (item) => titleCaseLabel(formatStatusLabel(item.outcome)),
              },
              {
                key: 'execution',
                header: 'Execution',
                render: (item) => (item.execution ? (
                  <WorkflowLifecycleStatusPill
                    status={item.execution.state}
                    enableMotion={false}
                    completionDisposition={item.execution.completionDisposition}
                    objectiveOutcome={item.execution.objectiveOutcome}
                  />
                ) : '-'),
              },
              {
                key: 'trigger',
                header: 'Trigger',
                render: (item) => titleCaseLabel(formatStatusLabel(item.trigger)),
              },
              {
                key: 'temporalWorkflowId',
                header: 'Workflow',
                render: (item) => {
                  const href = runWorkflowHref(item);
                  return href ? <a href={href}>{item.temporalWorkflowId}</a> : '-';
                },
              },
              {
                key: 'message',
                header: 'Message',
                render: (item) => displayValue(item.message),
              },
            ]}
            emptyMessage="No runs recorded for this schedule."
            getRowKey={(item) => item.id}
            ariaLabel="Schedule runs"
          />
      </section>

      <section className="panel--data schedules-detail-panel" aria-label="Schedule target payload">
        <details>
          <summary>Target payload</summary>
          <pre className="schedules-json-block">{formatJsonValue(schedule.target)}</pre>
        </details>
      </section>
      </div>
    )} />
    </RecurringScheduleWorkspace>
  );
}

const SETUP_COLUMN_LABELS: Record<ScheduleSetupColumn, string> = {
  providerProfile: 'Provider Profile', repository: 'Repository', model: 'Model', effort: 'Effort',
};

function ScheduleLastResult({ schedule }: { schedule: Schedule }) {
  const result = schedule.lastResult;
  if (!result?.available) return <span>Unavailable</span>;
  return (
    <div className="schedules-secondary-cell">
      {result.workflowId && result.state && result.endedAt ? (
        <>
          <a href={`/workflows/${encodeURIComponent(result.workflowId)}?source=temporal`}>
            <WorkflowLifecycleStatusPill
              status={result.state}
              objectiveOutcome={result.objectiveOutcome}
              completionDisposition={result.completionDisposition}
              enableMotion={false}
            />
          </a>
          <span>{formatWhen(result.endedAt)}</span>
        </>
      ) : <span>-</span>}
      {result.newerRunGoing ? <span>Running</span> : null}
    </div>
  );
}

function RecurringScheduleMobileList({
  schedules,
  isLoading,
  isError,
  error,
  emptyMessage,
  setupColumns,
}: {
  schedules: Schedule[];
  setupColumns: Record<ScheduleSetupColumn, boolean>;
  isLoading: boolean;
  isError: boolean;
  error: unknown;
  emptyMessage: string;
}) {
  if (isLoading) {
    return (
      <div className="schedules-mobile-card-list" aria-busy="true">
        <LoadingPlaceholder
          surface="schedules"
          region="mobile-list"
          variant="table"
          density="compact"
          preserveContext
        />
      </div>
    );
  }
  if (isError) {
    return (
      <div className="schedules-mobile-card-list schedules-mobile-card-list-state" role="alert">
        {errorMessage(error, 'Failed to fetch schedules')}
      </div>
    );
  }
  if (schedules.length === 0) {
    return (
      <div className="schedules-mobile-card-list schedules-mobile-card-list-state">
        {emptyMessage}
      </div>
    );
  }
  return (
    <ul className="schedules-mobile-card-list" aria-label="Recurring schedule cards">
      {schedules.map((schedule) => (
        <li key={schedule.id} className="schedules-mobile-card">
          <a className="schedules-mobile-card-link" href={`/schedules/${encodeURIComponent(schedule.id)}`}>
            <span className="schedules-mobile-card-title">{schedule.name}</span>
            <span className={`schedules-state schedules-state--${scheduleState(schedule)}`}>
              {stateLabel(schedule)}
            </span>
          </a>
          <dl className="schedules-mobile-card-facts">
            <div>
              <dt>Cadence</dt>
              <dd>
                <span title={schedule.cron}>{describeCron(schedule.cron) ?? schedule.cron}</span>
                <span>{displayValue(schedule.timezone)}</span>
              </dd>
            </div>
            <div>
              <dt>Next run</dt>
              <dd>{formatWhen(schedule.nextRunAt)}</dd>
            </div>
            <div>
              <dt>Last result</dt>
              <dd><ScheduleLastResult schedule={schedule} /></dd>
            </div>
            {setupColumns.providerProfile ? <div>
              <dt>Provider Profile</dt>
              <dd>{displayValue(schedule.providerProfile)}</dd>
            </div> : null}
            {setupColumns.repository ? <div>
              <dt>Repository</dt>
              <dd>{targetRepository(schedule)}</dd>
            </div> : null}
            {setupColumns.model ? <div>
              <dt>Model</dt>
              <dd>{targetModel(schedule)}</dd>
            </div> : null}
            {setupColumns.effort ? <div>
              <dt>Effort</dt>
              <dd>{targetEffort(schedule)}</dd>
            </div> : null}
          </dl>
        </li>
      ))}
    </ul>
  );
}

function useSchedulesMobileLayout(): boolean {
  const [isMobile, setIsMobile] = useState(false);

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
      return;
    }
    const query = window.matchMedia(SCHEDULES_MOBILE_MEDIA_QUERY);
    const update = (event: MediaQueryList | MediaQueryListEvent) => setIsMobile(event.matches);
    update(query);
    query.addEventListener?.('change', update);
    return () => query.removeEventListener?.('change', update);
  }, []);

  return isMobile;
}

function ScheduleRowActions({
  schedule,
  payload,
  sources,
}: {
  schedule: Schedule;
  payload: BootPayload;
  sources: ScheduleSources | undefined;
}) {
  const queryClient = useQueryClient();
  const availability = scheduleActionAvailability(schedule, sources);
  const runNowEndpoint = scheduleEndpoint(payload, 'runNow', schedule.id);
  const updateEndpoint = scheduleEndpoint(payload, 'update', schedule.id);

  const invalidateList = () =>
    queryClient.invalidateQueries({ queryKey: ['schedules'] });

  const runNowRequestId = useRef<string | null>(null);
  const runNowMutation = useMutation({
    mutationFn: async () => {
      runNowRequestId.current ??= newRequestId();
      const response = await fetchApiResponse(runNowEndpoint, {
        method: 'POST', credentials: 'include',
        headers: { 'Idempotency-Key': runNowRequestId.current },
      }, detailErrorMessage('Failed to run schedule'));
      const run = ScheduleRunSchema.parse(await response.json());
      runNowRequestId.current = null;
      return run;
    },
    onSuccess: async () => {
      await Promise.all([
        invalidateList(),
        queryClient.invalidateQueries({ queryKey: ['schedule-runs', schedule.id] }),
      ]);
    },
  });

  const runsEndpoint = scheduleEndpoint(payload, 'runs', schedule.id);
  const runsQuery = useQuery({
    queryKey: ['schedule-runs', schedule.id, runsEndpoint],
    enabled: runNowMutation.data?.outcome === 'pending_dispatch',
    refetchInterval: (query) => {
      const run = query.state.data?.items.find((item) => item.id === runNowMutation.data?.id);
      return !run || run.outcome === 'pending_dispatch' ? 5000 : false;
    },
    queryFn: async () => {
      const response = await fetchApiResponse(runsEndpoint, { credentials: 'include' }, 'Failed to fetch schedule runs');
      return ScheduleRunsResponseSchema.parse(await response.json());
    },
  });
  const currentRun = runsQuery.data?.items.find((run) => run.id === runNowMutation.data?.id)
    || runNowMutation.data;

  const pauseResumeMutation = useMutation({
    mutationFn: async (enabled: boolean) => {
      const response = await fetchApiResponse(updateEndpoint, {
        method: 'PATCH',
        credentials: 'include',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ enabled, version: schedule.version }),
      }, detailErrorMessage(`Failed to ${enabled ? 'resume' : 'pause'} schedule`));
      return ScheduleSchema.parse(await response.json());
    },
    onSuccess: () => invalidateList(),
  });

  const busy = runNowMutation.isPending || pauseResumeMutation.isPending;
  const pauseLabel = schedule.enabled ? 'Pause' : 'Resume';

  // Safe, common row actions only. Destructive delete stays on detail
  // (docs/UI/RecurringSchedulesPage.md#s21) with confirmation + permission handling.
  return (
    <div className="schedules-row-actions">
      {currentRun && <RunNowResult run={currentRun} />}
      <Button variant="secondary"
        type="button"
        onClick={() => runNowMutation.mutate()}
        disabled={busy || !availability.canRun}
        {...(runNowMutation.isError
          ? { title: errorMessage(runNowMutation.error, 'Failed to run schedule') }
          : availability.canRun
          ? {}
          : { title: availability.runReason })}
        aria-label={`Run ${schedule.name} now`}
      >
        {runNowMutation.isPending ? 'Requesting' : 'Run now'}
      </Button>
      <Button variant="secondary"
        type="button"
        onClick={() => pauseResumeMutation.mutate(!schedule.enabled)}
        disabled={busy || !availability.canEdit}
        {...(pauseResumeMutation.isError
          ? {
              title: errorMessage(
                pauseResumeMutation.error,
                `Failed to ${schedule.enabled ? 'pause' : 'resume'} schedule`,
              ),
            }
          : availability.canEdit
          ? {}
          : { title: availability.editReason })}
        aria-label={`${pauseLabel} ${schedule.name}`}
      >
        {pauseResumeMutation.isPending ? 'Updating' : pauseLabel}
      </Button>
    </div>
  );
}

function RecurringFilterForm({
  filters,
  onChange,
}: {
  filters: RecurringFilters;
  onChange: (key: RecurringFilterKey, value: string) => void;
}) {
  return (
    <div className="manifests-filter-grid schedules-filter-grid">
      {(Object.keys(RECURRING_FILTER_LABELS) as RecurringFilterKey[]).map((key) => (
        <label className="workflow-list-filter-control" key={key}>
          <span>{RECURRING_FILTER_LABELS[key]}</span>
          <input
            value={filters[key]}
            onChange={(event) => onChange(key, event.currentTarget.value)}
            aria-label={`${RECURRING_FILTER_LABELS[key]} filter value`}
          />
        </label>
      ))}
    </div>
  );
}

function RecurringColumnFilter({
  header,
  filterKey,
  filters,
  openFilter,
  setOpenFilter,
  setFilter,
}: {
  /** Replaces the plain label, e.g. with a sort button. */
  header?: ReactNode;
  filterKey: RecurringFilterKey;
  filters: RecurringFilters;
  openFilter: RecurringFilterKey | null;
  setOpenFilter: (key: RecurringFilterKey | null) => void;
  setFilter: (key: RecurringFilterKey, value: string) => void;
}) {
  const label = RECURRING_FILTER_LABELS[filterKey];
  const active = Boolean(filters[filterKey].trim());
  const expanded = openFilter === filterKey;
  return (
    <WorkflowColumnHeader
      label={header ?? label}
      filterButton={
        <WorkflowColumnFilterButton
          active={active}
          expanded={expanded}
          ariaLabel={active ? `${label} filter: ${filters[filterKey]}` : `${label} filter. No filter applied.`}
          onClick={() => setOpenFilter(expanded ? null : filterKey)}
        />
      }
    >
      {expanded ? (
        <div className="workflow-list-column-filter-popover" role="dialog" aria-label={`${label} filter`}>
          <div className="workflow-list-column-filter-title">{label} filter</div>
          <label className="workflow-list-filter-control">
            <span>{label}</span>
            <input
              autoFocus
              value={filters[filterKey]}
              onChange={(event) => setFilter(filterKey, event.currentTarget.value)}
              aria-label={`${label} filter value`}
            />
          </label>
        </div>
      ) : null}
    </WorkflowColumnHeader>
  );
}

export function SchedulesPage({ payload }: { payload: BootPayload }) {
  const routeDefinitionId = useMemo(() => scheduleRouteDefinitionId(payload), [payload]);
  const listDisplayMode = recurringListDisplayMode(payload, Boolean(routeDefinitionId));

  const initialUrlState = useMemo(() => recurringListUrlStateFromSearch(safeRecurringSearchParams()), []);
  const [filters, setFilters] = useState<RecurringFilters>(initialUrlState.filters);
  const [pageSize, setPageSize] = useState(initialUrlState.pageSize);
  const [cursor, setCursor] = useState(initialUrlState.cursor);
  const [cursorStack, setCursorStack] = useState<string[]>([]);
  const [sort, setSort] = useState<RecurringSortKey>(initialUrlState.sort);
  const [sortDir, setSortDir] = useState<RecurringSortDirection>(initialUrlState.sortDir);
  const [openFilter, setOpenFilter] = useState<RecurringFilterKey | null>(null);
  const [mobileFiltersOpen, setMobileFiltersOpen] = useState(false);
  const [viewOptionsOpen, setViewOptionsOpen] = useState(false);
  const viewOptionsTrigger = useRef<HTMLButtonElement | null>(null);
  const viewOptionsClose = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    if (viewOptionsOpen) viewOptionsClose.current?.querySelector("button")?.focus();
  }, [viewOptionsOpen]);
  const closeViewOptions = () => {
    setViewOptionsOpen(false);
    viewOptionsTrigger.current?.focus();
  };
  const [setupColumns, setSetupColumns] = useState(
    () => readDashboardPreferences().recurringSetupColumnVisibility,
  );
  const changeSetupColumn = (column: ScheduleSetupColumn, enabled: boolean) => {
    const updated = { ...setupColumns, [column]: enabled };
    setSetupColumns(updated);
    updateDashboardPreferences({ recurringSetupColumnVisibility: updated });
  };
  const viewOptionsButton = (
    <Button variant="secondary" type="button" aria-label="View options"
      aria-haspopup="dialog" aria-expanded={viewOptionsOpen}
      onClick={(event) => { viewOptionsTrigger.current = event.currentTarget; setViewOptionsOpen(true); }}>
      View options
    </Button>
  );
  const baseListEndpoint = useMemo(() => scheduleListEndpoint(payload), [payload]);
  const listEndpoint = useMemo(
    () => appendScheduleListParams(baseListEndpoint, filters, { pageSize, cursor, sort, sortDir }),
    [baseListEndpoint, cursor, filters, pageSize, sort, sortDir],
  );
  const sources = useMemo(() => scheduleSources(payload), [payload]);
  const hasActiveFilters = useMemo(
    () => activeRecurringFilterEntries(filters).length > 0 || hasActiveScheduleListFilters(baseListEndpoint),
    [baseListEndpoint, filters],
  );
  const emptyMessage = hasActiveFilters
    ? 'No recurring schedules match the current filters.'
    : 'No recurring schedules yet. Create one from the workflow page.';
  const { data, isLoading, isError, error, isFetching, refetch } = useQuery({
    queryKey: ['schedules', listEndpoint],
    enabled: !routeDefinitionId || listDisplayMode === 'sidebar',
    queryFn: async () => {
      const response = await fetchApiResponse(
        listEndpoint,
        { credentials: 'include' },
        ({ status, statusText }) => scheduleListErrorMessage(status, statusText),
      );
      return SchedulesResponseSchema.parse(await response.json());
    },
  });

  const schedules = data?.items || [];
  const visibleScheduleIds = useMemo(
    () => (!routeDefinitionId && data ? data.items.map((schedule) => schedule.id) : null),
    [data, routeDefinitionId],
  );
  usePublishVisibleCollectionItems('recurring', visibleScheduleIds);
  const activeFilters = activeRecurringFilterEntries(filters);
  const nextCursor = cleanCursor(data?.nextPageToken || null);
  const pageIndex = cursorStack.length;
  const isMobileLayout = useSchedulesMobileLayout();

  const pendingOwnSearches = useRef<string[]>([]);
  const listUrlQuery = recurringListUrlQuery({ filters, pageSize, cursor, sort, sortDir });
  useEffect(() => {
    if (typeof window === 'undefined' || routeDefinitionId) {
      return;
    }
    const timer = window.setTimeout(() => {
      const nextUrl = `${window.location.pathname}${listUrlQuery ? `?${listUrlQuery}` : ''}`;
      if (`${window.location.pathname}${window.location.search}` !== nextUrl) {
        // Remember writes until the router observes them: an older echo
        // must not replace input entered while its transition was pending.
        pendingOwnSearches.current.push(listUrlQuery ? `?${listUrlQuery}` : '');
        navigateTo(nextUrl, { replace: true });
      }
    }, 250);
    return () => window.clearTimeout(timer);
  }, [listUrlQuery, routeDefinitionId]);

  // Follow URL changes this table did not write (the Recurring nav link,
  // Back/Forward): the page stays mounted across query changes.
  const adoptUrlSearch = (search: string) => {
    const ownWrite = pendingOwnSearches.current.indexOf(search);
    if (ownWrite >= 0) {
      // A coalesced observation also supersedes earlier writes.
      pendingOwnSearches.current.splice(0, ownWrite + 1);
      return;
    }
    pendingOwnSearches.current = [];
    const next = recurringListUrlStateFromSearch(new URLSearchParams(search));
    if (recurringListUrlQuery(next) === listUrlQuery) {
      return;
    }
    setFilters(next.filters);
    setPageSize(next.pageSize);
    setCursor(next.cursor);
    setCursorStack([]);
    setSort(next.sort);
    setSortDir(next.sortDir);
  };

  const setFilter = (key: RecurringFilterKey, value: string) => {
    setFilters((current) => ({ ...current, [key]: value.slice(0, 160) }));
    setCursor('');
    setCursorStack([]);
  };

  const clearFilter = (key: RecurringFilterKey) => {
    setFilter(key, '');
    setOpenFilter(key);
  };

  const changePageSize = (size: number) => {
    setPageSize(size);
    setCursor('');
    setCursorStack([]);
  };

  const changeSort = (key: RecurringSortKey) => {
    setSort((current) => {
      if (current === key) {
        setSortDir((direction) => (direction === 'asc' ? 'desc' : 'asc'));
        return current;
      }
      setSortDir('asc');
      return key;
    });
    setCursor('');
    setCursorStack([]);
  };

  const columnAriaSort = (key: RecurringSortKey) => (
    sort === key ? (sortDir === 'asc' ? 'ascending' : 'descending') : 'none'
  );

  const sortableHeader = (key: RecurringSortKey, label: string) => (
    <button
      type="button"
      className="data-table__sort"
      onClick={() => changeSort(key)}
      aria-label={`${label}. Server sorted ${sort === key ? sortDir : 'not active'}.`}
    >
      <span>{label}</span>
      <span aria-hidden="true" className="data-table__sort-indicator">
        {sort === key ? (sortDir === 'asc' ? '▲' : '▼') : '↕'}
      </span>
    </button>
  );

  useEffect(() => {
    if (routeDefinitionId) {
      return;
    }
    const request = readRecurringScheduleFocusRequest();
    if (!request || (request.target !== 'table-row' && request.target !== 'table-title')) {
      return;
    }
    if (request.target === 'table-row' && request.definitionId) {
      const rowLink = findRecurringScheduleFocusElement(
        'data-recurring-table-row-focus',
        request.definitionId,
      );
      if (focusRecurringElement(rowLink)) {
        return;
      }
    }
    if (!isLoading) {
      focusRecurringElement(document.querySelector<HTMLElement>('[data-recurring-table-title]'));
    }
  }, [isLoading, routeDefinitionId, schedules]);

  if (routeDefinitionId) {
    return (
      <ScheduleDetailPage
        payload={payload}
        definitionId={routeDefinitionId}
        listDisplayMode={listDisplayMode}
        sidebarSchedules={schedules}
        isSidebarLoading={isLoading}
        sidebarError={isError ? error : null}
        onSidebarRetry={() => void refetch()}
      />
    );
  }

  return (
    <div className="schedules-page stack">
      <RouterSearchListener onSearchChange={adoptUrlSearch} />
      <RecurringTableTitle />
      <section className="schedules-table-panel" aria-label="Recurring schedule list">
        <div className="schedules-mobile-tools">
        <Button
          variant="icon"
          className="schedules-mobile-filter-entry"
          aria-label="Filter recurring schedules"
          aria-haspopup="dialog"
          aria-expanded={mobileFiltersOpen}
          onClick={() => setMobileFiltersOpen(true)}
        >
          <ListFilter size={18} aria-hidden="true" />
        </Button>
        {isMobileLayout ? viewOptionsButton : null}
        </div>
        {viewOptionsOpen ? (
          <div className="workflow-list-advanced-filter-backdrop" role="presentation">
            <div className="workflow-list-advanced-filter-drawer" role="dialog"
              aria-modal="true" aria-label="Schedule view options"
              onKeyDown={(event) => {
                if (event.key === 'Escape') { event.preventDefault(); closeViewOptions(); }
                if (event.key === 'Tab') {
                  const focusable = Array.from(event.currentTarget.querySelectorAll<HTMLElement>('button, input'));
                  const first = focusable[0];
                  const last = focusable[focusable.length - 1];
                  if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
                  if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
                }
              }}>
              <div className="section-heading-row" ref={viewOptionsClose}>
                <h3>View options</h3>
                <Button variant="ghost" type="button" onClick={closeViewOptions}>Close</Button>
              </div>
              <fieldset className="workflow-list-view-options-group">
                <legend>Optional setup columns</legend>
                {SCHEDULE_SETUP_COLUMNS.map((column) => (
                  <label className="checkbox" key={column}>
                    <input type="checkbox" checked={setupColumns[column]}
                      onChange={(event) => changeSetupColumn(column, event.target.checked)} />
                    {SETUP_COLUMN_LABELS[column]}
                  </label>
                ))}
              </fieldset>
            </div>
          </div>
        ) : null}
        {activeFilters.length > 0 ? (
          <div className="workflow-list-filter-chips" aria-label="Active filters" aria-live="polite">
            {activeFilters.map(([key, value]) => (
              <span className="workflow-list-filter-chip" key={key}>
                <button
                  type="button"
                  className="workflow-list-filter-chip-open"
                  onClick={() => {
                    setOpenFilter(key);
                    setMobileFiltersOpen(true);
                  }}
                  aria-label={`${RECURRING_FILTER_LABELS[key]} filter: ${value}`}
                >
                  <strong>{RECURRING_FILTER_LABELS[key]}</strong>: {value}
                </button>
                <button
                  type="button"
                  className="workflow-list-filter-chip-remove"
                  onClick={() => clearFilter(key)}
                  aria-label={`Remove ${RECURRING_FILTER_LABELS[key]} filter`}
                >
                  x
                </button>
              </span>
            ))}
          </div>
        ) : null}
        {mobileFiltersOpen ? (
          <div className="workflow-list-advanced-filter-backdrop" role="presentation">
            <div className="workflow-list-advanced-filter-drawer" role="dialog" aria-modal="true" aria-label="Recurring filters">
              <div className="section-heading-row">
                <h3>Filters</h3>
                <Button variant="ghost" type="button" onClick={() => setMobileFiltersOpen(false)} aria-label="Close filters">
                  Close
                </Button>
              </div>
              <RecurringFilterForm filters={filters} onChange={setFilter} />
              <div className="workflow-list-filter-actions">
                <Button variant="ghost"
                  type="button"
                  onClick={() => {
                    setFilters(EMPTY_RECURRING_FILTERS);
                    setCursor('');
                    setCursorStack([]);
                  }}
                >
                  Reset filters
                </Button>
                <Button variant="secondary" type="button" onClick={() => setMobileFiltersOpen(false)}>
                  Apply filters
                </Button>
              </div>
            </div>
          </div>
        ) : null}
        {isMobileLayout ? (
          <RecurringScheduleMobileList
            schedules={schedules}
            isLoading={isLoading}
            isError={isError}
            error={error}
            emptyMessage={emptyMessage}
            setupColumns={setupColumns}
          />
        ) : null}
        <DataTable
            data={schedules}
            isLoading={isLoading}
            loadingMessage={
              <LoadingPlaceholder
                surface="schedules"
                region="list"
                variant="table"
                density="compact"
                preserveContext
              />
            }
            isError={isError}
            errorMessage={errorMessage(error, 'Failed to fetch schedules')}
            columns={([
              {
                key: 'name',
                header: (
                  <RecurringColumnFilter
                    filterKey="schedule"
                    filters={filters}
                    openFilter={openFilter}
                    setOpenFilter={setOpenFilter}
                    setFilter={setFilter}
                  />
                ),
                render: (item) => (
                  <div className="schedules-primary-cell">
                    <a
                      href={`/schedules/${encodeURIComponent(item.id)}`}
                      data-recurring-table-row-focus={item.id}
                    >
                      {item.name}
                    </a>
                  </div>
                ),
              },
              {
                key: 'enabled',
                header: (
                  <RecurringColumnFilter
                    filterKey="state"
                    filters={filters}
                    openFilter={openFilter}
                    setOpenFilter={setOpenFilter}
                    setFilter={setFilter}
                  />
                ),
                render: (item) => (
                  <span className={`schedules-state schedules-state--${scheduleState(item)}`}>
                    {stateLabel(item)}
                  </span>
                ),
              },
              {
                key: 'cron',
                header: (
                  <RecurringColumnFilter
                    filterKey="cadence"
                    filters={filters}
                    openFilter={openFilter}
                    setOpenFilter={setOpenFilter}
                    setFilter={setFilter}
                  />
                ),
                render: (item) => (
                  <div className="schedules-secondary-cell">
                    <strong title={item.cron}>{describeCron(item.cron) ?? item.cron}</strong>
                    <span>{displayValue(item.timezone)}</span>
                  </div>
                ),
              },
              {
                key: 'nextRunAt',
                header: sortableHeader('nextRunAt', 'Next Run'),
                ariaSort: columnAriaSort('nextRunAt'),
                render: (item) => formatWhen(item.nextRunAt),
              },
              {
                key: 'lastResult',
                header: 'Last result',
                render: (item) => <ScheduleLastResult schedule={item} />,
              },
              {
                key: 'providerProfile',
                header: (
                  <RecurringColumnFilter
                    header={sortableHeader('providerProfile', 'Provider Profile')}
                    filterKey="providerProfile"
                    filters={filters}
                    openFilter={openFilter}
                    setOpenFilter={setOpenFilter}
                    setFilter={setFilter}
                  />
                ),
                ariaSort: columnAriaSort('providerProfile'),
                render: (item) => displayValue(item.providerProfile),
              },
              {
                key: 'repository',
                header: <RecurringColumnFilter filterKey="repository" filters={filters} openFilter={openFilter} setOpenFilter={setOpenFilter} setFilter={setFilter} />,
                render: targetRepository,
              },
              {
                key: 'model',
                header: 'Model',
                render: targetModel,
              },
              {
                key: 'effort',
                header: 'Effort',
                render: targetEffort,
              },
            ] satisfies Column<Schedule>[]).filter((column) => (
              !SCHEDULE_SETUP_COLUMNS.includes(column.key as ScheduleSetupColumn)
              || setupColumns[column.key as ScheduleSetupColumn]
            ))}
            rowActionsHeader={isMobileLayout ? 'Actions' : (
              <div className="schedules-actions-header">Actions {viewOptionsButton}</div>
            )}
            rowActions={(item) => (
              <ScheduleRowActions
                schedule={item}
                payload={payload}
                sources={sources}
              />
            )}
            emptyMessage={emptyMessage}
            getRowKey={(item) => item.id}
            ariaLabel="Recurring schedules"
          />
        <div className="queue-pagination workflow-list-footer-pagination">
          <PageSizeSelector pageSize={pageSize} onPageSizeChange={changePageSize} disabled={isLoading || isFetching} />
          <span className="workflow-list-footer-page-summary">
            Page {pageIndex + 1} · {schedules.length} shown
          </span>
          <Button variant="secondary"
            type="button"
            className="queue-pagination-button"
            disabled={cursorStack.length === 0 || isLoading || isFetching}
            onClick={() => {
              const previousStack = cursorStack.slice(0, -1);
              setCursor(cursorStack[cursorStack.length - 1] || '');
              setCursorStack(previousStack);
            }}
          >
            Previous
          </Button>
          <Button variant="secondary"
            type="button"
            className="queue-pagination-button"
            disabled={!nextCursor || isLoading || isFetching}
            onClick={() => {
              setCursorStack((current) => [...current, cursor]);
              setCursor(nextCursor);
            }}
          >
            Next
          </Button>
        </div>
      </section>
    </div>
  );
}
export default SchedulesPage;
