// MM-964: Local-first dashboard preference layer.
//
// This utility is the single source of truth for operator-tunable dashboard
// preferences (workflow list columns/density, create-page expert mode default,
// workflow detail debug visibility/sidebar layout, and related defaults). Preferences are
// stored locally in `localStorage` under one versioned key and are always read
// back through a validation/sanitization pass so a corrupt, partial, or
// hand-edited blob can never crash the dashboard — invalid values silently fall
// back to the documented defaults.
//
// Scope note: every field below is part of the preference data model and is
// validated and persisted. The first wiring pass connects density, visible
// columns, page size, and live updates (workflow list), the guided/expert
// default (create page), and debug visibility (workflow detail). The remaining
// fields are stored and reset by the same layer so later UI can adopt them
// without a storage migration.

import { DEFAULT_PAGE_SIZE, PAGE_SIZE_OPTIONS } from '../components/PageSizeSelector';
import {
  isCollectionListDisplayMode,
  type CollectionListDisplayMode,
} from '../lib/collectionListDisplayMode';

export const DASHBOARD_PREFERENCES_STORAGE_KEY = 'moonmind.dashboard.preferences';
export const DASHBOARD_PREFERENCES_CHANGED_EVENT = 'moonmind:dashboard-preferences-changed';

// Version 2 replaces the workflow-only collapse boolean with the same typed
// display-mode contract used by every collection. Version 3 adds the
// independent Skills collection display preferences. Versions 1 and 2 are
// migrated below without losing unrelated settings.
export const DASHBOARD_PREFERENCES_VERSION = 3;

export type WorkflowListDensity = 'comfortable' | 'compact';

export type WorkflowDetailTab = 'overview' | 'steps' | 'artifacts' | 'runs' | 'debug';

// Columns the operator may hide on the workflow list. The workflow title column
// is the primary anchor and is intentionally not toggleable, so it is excluded
// from this set.
export const TOGGLEABLE_WORKFLOW_LIST_COLUMNS = [
  'status',
  'progress',
  'repository',
  'providerProfile',
  'updatedAt',
] as const;

export type ToggleableWorkflowListColumn = (typeof TOGGLEABLE_WORKFLOW_LIST_COLUMNS)[number];

export const SCHEDULE_SETUP_COLUMNS = ['providerProfile', 'repository', 'model', 'effort'] as const;
export type ScheduleSetupColumn = (typeof SCHEDULE_SETUP_COLUMNS)[number];

export const WORKFLOW_DETAIL_TABS: readonly WorkflowDetailTab[] = [
  'overview',
  'steps',
  'artifacts',
  'runs',
  'debug',
];

// Allowed page sizes reuse the PageSizeSelector options so a persisted value
// can never select an unsupported page size.
export const WORKFLOW_LIST_PAGE_SIZES = PAGE_SIZE_OPTIONS;

export type DashboardPreferences = {
  /** Workflow list row density. */
  workflowListDensity: WorkflowListDensity;
  /** Visibility of each toggleable workflow list column. */
  workflowListColumnVisibility: Record<ToggleableWorkflowListColumn, boolean>;
  /** Default status filter applied on the workflow list. */
  workflowListDefaultStatuses: string[];
  /** Workflow list page size. */
  workflowListPageSize: number;
  /** Client-side order of the current page; never a server/API sort. */
  workflowListSort: { field: string; direction: 'asc' | 'desc' };
  /** Whether the workflow list polls for live updates. */
  liveUpdatesEnabled: boolean;
  /** Create page guided (false) vs expert/advanced (true) default. */
  createExpertMode: boolean;
  /** Persisted Workflow collection list display mode. */
  workflowListDisplayMode: CollectionListDisplayMode;
  /** Last workflow explicitly opened by the operator. */
  lastSelectedWorkflowId: string;
  /**
   * Persisted Recurring list display mode. Reseeded on load so a direct visit to
   * `/schedules/{definitionId}` can honor a persisted `hidden`; `/schedules`
   * always resolves to `table` regardless of this value (route-owned).
   */
  recurringListDisplayMode: CollectionListDisplayMode;
  /** Optional setup columns in both recurring table and cards. */
  recurringSetupColumnVisibility: Record<ScheduleSetupColumn, boolean>;
  /** Last recurring schedule definition explicitly opened by the operator. */
  lastSelectedDefinitionId: string;
  /**
   * Persisted Skills list display mode. Reseeded on load so a direct visit to
   * `/skills/{skillId}` can honor a persisted `hidden` or `sidebar`; `/skills`
   * always resolves to `table` regardless of this value (route-owned).
   */
  skillsListDisplayMode: CollectionListDisplayMode;
  /** Last skill explicitly opened by the operator. */
  lastSelectedSkillId: string;
  /** Preferred default workflow detail tab. */
  preferredDetailTab: WorkflowDetailTab;
  /** Preferred runtime default for the create page, where safe. */
  defaultRuntime: string;
  /** Preferred provider profile default for the create page, where safe. */
  defaultProviderProfile: string;
  /** Preferred model default for the create page, where safe. */
  defaultModel: string;
};

export const DEFAULT_DASHBOARD_PREFERENCES: DashboardPreferences = {
  workflowListDensity: 'comfortable',
  workflowListColumnVisibility: {
    status: true,
    progress: true,
    repository: true,
    providerProfile: true,
    updatedAt: true,
  },
  workflowListDefaultStatuses: [],
  workflowListPageSize: DEFAULT_PAGE_SIZE,
  workflowListSort: { field: 'updatedAt', direction: 'desc' },
  liveUpdatesEnabled: true,
  createExpertMode: false,
  workflowListDisplayMode: 'sidebar',
  lastSelectedWorkflowId: '',
  recurringListDisplayMode: 'table',
  recurringSetupColumnVisibility: {
    providerProfile: false, repository: false, model: false, effort: false,
  },
  lastSelectedDefinitionId: '',
  skillsListDisplayMode: 'table',
  lastSelectedSkillId: '',
  preferredDetailTab: 'overview',
  defaultRuntime: '',
  defaultProviderProfile: '',
  defaultModel: '',
};

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function sanitizeDensity(value: unknown): WorkflowListDensity {
  return value === 'compact' ? 'compact' : DEFAULT_DASHBOARD_PREFERENCES.workflowListDensity;
}

function sanitizeColumnVisibility(
  value: unknown,
): Record<ToggleableWorkflowListColumn, boolean> {
  const base = { ...DEFAULT_DASHBOARD_PREFERENCES.workflowListColumnVisibility };
  if (!isPlainObject(value)) return base;
  for (const column of TOGGLEABLE_WORKFLOW_LIST_COLUMNS) {
    const candidate = value[column];
    if (typeof candidate === 'boolean') {
      base[column] = candidate;
    }
  }
  // MoonLadderStudios/MoonMind#4640: Provider Profile replaced the Runtime
  // column, so a stored Runtime visibility choice carries over until the
  // preference is saved again. Only visibility migrates; saved runtime query
  // filters keep their own meaning.
  if (typeof value.providerProfile !== 'boolean' && typeof value.targetRuntime === 'boolean') {
    base.providerProfile = value.targetRuntime;
  }
  return base;
}

function sanitizeStringList(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  const seen = new Set<string>();
  for (const entry of value) {
    if (typeof entry !== 'string') continue;
    const trimmed = entry.trim();
    if (trimmed) seen.add(trimmed);
  }
  return Array.from(seen);
}

function sanitizePageSize(value: unknown): number {
  if (
    typeof value === 'number' &&
    (WORKFLOW_LIST_PAGE_SIZES as readonly number[]).includes(value)
  ) {
    return value;
  }
  return DEFAULT_DASHBOARD_PREFERENCES.workflowListPageSize;
}

function sanitizeBoolean(value: unknown, fallback: boolean): boolean {
  return typeof value === 'boolean' ? value : fallback;
}

function sanitizeDetailTab(value: unknown): WorkflowDetailTab {
  return WORKFLOW_DETAIL_TABS.includes(value as WorkflowDetailTab)
    ? (value as WorkflowDetailTab)
    : DEFAULT_DASHBOARD_PREFERENCES.preferredDetailTab;
}

function sanitizeString(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

function sanitizeListDisplayMode(
  value: unknown,
  fallback: CollectionListDisplayMode,
): CollectionListDisplayMode {
  return typeof value === 'string' && isCollectionListDisplayMode(value) ? value : fallback;
}

/**
 * Coerce an arbitrary parsed value into a fully-populated, valid preferences
 * object. Unknown, missing, or wrong-typed fields fall back to their defaults
 * field-by-field, so a partial blob keeps whatever valid values it has.
 */
export function sanitizeDashboardPreferences(value: unknown): DashboardPreferences {
  if (!isPlainObject(value)) {
    return { ...DEFAULT_DASHBOARD_PREFERENCES };
  }
  return {
    workflowListDensity: sanitizeDensity(value.workflowListDensity),
    workflowListColumnVisibility: sanitizeColumnVisibility(value.workflowListColumnVisibility),
    workflowListDefaultStatuses: sanitizeStringList(value.workflowListDefaultStatuses),
    workflowListPageSize: sanitizePageSize(value.workflowListPageSize),
    workflowListSort: isPlainObject(value.workflowListSort)
      && ['title', 'status', 'progress', 'repository', 'providerProfile', 'updatedAt'].includes(String(value.workflowListSort.field))
      && ['asc', 'desc'].includes(String(value.workflowListSort.direction))
      ? { field: String(value.workflowListSort.field), direction: value.workflowListSort.direction as 'asc' | 'desc' }
      : { ...DEFAULT_DASHBOARD_PREFERENCES.workflowListSort },
    liveUpdatesEnabled: sanitizeBoolean(
      value.liveUpdatesEnabled,
      DEFAULT_DASHBOARD_PREFERENCES.liveUpdatesEnabled,
    ),
    createExpertMode: sanitizeBoolean(
      value.createExpertMode,
      DEFAULT_DASHBOARD_PREFERENCES.createExpertMode,
    ),
    workflowListDisplayMode: sanitizeListDisplayMode(
      value.workflowListDisplayMode,
      DEFAULT_DASHBOARD_PREFERENCES.workflowListDisplayMode,
    ),
    lastSelectedWorkflowId: sanitizeString(value.lastSelectedWorkflowId),
    recurringListDisplayMode: sanitizeListDisplayMode(
      value.recurringListDisplayMode,
      DEFAULT_DASHBOARD_PREFERENCES.recurringListDisplayMode,
    ),
    recurringSetupColumnVisibility: Object.fromEntries(SCHEDULE_SETUP_COLUMNS.map((column) => [
      column,
      isPlainObject(value.recurringSetupColumnVisibility)
        && value.recurringSetupColumnVisibility[column] === true,
    ])) as Record<ScheduleSetupColumn, boolean>,
    lastSelectedDefinitionId: sanitizeString(value.lastSelectedDefinitionId),
    skillsListDisplayMode: sanitizeListDisplayMode(
      value.skillsListDisplayMode,
      DEFAULT_DASHBOARD_PREFERENCES.skillsListDisplayMode,
    ),
    lastSelectedSkillId: sanitizeString(value.lastSelectedSkillId),
    preferredDetailTab: sanitizeDetailTab(value.preferredDetailTab),
    defaultRuntime: sanitizeString(value.defaultRuntime),
    defaultProviderProfile: sanitizeString(value.defaultProviderProfile),
    defaultModel: sanitizeString(value.defaultModel),
  };
}

type StoredEnvelope = {
  version: number;
  preferences: unknown;
};

function migrateStoredPreferences(envelope: Partial<StoredEnvelope>): unknown {
  if (envelope.version === DASHBOARD_PREFERENCES_VERSION) return envelope.preferences;
  // Version 2 blobs simply predate the Skills preferences; keep every stored
  // field and let sanitization fill the new Skills defaults.
  if (envelope.version === 2) return envelope.preferences;
  if (envelope.version !== 1 || !isPlainObject(envelope.preferences)) return null;

  const legacy = envelope.preferences as Record<string, unknown>;
  return {
    ...legacy,
    workflowListDisplayMode:
      legacy.workflowWorkspaceSidebarCollapsed === true ? 'hidden' : 'sidebar',
  };
}

/**
 * Read the persisted dashboard preferences. Any failure — unavailable storage,
 * unparseable JSON, a version mismatch, or an invalid shape — resolves to the
 * defaults instead of throwing.
 */
export function readDashboardPreferences(): DashboardPreferences {
  try {
    const raw = window.localStorage.getItem(DASHBOARD_PREFERENCES_STORAGE_KEY);
    if (!raw) return { ...DEFAULT_DASHBOARD_PREFERENCES };
    const parsed = JSON.parse(raw) as unknown;
    if (!isPlainObject(parsed)) return { ...DEFAULT_DASHBOARD_PREFERENCES };
    const envelope = parsed as Partial<StoredEnvelope>;
    const migrated = migrateStoredPreferences(envelope);
    return migrated === null
      ? { ...DEFAULT_DASHBOARD_PREFERENCES }
      : sanitizeDashboardPreferences(migrated);
  } catch {
    return { ...DEFAULT_DASHBOARD_PREFERENCES };
  }
}

/**
 * Persist a complete set of dashboard preferences. The value is sanitized
 * before writing so callers cannot store an invalid blob. Storage failures are
 * swallowed to keep preferences best-effort.
 */
export function writeDashboardPreferences(
  preferences: DashboardPreferences,
): DashboardPreferences {
  const sanitized = sanitizeDashboardPreferences(preferences);
  try {
    const envelope: StoredEnvelope = {
      version: DASHBOARD_PREFERENCES_VERSION,
      preferences: sanitized,
    };
    window.localStorage.setItem(
      DASHBOARD_PREFERENCES_STORAGE_KEY,
      JSON.stringify(envelope),
    );
    window.dispatchEvent(new Event(DASHBOARD_PREFERENCES_CHANGED_EVENT));
  } catch {
    // Keep dashboard preferences best-effort when storage is unavailable.
  }
  return sanitized;
}

/**
 * Apply a partial patch on top of the currently stored preferences and persist
 * the result. Returns the new, sanitized preferences.
 */
export function updateDashboardPreferences(
  patch: Partial<DashboardPreferences>,
): DashboardPreferences {
  const current = readDashboardPreferences();
  return writeDashboardPreferences({ ...current, ...patch });
}

/**
 * Reset all dashboard preferences to their defaults by removing the stored
 * blob. Returns the default preferences.
 */
export function resetDashboardPreferences(): DashboardPreferences {
  try {
    window.localStorage.removeItem(DASHBOARD_PREFERENCES_STORAGE_KEY);
  } catch {
    // Best-effort reset; defaults are returned regardless.
  }
  window.dispatchEvent(new Event(DASHBOARD_PREFERENCES_CHANGED_EVENT));
  return { ...DEFAULT_DASHBOARD_PREFERENCES };
}
