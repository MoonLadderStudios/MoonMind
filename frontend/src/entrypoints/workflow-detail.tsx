import { AssessmentOccurrenceEvidence } from '../components/workflows/AssessmentOccurrenceEvidence';
import { SecurityFindingsPanel, SecurityEvidenceSchema, SecurityEvidenceSummary } from '../components/workflows/SecurityFindingsPanel';
import type { SecurityFindingSelection } from '../lib/remediationCreateDraft';
import { AssessmentEngagementReview } from "../components/workflows/AssessmentEngagementReview";
import { copyAssessmentReview } from "../lib/assessmentEngagement";
import { Button } from '../components/Button';
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type Dispatch,
  type ReactNode,
  type SetStateAction,
} from 'react';
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import Anser from 'anser';
import { Virtuoso } from 'react-virtuoso';
import { z } from 'zod';
import { BootPayload } from '../boot/parseBootPayload';
import {
  CheckpointBranchStatusPill,
  CheckpointBranchTurnStatusPill,
  DependencyStatusPill,
  StepExecutionStatusPill,
  StepLedgerStatusPill,
  WorkflowLifecycleStatusPill,
} from '../components/ExecutionStatusPill';
import { STEP_CHECK_STATUS } from '../status/statusVocabulary';
import { WORKFLOW_OBJECTIVE_OUTCOMES, formatWorkflowSummary, resolveWorkflowDisplayStatus } from '../status/workflowStatus';
import { AttachmentImagePreview } from '../components/AttachmentImagePreview';
import { DashboardActionDialog, useActionConfirmation } from '../components/DashboardActionDialog';
import { EntityDetailFrame } from '../components/EntityDetailFrame';
import {
  DashboardToastProvider,
  useDashboardToast,
} from '../components/dashboard/DashboardToast';
import { executionStatusPillProps } from '../utils/executionStatusPillClasses';
import { CANONICAL_STEP_STATUSES, StatusIcon } from '../utils/statusIcons';
import { SkillProvenanceBadge } from '../components/skills/SkillProvenanceBadge';
import {
  Fact,
  FactGroup,
  FlatFactGrid,
  TechnicalDetailsDisclosure,
} from '../components/workflows/WorkflowDetailFacts';
import { PageHeader } from '../components/dashboard/PageHeader';
import { LogPanel } from '../components/dashboard/LogPanel';
import { LoadingPlaceholder } from '../components/dashboard/LoadingPlaceholder';
import { QueryStaleNotice } from '../components/dashboard/StaleDataNotice';
import { ApiErrorState } from '../components/DashboardErrorState';
import { ApiError, fetchApiResponse, getErrorStatus, type ApiErrorMessage } from '../lib/api/client';
import { isTransientError } from '../boot/queryClient';
import { useLiveClock } from '../lib/liveClock';
import { useResumableEventStream } from '../lib/resumableEventStream';
import { formatBytes, formatDurationMs, formatRuntimeLabel, formatStatusLabel } from '../utils/formatters';
import {
  recordTemporalTaskEditingClientEvent,
  taskCompareHref,
  taskEditForRerunHref,
} from '../lib/temporalTaskEditing';
import { navigateTo as navigateToDashboardRoute } from '../lib/navigation';
import {
  WORKFLOW_SIDEBAR_ANIMATED_RESTART_MS,
  WORKFLOW_SIDEBAR_ROUTE_ICON_ANIMATION_MS,
} from '../components/workflows/WorkflowWorkspaceSidebar';
import { WorkflowActionsMenu } from '../components/WorkflowActionsMenu';
import { IssueLifecyclePanel, issueLifecycleEvidenceFromExecution } from '../components/IssueLifecyclePanel';
import { IssueSearchExplanation, IssueSearchExplanationSchema } from '../components/workflows/IssueSearchExplanation';
import {
  buildWorkflowActionMenuItems,
  selectPrimaryWorkflowActions,
  describeWorkflowActionDisabledReason,
  ExecutionActionsSchema,
  isRemediationEligibleTarget,
  requestRetryFromStep,
  type WorkflowActionMenuItem,
} from '../lib/workflowActions';
import {
  buildRemediationCreateDraft,
  remediationCreateDraftHref,
  storeRemediationCreateDraft,
} from '../lib/remediationCreateDraft';
import {
  projectChatSessionBlocks,
  type ChatBlock as ProjectedChatBlock,
  type OptimisticUserMessage,
  type RunObservabilityEventRow,
} from '../lib/chatSession';
import {
  type WorkflowDetailSubroute,
  SESSION_DIAGNOSTICS_ANCHOR,
  decodeWorkflowIdFromPath,
  workflowDetailQueryKey,
  workflowDetailSubrouteFromPath,
  workflowDetailSubrouteHref,
} from '../lib/workflowDetailRoutes';
import {
  governanceReportExplanation,
  governanceReportHref,
  normalizeGovernanceReportStatus,
} from '../lib/governanceReport';
import { WorkflowNativeChatRoute } from '../features/workflow-native-chat';
import { SavedResultsSection } from './saved-results-section';

export {
  WORKFLOW_SIDEBAR_ANIMATED_RESTART_MS,
  WORKFLOW_SIDEBAR_ROUTE_ICON_ANIMATION_MS,
};

type DashboardConfig = {
  pollIntervalsMs?: { list?: number; detail?: number; events?: number };
  features?: {
    temporalDashboard?: {
      actionsEnabled?: boolean;
      temporalWorkflowEditing?: boolean;
      temporalTaskEditing?: boolean;
      debugFieldsEnabled?: boolean;
    };
    logStreamingEnabled?: boolean;
  };
  sources?: {
    temporal?: Record<string, string>;
    agentRuns?: Record<string, string>;
  };
};

const GITHUB_PULL_REQUEST_PATH_PATTERN = /^\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/pull\/\d+$/i;
const SESSION_PROJECTION_POLL_MS = 5000;
const SESSION_CAPABILITY_POLL_MS = 5000;
function isCodexManagedRuntime(runtimeId: string | null | undefined): boolean {
  const normalized = String(runtimeId || '').trim().toLowerCase();
  return normalized === 'codex' || normalized === 'codex_cli';
}

type SegmentedNavItem<T extends string> = {
  value: T;
  label: string;
  href: string;
  badge?: ReactNode;
};
type WorkflowDialogKind = 'rename';

function useWorkflowDetailSubroute(
  pathname: string,
): [WorkflowDetailSubroute, (next: WorkflowDetailSubroute, href: string) => void] {
  const [subroute, setSubroute] = useState(() => workflowDetailSubrouteFromPath(pathname));

  useEffect(() => {
    setSubroute(workflowDetailSubrouteFromPath(pathname));
  }, [pathname]);

  useEffect(() => {
    const onPopState = () => {
      setSubroute(workflowDetailSubrouteFromPath(window.location.pathname));
    };
    window.addEventListener('popstate', onPopState);
    return () => window.removeEventListener('popstate', onPopState);
  }, []);

  const navigate = (next: WorkflowDetailSubroute, href: string) => {
    if (next === subroute && href === `${window.location.pathname}${window.location.search}`) {
      return;
    }
    window.history.pushState({}, '', href);
    setSubroute(next);
  };

  return [subroute, navigate];
}

function detailObjectValue(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function firstDetailObjectValue(...values: unknown[]): Record<string, unknown> {
  for (const value of values) {
    const normalized = detailObjectValue(value);
    if (Object.keys(normalized).length > 0) {
      return normalized;
    }
  }
  return {};
}

function workflowActionResultHref(result: unknown, fallbackHref: string): string {
  const resultObject = detailObjectValue(result);
  const execution = detailObjectValue(resultObject.execution);
  const redirectPath =
    typeof execution.redirectPath === 'string' ? execution.redirectPath.trim() : '';
  if (redirectPath) return redirectPath;

  const resultWorkflowId =
    typeof execution.workflowId === 'string' ? execution.workflowId.trim() : '';
  if (resultWorkflowId) {
    const params = new URLSearchParams(typeof window !== 'undefined' ? window.location.search : '');
    if (!params.has('source')) {
      params.set('source', 'temporal');
    }
    const query = params.toString();
    return `/workflows/${encodeURIComponent(resultWorkflowId)}${query ? `?${query}` : ''}`;
  }

  return fallbackHref;
}

function detailStringValue(...values: unknown[]): string {
  for (const value of values) {
    const normalized = String(value ?? '').trim();
    if (normalized) {
      return normalized;
    }
  }
  return '';
}

const PUBLISH_MODE_LABELS: Record<string, string> = {
  auto: 'Auto',
  pr_with_merge_automation: 'PR with Merge Automation',
  pr: 'PR',
  branch: 'Branch',
  none: 'None',
};

function formatPublishModeLabel(value: string | null | undefined): string {
  const normalized = String(value || '').trim().toLowerCase();
  return PUBLISH_MODE_LABELS[normalized] ?? String(value || '').trim();
}

function runtimeCommandFromExecution(execution: unknown): Record<string, unknown> {
  const detail = detailObjectValue(execution);
  const direct = firstDetailObjectValue(detail.runtimeCommand, detail.runtime_command);
  if (Object.keys(direct).length > 0) {
    return direct;
  }
  const inputParameters = firstDetailObjectValue(
    detail.inputParameters,
    detail.input_parameters,
  );
  const task = detailObjectValue(inputParameters.task);
  const taskCommand = firstDetailObjectValue(task.runtimeCommand, task.runtime_command);
  if (Object.keys(taskCommand).length > 0) {
    return taskCommand;
  }
  const objective = detailObjectValue(inputParameters.objective);
  const objectiveCommand = firstDetailObjectValue(
    objective.runtimeCommand,
    objective.runtime_command,
  );
  if (Object.keys(objectiveCommand).length > 0) {
    return objectiveCommand;
  }
  return {};
}

function RuntimeCommandDetail({
  command,
}: {
  command: Record<string, unknown>;
}) {
  const hasCommand = Object.keys(command).length > 0;
  const commandName = detailStringValue(command.rawCommand)
    || (detailStringValue(command.command) ? `/${detailStringValue(command.command)}` : '');
  const runtime = detailStringValue(command.targetRuntime, command.runtimeId, command.runtime);
  const renderMode = detailStringValue(command.renderMode, command.render_mode);
  const status = detailStringValue(
    command.status,
    command.detectionStatus,
    command.hintStatus,
    command.recognitionMode,
  );
  const hintCatalogVersion = detailStringValue(command.hintCatalogVersion);

  return (
    <div className="td-summary-block">
      <h4>Runtime Command</h4>
      {hasCommand ? (
        <dl className="td-facts-grid">
          {commandName ? <Fact label="Command"><code>{commandName}</code></Fact> : null}
          {recordedHarnessLabel(runtime) ? (
            <Fact label="Harness">{recordedHarnessLabel(runtime)}</Fact>
          ) : runtime ? (
            <Fact label="Backend">{recordedBackendLabel(runtime)}</Fact>
          ) : null}
          {renderMode ? <Fact label="Render Mode">{formatStatusLabel(renderMode)}</Fact> : null}
          {status ? <Fact label="Status">{formatStatusLabel(status)}</Fact> : null}
          {hintCatalogVersion ? <Fact label="Hint Catalog Version">{hintCatalogVersion}</Fact> : null}
        </dl>
      ) : (
        <p className="small">Historical runtime command metadata is not available.</p>
      )}
    </div>
  );
}

const RESOURCE_EVIDENCE_MAX_POLL_MS = 60_000;

type ResourceEvidenceQuery = {
  queryHash?: string;
  state: {
    data?: unknown;
    status: string;
    dataUpdatedAt: number;
    errorUpdatedAt: number;
  };
};

/**
 * Refetch policy for bridge resource evidence. A running workflow polls at the
 * base rate and a terminal one stops once evidence is complete. Failing
 * requests, and evidence still pending after the workflow ended, keep polling
 * so late evidence is still collected, but back off per consecutive result:
 * 5s, 10s, 20s, 40s, then every 60s. The panel outlives a bridge session when
 * the workspace navigates, so a different query starts a fresh streak.
 */
export function createResourceEvidencePoller() {
  let stuckStreak = 0;
  let lastSettledAt = -1;
  let lastQueryHash: string | undefined;
  return (query: ResourceEvidenceQuery, isTerminal: boolean): number | false => {
    const { state } = query;
    if (query.queryHash !== lastQueryHash) {
      lastQueryHash = query.queryHash;
      stuckStreak = 0;
      lastSettledAt = -1;
    }
    const completeness = (state.data as { completeness?: string } | null | undefined)?.completeness;
    const stuck = state.status === 'error' || (isTerminal && (!completeness || completeness === 'pending'));
    const settledAt = Math.max(state.dataUpdatedAt, state.errorUpdatedAt);
    // Count each settled fetch once; the callback also runs between fetches.
    if (settledAt > 0 && settledAt !== lastSettledAt) {
      lastSettledAt = settledAt;
      stuckStreak = stuck ? stuckStreak + 1 : 0;
    }
    if (!stuck) {
      return isTerminal ? false : SESSION_PROJECTION_POLL_MS;
    }
    return Math.min(
      SESSION_PROJECTION_POLL_MS * 2 ** Math.max(0, stuckStreak - 1),
      RESOURCE_EVIDENCE_MAX_POLL_MS,
    );
  };
}

export function getSessionProjectionRefetchInterval(
  isTerminal: boolean,
  hasProjection: boolean,
  hasError: boolean,
): number | false {
  if (isTerminal || hasProjection || hasError) {
    return false;
  }
  return SESSION_PROJECTION_POLL_MS;
}

export function getSessionCapabilityRefetchInterval(
  isTerminal: boolean,
  hasCapabilities: boolean,
  hasError: boolean,
): number | false {
  if (isTerminal || hasCapabilities || hasError) {
    return false;
  }
  return SESSION_CAPABILITY_POLL_MS;
}

function normalizeGitHubPullRequestUrl(value: string | null | undefined): string | null {
  if (!value) {
    return null;
  }

  try {
    const parsed = new URL(value);
    if (parsed.protocol !== 'https:' || parsed.hostname.toLowerCase() !== 'github.com') {
      return null;
    }

    const normalizedPath = parsed.pathname.replace(/\/+$/, '');
    if (!GITHUB_PULL_REQUEST_PATH_PATTERN.test(normalizedPath)) {
      return null;
    }

    return `https://github.com${normalizedPath}`;
  } catch {
    return null;
  }
}

const DependencyOutcomeSchema = z
  .object({
    workflowId: z.string(),
    terminalState: z.string().nullable().optional(),
    closeStatus: z.string().nullable().optional(),
    resolvedAt: z.string().nullable().optional(),
    failureCategory: z.string().nullable().optional(),
    message: z.string().nullable().optional(),
    resolution: z.string().nullable().optional(),
    failureCount: z.number().nullable().optional(),
    lastFailedAt: z.string().nullable().optional(),
  })
  .passthrough();

const DependencySummarySchema = z
  .object({
    workflowId: z.string(),
    title: z.string().nullable().optional(),
    summary: z.string().nullable().optional(),
    state: z.string().nullable().optional(),
    closeStatus: z.string().nullable().optional(),
    workflowType: z.string().nullable().optional(),
  })
  .passthrough();

const SkillRuntimeSchema = z
  .object({
    resolvedSkillsetRef: z.string().nullable().optional(),
    selectedSkills: z.array(z.string()).optional().default([]),
    selectedEvidence: z
      .array(
        z
          .object({
            name: z.string(),
            sourceKind: z.string().nullable().optional(),
            sourcePath: z.string().nullable().optional(),
            contentRef: z.string().nullable().optional(),
            contentDigest: z.string().nullable().optional(),
          })
          .passthrough(),
      )
      .optional()
      .default([]),
    sourceProvenance: z
      .array(
        z
          .object({
            name: z.string(),
            sourceKind: z.string().nullable().optional(),
            sourcePath: z.string().nullable().optional(),
          })
          .passthrough(),
      )
      .optional()
      .default([]),
    materializationMode: z.string().nullable().optional(),
    visiblePath: z.string().nullable().optional(),
    backingPath: z.string().nullable().optional(),
    readOnly: z.boolean().nullable().optional(),
    manifestRef: z.string().nullable().optional(),
    promptIndexRef: z.string().nullable().optional(),
    activationSummaryRef: z.string().nullable().optional(),
    diagnostics: z
      .object({
        path: z.string().nullable().optional(),
        objectKind: z.string().nullable().optional(),
        attemptedAction: z.string().nullable().optional(),
        remediation: z.string().nullable().optional(),
        cause: z.string().nullable().optional(),
      })
      .passthrough()
      .nullable()
      .optional(),
    lifecycleIntent: z
      .object({
        source: z.string(),
        selectors: z.array(z.string()).optional().default([]),
        resolvedSkillsetRef: z.string().nullable().optional(),
        resolutionMode: z.string(),
        explanation: z.string(),
      })
      .passthrough()
      .nullable()
      .optional(),
  })
  .passthrough();

const MergeAutomationSchema = z
  .object({
    enabled: z.boolean().optional(),
    workflowId: z.string().nullable().optional(),
    childWorkflowId: z.string().nullable().optional(),
    status: z.string().nullable().optional(),
    finishMode: z.string().nullable().optional(),
    prNumber: z.union([z.number(), z.string()]).nullable().optional(),
    prUrl: z.string().nullable().optional(),
    latestHeadSha: z.string().nullable().optional(),
    cycles: z.union([z.number(), z.string()]).nullable().optional(),
    resolverChildWorkflowIds: z.array(z.string()).default([]).optional(),
    reviewLoop: z
      .object({
        activeRequest: z.record(z.string(), z.unknown()).nullable().optional(),
      })
      .passthrough()
      .nullable()
      .optional(),
    resolverChildren: z
      .array(
        z
          .object({
            workflowId: z.string(),
            agentRunId: z.string().nullable().optional(),
            status: z.string().nullable().optional(),
            detailHref: z.string().nullable().optional(),
          })
          .passthrough(),
      )
      .default([])
      .optional(),
    blockers: z
      .array(
        z
          .object({
            kind: z.string().nullable().optional(),
            summary: z.string().nullable().optional(),
            source: z.string().nullable().optional(),
            retryable: z.boolean().nullable().optional(),
          })
          .passthrough(),
      )
      .default([])
      .optional(),
    artifactRefs: z
      .object({
        summary: z.string().nullable().optional(),
        gateSnapshots: z.array(z.string()).default([]).optional(),
        resolverAttempts: z.array(z.string()).default([]).optional(),
      })
      .passthrough()
      .nullable()
      .optional(),
  })
  .passthrough();

const TargetDiagnosticsSchema = z
  .object({
    targets: z
      .array(
        z
          .object({
            targetKind: z.enum(['objective', 'step']),
            stepId: z.string().nullable().optional(),
            label: z.string(),
            attachments: z
              .array(
                z
                  .object({
                    artifactRef: z.string().nullable().optional(),
                    filename: z.string().nullable().optional(),
                    contentType: z.string().nullable().optional(),
                    sizeBytes: z.number().nullable().optional(),
                    previewAvailable: z.boolean().optional(),
                  })
                  .passthrough(),
              )
              .default([]),
            refs: z
              .array(
                z
                  .object({
                    refKind: z.string(),
                    artifactRef: z.string().nullable().optional(),
                    path: z.string().nullable().optional(),
                  })
                  .passthrough(),
              )
              .default([]),
            failures: z
              .array(
                z
                  .object({
                    phase: z.enum([
                      'upload',
                      'validation',
                      'materialization',
                      'context_generation',
                      'degraded',
                    ]),
                    message: z.string(),
                    evidenceRef: z.string().nullable().optional(),
                  })
                  .passthrough(),
              )
              .default([]),
          })
          .passthrough(),
      )
      .default([]),
    degradedReason: z.string().nullable().optional(),
  })
  .passthrough();

const EvidenceRefStatusSchema = z
  .object({
    category: z.string(),
    status: z.string(),
    artifactRef: z.string().nullable().optional(),
    boundary: z.string().nullable().optional(),
    reasonCode: z.string().nullable().optional(),
    label: z.string().nullable().optional(),
    summary: z.string().nullable().optional(),
  })
  .passthrough();

const RecoveryEligibilitySchema = z
  .object({
    eligible: z.boolean(),
    requestedAction: z.enum(['continue_same_session', 'resume_from_workspace_checkpoint', 'full_retry', 'fix_environment', 'manual_intervention']).optional(),
    defaultAction: z.enum(['continue_same_session', 'resume_from_workspace_checkpoint', 'full_retry', 'fix_environment', 'manual_intervention', 'resume_from_checkpoint', 'environment_fix', 'none']),
    disabledReasonCode: z.string().nullable().optional(),
    checkpointBoundary: z.string().nullable().optional(),
    requiredBoundary: z.string().nullable().optional(),
    checkpointRef: z.string().nullable().optional(),
    checkpointKind: z.string().nullable().optional(),
    targetRuntimeId: z.string().nullable().optional(),
    restoreActivity: z.string().nullable().optional(),
    sourceWorkflowId: z.string().nullable().optional(),
    sourceRunId: z.string().nullable().optional(),
    runtimeId: z.string().nullable().optional(),
    deploymentGeneration: z.string().nullable().optional(),
    capabilitySetVersion: z.string().nullable().optional(),
    capabilityDigest: z.string().nullable().optional(),
    promotionState: z.string().nullable().optional(),
    liveSessionId: z.string().nullable().optional(),
    supportsSameSessionContinuation: z.boolean().nullable().optional(),
    sessionRecoverable: z.boolean().nullable().optional(),
    workspaceRecoverable: z.boolean().nullable().optional(),
    branchCreationAvailable: z.boolean().nullable().optional(),
    liveReattachReason: z.string().nullable().optional(),
    workspaceRestoreReason: z.string().nullable().optional(),
    branchCreationReason: z.string().nullable().optional(),
    requiredProfileRef: z.string().nullable().optional(),
    requiredPolicyRef: z.string().nullable().optional(),
    capacityBlocked: z.boolean().nullable().optional(),
    readinessBlocked: z.boolean().nullable().optional(),
    checkpointDigests: z.record(z.string(), z.string()).default({}),
    checkpointValidationStatus: z.string().nullable().optional(),
    authoritativeWorkspaceCheckpointKind: z.string().nullable().optional(),
    partialRecoveryReason: z.string().nullable().optional(),
    operatorGuidance: z.enum(['continue_same_session', 'resume_from_workspace_checkpoint', 'full_retry', 'fix_environment', 'manual_intervention', 'resume', 'needs_human']),
    evidence: z.array(EvidenceRefStatusSchema).default([]),
  })
  .passthrough();

const StepTimingSchema = z
  .object({
    startedAt: z.string().nullable().optional(),
    endedAt: z.string().nullable().optional(),
    durationMs: z.number().nullable().optional(),
    elapsedMs: z.number().nullable().optional(),
    serverNow: z.string().nullable().optional(),
    precision: z.enum(['exact', 'live', 'fallback', 'unavailable']).default('unavailable'),
  })
  .passthrough();

// MM-831: bounded Step Execution evidence projection consumed by the expanded
// Step Execution history surface. These mirror the API camelCase ref-only
// projection models; raw artifact bodies are never inlined.
const GateSummaryStatusSchema = z
  .object({
    verdict: z.string().nullable().optional(),
    summary: z.string().nullable().optional(),
    artifactRef: z.string().nullable().optional(),
  })
  .passthrough();

const SideEffectSummarySchema = z
  .object({
    status: z.string().optional(),
    artifactRefs: z.record(z.string(), z.string()).default({}),
    summary: z.string().nullable().optional(),
  })
  .passthrough();

const EnvironmentDiagnosticReferenceSchema = z
  .object({
    kind: z.string(),
    status: z.string(),
    diagnosticsRef: z.string().nullable().optional(),
    reasonCode: z.string(),
    summary: z.string(),
  })
  .passthrough();

const StepEvidenceSummarySchema = z
  .object({
    logicalStepId: z.string(),
    executionOrdinal: z.number().nullable().optional(),
    checkpointRefsByBoundary: z.record(z.string(), EvidenceRefStatusSchema).default({}),
    contextBundleRef: EvidenceRefStatusSchema.nullable().optional(),
    retrievalManifestRef: EvidenceRefStatusSchema.nullable().optional(),
    memoryManifestRef: EvidenceRefStatusSchema.nullable().optional(),
    gateSummary: GateSummaryStatusSchema.nullable().optional(),
    terminalDisposition: z.string().nullable().optional(),
    sideEffectSummary: SideEffectSummarySchema.nullable().optional(),
    diagnosticRefs: z.array(EnvironmentDiagnosticReferenceSchema).default([]),
  })
  .passthrough();

const StepExecutionProjectionSchema = z
  .object({
    manifestArtifactRef: z.string(),
    stepExecutionId: z.string(),
    workflowId: z.string(),
    runId: z.string(),
    logicalStepId: z.string(),
    executionOrdinal: z.number(),
    reason: z.string(),
    status: z.string(),
    terminalDisposition: z.string().nullable().optional(),
    startedAt: z.string().nullable().optional(),
    updatedAt: z.string().nullable().optional(),
    timing: StepTimingSchema.nullable().optional(),
    summary: z.string().nullable().optional(),
    runtimeChildRefs: z.record(z.string(), z.unknown()).default({}),
    workspacePolicy: z.string().nullable().optional(),
    gitDisposition: z.string().nullable().optional(),
    qualityGateVerdict: z.string().nullable().optional(),
    manifestRefs: z.record(z.string(), z.unknown()).default({}),
    outputRefs: z.record(z.string(), z.unknown()).default({}),
    stepEvidence: StepEvidenceSummarySchema.nullable().optional(),
    recoveryEligibility: RecoveryEligibilitySchema.nullable().optional(),
  })
  .passthrough();

const StepExecutionListSchema = z
  .object({
    workflowId: z.string(),
    runId: z.string(),
    runScope: z.string().default('latest'),
    logicalStepId: z.string().default(''),
    stepExecutions: z.array(StepExecutionProjectionSchema).default([]),
  })
  .passthrough();

const ModelTierResolutionSchema = z
  .object({
    providerProfileId: z.string().nullable(),
    requestedModelTier: z.number().int().positive().nullable(),
    effectiveModelTier: z.number().int().positive(),
    tierLabel: z.string().nullable(),
    fallbackReason: z.string().nullable(),
    resolvedModel: z.string().nullable(),
    resolvedEffort: z.string().nullable(),
    modelSource: z.string(),
    effortSource: z.string(),
    effortApplicationStatus: z.string(),
    previewMismatch: z.boolean(),
  })
  .passthrough();

const AgentResultProjectionSchema = z.object({
  executionState: z.string().optional(),
  objectiveOutcome: z.string().optional(),
  publicationState: z.string().optional(),
  outputAvailability: z.string().optional(),
  retryDisposition: z.string().optional(),
  diagnosticsRef: z.string().nullable().optional(),
  secondaryErrors: z.array(z.object({ code: z.string() })).optional(),
});

function agentResultFactLabel(value?: string): string {
  return formatStatusLabel(value, 'Unknown').replace(/^./, (first) => first.toUpperCase());
}

const ExecutionDetailSchema = z
  .object({
    taskId: z.string().optional(),
    workflowId: z.string().optional(),
    namespace: z.string(),
    temporalRunId: z.string().optional(),
    runId: z.string().optional(),
    source: z.string(),
    workflowType: z.string().optional(),
    entry: z.string().optional(),
    title: z.string(),
    summary: z.string(),
    taskInstructions: z.string().nullable().optional(),
    status: z.string(),
    completionDisposition: z.string().nullable().optional(),
    objectiveOutcome: z.enum(WORKFLOW_OBJECTIVE_OUTCOMES).nullable().optional().catch(undefined),
    agentResult: AgentResultProjectionSchema.nullable().optional(),
    state: z.string(),
    rawState: z.string().optional(),
    temporalStatus: z.string().optional(),
    closeStatus: z.string().nullable().optional(),
    waitingReason: z.string().nullable().optional(),
    dependsOn: z.array(z.string()).default([]),
    hasDependencies: z.boolean().optional(),
    dependencyWaitOccurred: z.boolean().optional(),
    dependencyWaitDurationMs: z.number().nullable().optional(),
    dependencyResolution: z.string().nullable().optional(),
    failedDependencyId: z.string().nullable().optional(),
    blockedOnDependencies: z.boolean().optional(),
    dependencyOutcomes: z.array(DependencyOutcomeSchema).default([]),
    prerequisites: z.array(DependencySummarySchema).default([]),
    dependents: z.array(DependencySummarySchema).default([]),
    attentionRequired: z.boolean().optional(),
    targetRuntime: z.string().nullable().optional(),
    targetSkill: z.string().nullable().optional(),
    model: z.string().nullable().optional(),
    requestedModel: z.string().nullable().optional(),
    resolvedModel: z.string().nullable().optional(),
    modelSource: z.string().nullable().optional(),
    profileId: z.string().nullable().optional(),
    inputParameters: z.record(z.string(), z.unknown()).default({}),
    omnigentExecutionPlan: z
      .object({
        planRef: z.string(),
        planDigest: z.string(),
        planArtifactRef: z.string(),
      })
      .passthrough()
      .nullable()
      .optional(),
    // Frozen runtime-provider rollout authority (MoonLadderStudios/MoonMind#3833).
    // Workflow Detail shows the truthful selected path, not a friendly guess.
    omnigentRuntimeProviderTarget: z
      .object({
        targetId: z.string(),
        pathClass: z.string(),
        state: z.string(),
        policyVersion: z.string(),
        policyGeneration: z.number().nullable().optional(),
        ruleGeneration: z.number().nullable().optional(),
        combinationKey: z.string().nullable().optional(),
        reasonCode: z.string().nullable().optional(),
      })
      .passthrough()
      .nullable()
      .optional(),
    omnigentRuntimeBinding: z
      .object({
        runtimeBindingRef: z.string(),
        revision: z.number().nullable().optional(),
        fencingGeneration: z.number().nullable().optional(),
        state: z.string().nullable().optional(),
      })
      .passthrough()
      .nullable()
      .optional(),
    agentProfile: z.object({
      profileId: z.string(),
      version: z.number().int().positive().optional(),
      providerProfileRef: z.string().optional(),
    }).nullable().optional(),
    agentRequired: z.boolean().nullable().optional(),
    providerId: z.string().nullable().optional(),
    providerLabel: z.string().nullable().optional(),
    effort: z.string().nullable().optional(),
    priority: z.number().nullable().optional(),
    startingBranch: z.string().nullable().optional(),
    targetBranch: z.string().nullable().optional(),
    outputBranch: z
      .object({
        name: z.string(),
        url: z.string().nullable().optional(),
        headSha: z.string().nullable().optional(),
        baseBranch: z.string().nullable().optional(),
        intent: z.enum(['normal', 'terminal_checkpoint']),
        status: z.string(),
        evidenceRef: z.string().nullable().optional(),
      })
      .nullable()
      .optional(),
    repository: z.string().nullable().optional(),
    prUrl: z.string().nullable().optional(),
    resolvedSkillsetRef: z.string().nullable().optional(),
    taskSkills: z.array(z.string()).nullable().optional(),
    skillRuntime: SkillRuntimeSchema.nullable().optional(),
    publishMode: z.string().nullable().optional(),
    mergeAutomation: MergeAutomationSchema.nullable().optional(),
    summaryArtifactRef: z.string().nullable().optional(),
    summary_artifact_ref: z.string().nullable().optional(),
    scheduledFor: z.string().nullable().optional(),
    createdAt: z.string(),
    startedAt: z.string().nullable().optional(),
    updatedAt: z.string().optional(),
    closedAt: z.string().nullable().optional(),
    agentRunId: z.string().nullable().optional(),
    agent_run_id: z.string().nullable().optional(),
    bridgeSessionId: z.string().nullable().optional(),
    bridge_session_id: z.string().nullable().optional(),
    omnigentBridgeSessionId: z.string().nullable().optional(),
    omnigent_bridge_session_id: z.string().nullable().optional(),
    idempotencyKey: z.string().nullable().optional(),
    idempotency_key: z.string().nullable().optional(),
    stepsHref: z.string().nullable().optional(),
    debugFields: z
      .object({
        workflowId: z.string().optional(),
        temporalRunId: z.string().optional(),
        namespace: z.string().optional(),
        temporalStatus: z.string().optional(),
        rawState: z.string().optional(),
        closeStatus: z.string().nullable().optional(),
        waitingReason: z.string().nullable().optional(),
        attentionRequired: z.boolean().optional(),
      })
      .passthrough()
      .nullable()
      .optional(),
    actions: ExecutionActionsSchema.optional(),
    finishSummary: z.unknown().nullable().optional(),
    retryFromStep: z
      .object({
        available: z.boolean().optional(),
        failedStepId: z.string().nullable().optional(),
        sourceRunId: z.string().nullable().optional(),
        disabledReason: z.string().nullable().optional(),
      })
      .passthrough()
      .nullable()
      .optional(),
    relatedRuns: z
      .array(
        z
          .object({
            workflowId: z.string(),
            runId: z.string().nullable().optional(),
            relationship: z.string(),
            status: z.string().nullable().optional(),
            targetRuntime: z.string().nullable().optional(),
            model: z.string().nullable().optional(),
            requestedModel: z.string().nullable().optional(),
            resolvedModel: z.string().nullable().optional(),
            effort: z.string().nullable().optional(),
            href: z.string(),
          })
          .passthrough(),
      )
      .default([])
      .optional(),
    recurrence: z
      .object({
        definitionId: z.string(),
        href: z.string(),
      })
      .passthrough()
      .nullable()
      .optional(),
    targetDiagnostics: TargetDiagnosticsSchema.nullable().optional(),
    interventionAudit: z
      .array(
        z
          .object({
            action: z.string(),
            transport: z.string(),
            summary: z.string(),
            detail: z.string().nullable().optional(),
            createdAt: z.string(),
          })
          .passthrough(),
      )
      .default([]),
  })
  .passthrough();

type ExecutionDetail = z.infer<typeof ExecutionDetailSchema>;

const RemediationApprovalStateSchema = z
  .object({
    requestId: z.string().nullable().optional(),
    actionKind: z.string().nullable().optional(),
    riskTier: z.string().nullable().optional(),
    preconditions: z.string().nullable().optional(),
    blastRadius: z.string().nullable().optional(),
    decision: z.string().default('not_required'),
    decisionActor: z.string().nullable().optional(),
    decisionAt: z.string().nullable().optional(),
    canDecide: z.boolean().default(false),
    auditRef: z.string().nullable().optional(),
    approvalRef: z.string().nullable().optional(),
    requestingActor: z.string().nullable().optional(),
    requestedAt: z.string().nullable().optional(),
    expiresAt: z.string().nullable().optional(),
    rationale: z.string().nullable().optional(),
    status: z.string().nullable().optional(),
    decidedAt: z.string().nullable().optional(),
    consumedAt: z.string().nullable().optional(),
    consumedByActionId: z.string().nullable().optional(),
    expectedTargetState: z.string().nullable().optional(),
    checkpointRef: z.string().nullable().optional(),
    stepExecutionId: z.string().nullable().optional(),
    bridgeSessionId: z.string().nullable().optional(),
    omnigentSessionId: z.string().nullable().optional(),
    hostRef: z.string().nullable().optional(),
    hostLeaseRef: z.string().nullable().optional(),
    providerProfileLeaseRef: z.string().nullable().optional(),
    credentialGeneration: z.number().int().nullable().optional(),
    policyRef: z.string().nullable().optional(),
    policyDigest: z.string().nullable().optional(),
    policySnapshotRef: z.string().nullable().optional(),
    securityProfileRef: z.string().nullable().optional(),
    artifactRefs: z.record(z.string(), z.string()).nullable().optional(),
  })
  .passthrough();

const RemediationLiveObservationSchema = z
  .object({
    status: z.string().nullable().optional(),
    label: z.string().nullable().optional(),
    sequenceCursor: z.string().nullable().optional(),
    reconnectState: z.string().nullable().optional(),
    epoch: z.string().nullable().optional(),
    fallbackReason: z.string().nullable().optional(),
  })
  .passthrough();

const RemediationLockOutcomeSchema = z
  .object({
    state: z.string().nullable().optional(),
    holder: z.string().nullable().optional(),
    releasedAt: z.string().nullable().optional(),
  })
  .passthrough();

const RemediationActionCapabilitySchema = z
  .object({
    actionKind: z.string(),
    requestable: z.boolean(),
    dryRunSupported: z.boolean(),
    executionBackendReady: z.boolean(),
    approvalBackendReady: z.boolean(),
    verificationBackendReady: z.boolean(),
    supportedTargetRuntimes: z.array(z.string()),
    supportedHostModes: z.array(z.string()),
    requiredEvidenceClasses: z.array(z.string()),
    blockedReasons: z.array(z.string()),
    targetSelectorRequired: z.boolean().optional().default(false),
    targetSelectorOptions: z.array(z.string()).optional().default([]),
  })
  .passthrough();

const RemediationLifecycleArtifactSchema = z
  .object({
    artifactRef: z.string(),
    artifactType: z.string(),
    status: z.string(),
    label: z.string().nullable().optional(),
    createdAt: z.string().nullable().optional(),
    expiresAt: z.string().nullable().optional(),
    freshness: z.string(),
    bounded: z.boolean().default(true),
    metadata: z.record(z.string(), z.unknown()).default({}),
  })
  .passthrough();

const RemediationOperatorControlsSchema = z
  .object({
    canCancel: z.boolean().default(false),
    canForceCancel: z.boolean().default(false),
    canTakeOver: z.boolean().default(false),
    canResume: z.boolean().default(false),
    paused: z.boolean().default(false),
    disabledReasons: z.record(z.string(), z.string()).default({}),
  })
  .passthrough();

const RemediationLinkSchema = z
  .object({
    remediationWorkflowId: z.string(),
    remediationRunId: z.string(),
    targetWorkflowId: z.string(),
    targetRunId: z.string(),
    mode: z.string(),
    authorityMode: z.string(),
    status: z.string(),
    activeLockScope: z.string().nullable().optional(),
    activeLockHolder: z.string().nullable().optional(),
    latestActionSummary: z.string().nullable().optional(),
    deliveryStatus: z.string().nullable().optional(),
    verificationOutcome: z.string().nullable().optional(),
    resolution: z.string().nullable().optional(),
    contextArtifactRef: z.string().nullable().optional(),
    securityEvidence: SecurityEvidenceSchema.nullable().optional(),
    selectedSteps: z.array(z.string()).nullable().optional(),
    currentTargetState: z.string().nullable().optional(),
    allowedActions: z.array(z.string()).nullable().optional(),
    actionCapabilities: z.array(RemediationActionCapabilitySchema).optional().default([]),
    evidenceDegraded: z.boolean().nullable().optional(),
    unavailableEvidenceClasses: z.array(z.string()).nullable().optional(),
    liveObservation: RemediationLiveObservationSchema.nullable().optional(),
    lockOutcome: RemediationLockOutcomeSchema.nullable().optional(),
    approvalState: RemediationApprovalStateSchema.nullable().optional(),
    checkpointBranches: z
      .array(
        z
          .object({
            workflowId: z.string(),
            branchId: z.string(),
            branchTurnId: z.string().nullable().optional(),
            logicalStepId: z.string().nullable().optional(),
            branchState: z.string().nullable().optional(),
            workspacePolicy: z.string().nullable().optional(),
            runtimeContextPolicy: z.string().nullable().optional(),
            gitBaseBranch: z.string().nullable().optional(),
            gitWorkBranch: z.string().nullable().optional(),
            currentHeadCommit: z.string().nullable().optional(),
            pullRequestUrl: z.string().nullable().optional(),
            publishStatus: z.string().nullable().optional(),
            promotionEvidence: z.record(z.string(), z.unknown()).nullable().optional(),
            archiveReason: z.string().nullable().optional(),
            promotedAt: z.string().nullable().optional(),
            archivedAt: z.string().nullable().optional(),
            turnState: z.string().nullable().optional(),
            runtimeAgentRunId: z.string().nullable().optional(),
            providerSessionId: z.string().nullable().optional(),
            instructionRef: z.string().nullable().optional(),
            turnStartedAt: z.string().nullable().optional(),
            turnCompletedAt: z.string().nullable().optional(),
            outputArtifacts: z.record(z.string(), z.string()).nullable().optional(),
            comparisonArtifacts: z.record(z.string(), z.string()).nullable().optional(),
            turns: z.array(z.object({
              branchTurnId: z.string(),
              parentTurnId: z.string().nullable().optional(),
              status: z.string(),
              createdStepExecutionId: z.string().nullable().optional(),
              runtimeAgentRunId: z.string().nullable().optional(),
              providerSessionId: z.string().nullable().optional(),
              instructionRef: z.string(),
              instructionDigest: z.string(),
              sourceCheckpointRef: z.string(),
              contextBundleRef: z.string().nullable().optional(),
              stepExecutionManifestRef: z.string().nullable().optional(),
              gitWorkBranch: z.string().nullable().optional(),
              startedAt: z.string().nullable().optional(),
              completedAt: z.string().nullable().optional(),
              createdAt: z.string(),
              updatedAt: z.string(),
              outputArtifacts: z.record(z.string(), z.string()).default({}),
              comparisonArtifacts: z.record(z.string(), z.string()).default({}),
            }).passthrough()).default([]),
            checkpointRef: z.string().nullable().optional(),
            contextArtifactRef: z.string().nullable().optional(),
            loopId: z.string().nullable().optional(),
            rootCheckpointRef: z.string().nullable().optional(),
            rootWorkspaceDigest: z.string().nullable().optional(),
            headCheckpointRef: z.string().nullable().optional(),
            headWorkspaceDigest: z.string().nullable().optional(),
            headStepExecutionId: z.string().nullable().optional(),
            headAttemptOrdinal: z.number().int().nullable().optional(),
            headVersion: z.number().int().nullable().optional(),
            headStatus: z.string().nullable().optional(),
            latestVerificationRef: z.string().nullable().optional(),
            latestVerificationVerdict: z.string().nullable().optional(),
            remainingWorkRef: z.string().nullable().optional(),
            nextActionBaseline: z.object({
              checkpointRef: z.string(),
              workspaceDigest: z.string(),
              headVersion: z.number().int(),
            }).nullable().optional(),
            operation: z.string().nullable().optional(),
            idempotencyKey: z.string().nullable().optional(),
            createdAt: z.string().nullable().optional(),
          })
          .passthrough(),
      )
      .default([]),
    authoredContract: z.record(z.string(), z.unknown()).nullable().optional(),
    selectedStepEvidence: z.array(z.record(z.string(), z.unknown())).nullable().optional(),
    contextGeneratedAt: z.string().nullable().optional(),
    contextEvidenceAvailability: z.array(z.record(z.string(), z.unknown())).nullable().optional(),
    contextBoundedness: z.record(z.string(), z.unknown()).nullable().optional(),
    diagnosisHints: z.array(z.string()).nullable().optional(),
    lifecycleArtifacts: z.array(RemediationLifecycleArtifactSchema).nullable().optional(),
    latestActionRequest: z.record(z.string(), z.unknown()).nullable().optional(),
    latestActionResult: z.record(z.string(), z.unknown()).nullable().optional(),
    lifecycleSummary: z.record(z.string(), z.unknown()).nullable().optional(),
    operatorControls: RemediationOperatorControlsSchema.nullable().optional(),
    createdAt: z.string().nullable().optional(),
    updatedAt: z.string().nullable().optional(),
  })
  .passthrough();

const RemediationLinksSchema = z
  .object({
    direction: z.string().default('inbound'),
    items: z.array(RemediationLinkSchema).default([]),
  })
  .passthrough();

const CheckpointBranchModelSchema = z
  .object({
    branchId: z.string(),
    workflowId: z.string(),
    rootWorkflowId: z.string().nullable().optional(),
    sourceRunId: z.string(),
    logicalStepId: z.string().nullable().optional(),
    sourceExecutionOrdinal: z.number().nullable().optional(),
    sourceCheckpointBoundary: z.string(),
    sourceCheckpointRef: z.string(),
    sourceCheckpointDigest: z.string().nullable().optional(),
    parentBranchId: z.string().nullable().optional(),
    parentTurnId: z.string().nullable().optional(),
    label: z.string(),
    state: z.string(),
    branchKind: z.string().nullable().optional(),
    workspacePolicy: z.string(),
    runtimeContextPolicy: z.string(),
    gitRepository: z.string().nullable().optional(),
    gitBaseBranch: z.string().nullable().optional(),
    gitWorkBranch: z.string().nullable().optional(),
    currentHeadStepExecutionId: z.string().nullable().optional(),
    currentHeadCheckpointRef: z.string().nullable().optional(),
    artifactRefs: z.record(z.string(), z.unknown()).default({}),
    currentHeadCommit: z.string().nullable().optional(),
    pullRequestUrl: z.string().nullable().optional(),
    publishStatus: z.string().nullable().optional(),
    promotedAt: z.string().nullable().optional(),
    archivedAt: z.string().nullable().optional(),
    createdBy: z.string().nullable().optional(),
    createdAt: z.string(),
    updatedAt: z.string(),
  })
  .passthrough();

const CheckpointBranchListSchema = z
  .object({
    items: z.array(CheckpointBranchModelSchema).default([]),
  })
  .passthrough();

const CheckpointBranchTurnModelSchema = z
  .object({
    branchTurnId: z.string(),
    branchId: z.string(),
    parentTurnId: z.string().nullable().optional(),
    instructionRef: z.string(),
    instructionDigest: z.string(),
    sourceCheckpointRef: z.string(),
    sourceCheckpointDigest: z.string().nullable().optional(),
    contextBundleRef: z.string().nullable().optional(),
    stepExecutionManifestRef: z.string().nullable().optional(),
    createdStepExecutionId: z.string().nullable().optional(),
    runtimeAgentRunId: z.string().nullable().optional(),
    providerSessionId: z.string().nullable().optional(),
    idempotencyKey: z.string(),
    status: z.string(),
    diagnostics: z.record(z.string(), z.unknown()).default({}),
    createdAt: z.string(),
    updatedAt: z.string(),
  })
  .passthrough();

const CheckpointBranchTurnListSchema = z
  .object({
    items: z.array(CheckpointBranchTurnModelSchema).default([]),
  })
  .passthrough();

const CheckpointBranchCompareSchema = z
  .object({
    branchId: z.string(),
    againstBranchId: z.string(),
    workflowId: z.string(),
    branchState: z.string(),
    againstState: z.string(),
    branchHeadStepExecutionId: z.string().nullable().optional(),
    againstHeadStepExecutionId: z.string().nullable().optional(),
    summaryRef: z.string(),
    diagnosticsRefs: z.array(z.string()).default([]),
    comparisonRecord: z.record(z.string(), z.unknown()).default({}),
  })
  .passthrough();

const ArtifactSummarySchema = z
  .object({
    artifactId: z.string(),
    contentType: z.string().nullable().optional(),
    sizeBytes: z.number().nullable().optional(),
    status: z.string().optional(),
    downloadUrl: z.string().nullable().optional(),
    defaultReadRef: z
      .object({
        artifactId: z.string(),
      })
      .passthrough()
      .nullable()
      .optional(),
    rawAccessAllowed: z.boolean().nullable().optional(),
    metadata: z.record(z.string(), z.unknown()).default({}),
    links: z
      .array(
        z
          .object({
            linkType: z.string(),
            label: z.string().nullable().optional(),
          })
          .passthrough(),
      )
      .default([]),
  })
  .passthrough();

const ArtifactRefSummarySchema = z
  .object({
    artifact_id: z.string(),
  })
  .passthrough();

const ArtifactSessionProjectionSchema = z.object({
  agent_run_id: z.string(),
  session_id: z.string(),
  session_epoch: z.number(),
  grouped_artifacts: z
    .array(
      z.object({
        group_key: z.string(),
        title: z.string(),
        artifacts: z
          .array(
            z
              .object({
                artifact_id: z.string().optional(),
                artifactId: z.string().optional(),
                status: z.string().optional(),
              })
              .passthrough()
              .transform((artifact) =>
          ArtifactSummarySchema.parse({
            ...artifact,
            artifactId: artifact.artifactId ?? artifact.artifact_id,
          }),
              ),
          )
          .default([]),
      }),
    )
    .default([]),
  latest_summary_ref: ArtifactRefSummarySchema.nullable().optional(),
  latest_checkpoint_ref: ArtifactRefSummarySchema.nullable().optional(),
  latest_control_event_ref: ArtifactRefSummarySchema.nullable().optional(),
  latest_reset_boundary_ref: ArtifactRefSummarySchema.nullable().optional(),
});

const ArtifactSessionControlResponseSchema = z.object({
  action: z.enum(['continue_same_session', 'clear_session', 'interrupt_turn', 'cancel_session']),
  controlRequestId: z.string().default('legacy-control-request'),
  status: z.enum(['accepted', 'rejected', 'completed', 'failed', 'delivery_unknown']).default('completed'),
  stableReasonCode: z.string().nullable().optional(),
  controlEventRef: z.string().nullable().optional(),
  completedAt: z.string().nullable().optional(),
  projection: ArtifactSessionProjectionSchema,
});

const SessionResourceSchema = z
  .object({
    resource_id: z.string().optional(),
    resourceId: z.string().optional(),
    artifact_id: z.string().optional(),
    artifactId: z.string().optional(),
    group_key: z.string().optional(),
    groupKey: z.string().optional(),
    group_title: z.string().optional(),
    groupTitle: z.string().optional(),
    label: z.string().nullable().optional(),
    content_type: z.string().nullable().optional(),
    contentType: z.string().nullable().optional(),
    size_bytes: z.number().nullable().optional(),
    sizeBytes: z.number().nullable().optional(),
    content_url: z.string().optional(),
    contentUrl: z.string().optional(),
    download_url: z.string().optional(),
    downloadUrl: z.string().optional(),
    preview_available: z.boolean().optional(),
    previewAvailable: z.boolean().optional(),
    download_available: z.boolean().optional(),
    downloadAvailable: z.boolean().optional(),
    completeness_status: z.enum(['complete', 'degraded', 'pending']).optional(),
    completenessStatus: z.enum(['complete', 'degraded', 'pending']).optional(),
    unavailable_reason: z.string().nullable().optional(),
    unavailableReason: z.string().nullable().optional(),
    metadata: z.record(z.string(), z.unknown()).default({}),
  })
  .passthrough()
  .transform((resource) => ({
    resourceId: resource.resourceId ?? resource.resource_id ?? resource.artifactId ?? resource.artifact_id ?? '',
    artifactId: resource.artifactId ?? resource.artifact_id ?? '',
    groupKey: resource.groupKey ?? resource.group_key ?? '',
    groupTitle: resource.groupTitle ?? resource.group_title ?? 'Resources',
    label: resource.label ?? null,
    contentType: resource.contentType ?? resource.content_type ?? null,
    sizeBytes: resource.sizeBytes ?? resource.size_bytes ?? null,
    contentUrl: resource.contentUrl ?? resource.content_url ?? null,
    downloadUrl: resource.downloadUrl ?? resource.download_url ?? null,
    previewAvailable: resource.previewAvailable ?? resource.preview_available ?? false,
    downloadAvailable: resource.downloadAvailable ?? resource.download_available ?? true,
    completenessStatus: resource.completenessStatus ?? resource.completeness_status ?? 'complete',
    unavailableReason: resource.unavailableReason ?? resource.unavailable_reason ?? null,
    metadata: resource.metadata ?? {},
  }));

const SessionResourceListSchema = z.object({
  agent_run_id: z.string(),
  session_id: z.string(),
  session_epoch: z.number(),
  resources: z.array(SessionResourceSchema).default([]),
});

type ArtifactSessionControlAction = z.infer<typeof ArtifactSessionControlResponseSchema>['action'];

type ArtifactSessionControlRequest = {
  schemaVersion: 1;
  controlRequestId: string;
  idempotencyKey: string;
  action: ArtifactSessionControlAction;
  expectedSessionEpoch: number;
  expectedTurnId?: string;
  message?: string;
  reason?: string;
};

type ChatSessionMessageEvent = {
  type: 'chat_session.message_submitted';
  clientEventKey: string;
  sessionId: string;
  sessionEpoch: number;
  message: string;
};

type OptimisticChatSessionMessage = ChatSessionMessageEvent & {
  status: 'pending' | 'delivery_unknown' | 'failed';
  error?: string;
};

const InterventionCapabilitiesSchema = z
  .object({
    sendFollowUp: z.boolean().default(false),
    clearSession: z.boolean().default(false),
    interruptTurn: z.boolean().default(false),
    cancelSession: z.boolean().default(false),
    resolveElicitation: z.boolean().default(false),
    harvestResources: z.boolean().default(false),
    terminalCleanup: z.boolean().default(false),
  })
  .default({
    sendFollowUp: false,
    clearSession: false,
    interruptTurn: false,
    cancelSession: false,
    resolveElicitation: false,
    harvestResources: false,
    terminalCleanup: false,
  });

const SessionSnapshotSchema = z
  .object({
    sessionId: z.string(),
    sessionEpoch: z.number(),
    containerId: z.string(),
    threadId: z.string(),
    activeTurnId: z.string().nullable().optional(),
    status: z.string().optional(),
    latestSummaryRef: z.string().nullable().optional(),
    latestCheckpointRef: z.string().nullable().optional(),
    latestControlEventRef: z.string().nullable().optional(),
    latestResetBoundaryRef: z.string().nullable().optional(),
  })
  .passthrough();

const ObservabilitySummarySchema = z.object({
  supportsLiveStreaming: z.boolean().default(false),
  liveStreamStatus: z.string().default('unavailable'),
  status: z.string().default(''),
  sessionSnapshot: SessionSnapshotSchema.nullable().optional(),
  interventionCapabilities: InterventionCapabilitiesSchema,
});

const RawObservabilityEventSchema = z
  .object({
    sequence: z.number(),
    timestamp: z.string(),
    stream: z.enum(['stdout', 'stderr', 'system', 'session']),
    text: z.string(),
    offset: z.number().nullable().optional(),
    kind: z.string().nullable().optional(),
    sessionId: z.string().nullable().optional(),
    session_id: z.string().nullable().optional(),
    sessionEpoch: z.number().nullable().optional(),
    session_epoch: z.number().nullable().optional(),
    containerId: z.string().nullable().optional(),
    container_id: z.string().nullable().optional(),
    threadId: z.string().nullable().optional(),
    thread_id: z.string().nullable().optional(),
    turnId: z.string().nullable().optional(),
    turn_id: z.string().nullable().optional(),
    activeTurnId: z.string().nullable().optional(),
    active_turn_id: z.string().nullable().optional(),
    metadata: z.record(z.string(), z.unknown()).optional(),
  })
  .passthrough();

export function normalizeObservabilityEvent(event: z.infer<typeof RawObservabilityEventSchema>) {
  return {
    sequence: event.sequence,
    timestamp: event.timestamp,
    stream: event.stream,
    text: event.text,
    offset: event.offset ?? null,
    kind: event.kind ?? null,
    session_id: event.session_id ?? event.sessionId ?? null,
    session_epoch: event.session_epoch ?? event.sessionEpoch ?? null,
    container_id: event.container_id ?? event.containerId ?? null,
    thread_id: event.thread_id ?? event.threadId ?? null,
    turn_id: event.turn_id ?? event.turnId ?? null,
    active_turn_id: event.active_turn_id ?? event.activeTurnId ?? null,
    metadata: event.metadata ?? {},
  };
}

const ObservabilityEventSchema = RawObservabilityEventSchema.transform((event) =>
  normalizeObservabilityEvent(event),
);

const LegacyObservabilityEventsResponseSchema = z.object({
  schemaVersion: z.never().optional(),
  events: z.array(ObservabilityEventSchema).default([]),
  truncated: z.boolean().default(false),
  sessionSnapshot: SessionSnapshotSchema.nullable().optional(),
});

/** Sequences after `requestedAfter` and before `earliestAvailable` are no longer retained. */
const BridgeRetentionGapSchema = z.object({
  requestedAfter: z.number().int(),
  earliestAvailable: z.number().int(),
});

const BridgeTerminalEnvelopeSchema = z
  .object({
    schemaVersion: z.literal('moonmind.bridge-session-terminal.v1'),
    status: z.enum(['completed', 'failed', 'canceled', 'timed_out']),
    failureClass: z.string().nullable().optional(),
    failureCode: z.string().nullable().optional(),
    summary: z.string().nullable().optional(),
    diagnosticsRef: z.string().nullable().optional(),
    captureManifestRef: z.string().nullable().optional(),
    initialSnapshotRef: z.string().nullable().optional(),
    finalSnapshotRef: z.string().nullable().optional(),
    rawEventsRef: z.string().nullable().optional(),
    normalizedEventsRef: z.string().nullable().optional(),
    externalStateRef: z.string().nullable().optional(),
    cleanupState: z.string().nullable().optional(),
    leaseReleaseState: z.string().nullable().optional(),
    evidenceIncompleteReason: z.string().nullable().optional(),
  })
  .passthrough();

const BridgeSessionEventsPageSchema = z
  .object({
    schemaVersion: z.literal('moonmind.bridge-session-events-page.v1'),
    bridgeSessionId: z.string(),
    items: z.array(ObservabilityEventSchema).default([]),
    after: z.number().int().nonnegative(),
    nextCursor: z.string().nullable(),
    hasMore: z.boolean(),
    hasEarlier: z.boolean().default(false),
    terminal: z.boolean(),
    latestSequence: z.number().int().nonnegative(),
    retentionGap: BridgeRetentionGapSchema.nullable().optional(),
    terminalEnvelope: BridgeTerminalEnvelopeSchema.nullable().optional(),
  })
  .transform((page) => ({
    events: page.items,
    truncated: page.retentionGap != null,
    sessionSnapshot: undefined,
    nextCursor: page.nextCursor,
    hasMore: page.hasMore,
    hasEarlier: page.hasEarlier,
    terminal: page.terminal,
    retentionGap: page.retentionGap ?? null,
    terminalEnvelope: page.terminalEnvelope ?? null,
  }));

const ObservabilityEventsResponseSchema = z.union([
  BridgeSessionEventsPageSchema,
  LegacyObservabilityEventsResponseSchema,
]);

export function parseObservabilityEventsResponse(value: unknown) {
  return ObservabilityEventsResponseSchema.parse(value);
}

const ArtifactListSchema = z.object({
  artifacts: z
    .array(
      z
        .object({
          artifactId: z.string().optional(),
          artifact_id: z.string().optional(),
          contentType: z.string().nullable().optional(),
          content_type: z.string().nullable().optional(),
          sizeBytes: z.number().nullable().optional(),
          size_bytes: z.number().nullable().optional(),
          status: z.string().optional(),
          downloadUrl: z.string().nullable().optional(),
          download_url: z.string().nullable().optional(),
          defaultReadRef: z.unknown().optional(),
          default_read_ref: z.unknown().optional(),
          rawAccessAllowed: z.boolean().nullable().optional(),
          raw_access_allowed: z.boolean().nullable().optional(),
        })
        .passthrough()
        .transform((artifact) => {
          const rawArtifact = artifact as Record<string, unknown>;
          const defaultReadRefRaw = rawArtifact.defaultReadRef ?? rawArtifact.default_read_ref;
          const defaultReadRef =
            defaultReadRefRaw && typeof defaultReadRefRaw === 'object'
              ? {
                  ...(defaultReadRefRaw as Record<string, unknown>),
                  artifactId:
                    (defaultReadRefRaw as Record<string, unknown>).artifactId ??
                    (defaultReadRefRaw as Record<string, unknown>).artifact_id,
                }
              : null;
          const links = (Array.isArray(rawArtifact.links) ? rawArtifact.links : []).map((link) => {
            const rawLink = link as Record<string, unknown>;
            return {
              ...rawLink,
              linkType: rawLink.linkType ?? rawLink.link_type,
              label: rawLink.label ?? null,
            };
          });
          return ArtifactSummarySchema.parse({
            ...rawArtifact,
            artifactId: rawArtifact.artifactId ?? rawArtifact.artifact_id,
            contentType: rawArtifact.contentType ?? rawArtifact.content_type ?? null,
            sizeBytes: rawArtifact.sizeBytes ?? rawArtifact.size_bytes ?? null,
            downloadUrl: rawArtifact.downloadUrl ?? rawArtifact.download_url ?? null,
            defaultReadRef,
            rawAccessAllowed: rawArtifact.rawAccessAllowed ?? rawArtifact.raw_access_allowed ?? null,
            metadata: rawArtifact.metadata ?? {},
            links,
          });
        }),
    )
    .default([]),
  // Present when a limited page has older artifacts after it.
  nextCursor: z.string().nullable().optional(),
  next_cursor: z.string().nullable().optional(),
}).transform(({ artifacts, nextCursor, next_cursor }) => ({
  artifacts,
  nextCursor: nextCursor ?? next_cursor ?? null,
}));

const StepLedgerToolSchema = z
  .object({
    type: z.string().nullable().optional(),
    name: z.string().nullable().optional(),
    version: z.string().nullable().optional(),
  })
  .passthrough();

const StepLedgerCheckSchema = z
  .object({
    kind: z.string(),
    status: z.string(),
    summary: z.string().nullable().optional(),
    retryCount: z.number().default(0),
    artifactRef: z.string().nullable().optional(),
  })
  .passthrough();

const StepLedgerRefsSchema = z
  .object({
    childWorkflowId: z.string().nullable().optional(),
    childRunId: z.string().nullable().optional(),
    agentRunId: z.string().nullable().optional(),
    bridgeSessionId: z.string().nullable().optional(),
    bridge_session_id: z.string().nullable().optional(),
    omnigentBridgeSessionId: z.string().nullable().optional(),
    omnigent_bridge_session_id: z.string().nullable().optional(),
    idempotencyKey: z.string().nullable().optional(),
    idempotency_key: z.string().nullable().optional(),
  })
  .default({
    childWorkflowId: null,
    childRunId: null,
    agentRunId: null,
    bridgeSessionId: null,
    bridge_session_id: null,
    omnigentBridgeSessionId: null,
    omnigent_bridge_session_id: null,
    idempotencyKey: null,
    idempotency_key: null,
  });

const StepLedgerArtifactsSchema = z
  .object({
    outputSummary: z.string().nullable().optional(),
    outputPrimary: z.string().nullable().optional(),
    runtimeStdout: z.string().nullable().optional(),
    runtimeStderr: z.string().nullable().optional(),
    runtimeMergedLogs: z.string().nullable().optional(),
    runtimeDiagnostics: z.string().nullable().optional(),
    providerSnapshot: z.string().nullable().optional(),
    stepExecutionManifestRef: z.string().nullable().optional(),
    stepExecutionManifestRefs: z.array(z.string()).nullable().optional(),
  })
  .default({
    outputSummary: null,
    outputPrimary: null,
    runtimeStdout: null,
    runtimeStderr: null,
    runtimeMergedLogs: null,
    runtimeDiagnostics: null,
    providerSnapshot: null,
    stepExecutionManifestRef: null,
    stepExecutionManifestRefs: [],
  });

const StepLedgerWorkloadSchema = z
  .object({
    agentRunId: z.string().nullable().optional(),
    stepId: z.string().nullable().optional(),
    executionOrdinal: z.number().nullable().optional(),
    toolName: z.string().nullable().optional(),
    profileId: z.string().nullable().optional(),
    imageRef: z.string().nullable().optional(),
    status: z.string().nullable().optional(),
    exitCode: z.number().nullable().optional(),
    durationSeconds: z.number().nullable().optional(),
    timeoutReason: z.string().nullable().optional(),
    cancelReason: z.string().nullable().optional(),
    sessionContext: z.record(z.string(), z.unknown()).nullable().optional(),
    artifactPublication: z
      .object({
        status: z.string(),
        error: z.string().optional(),
      })
      .passthrough()
      .nullable()
      .optional(),
  })
  .passthrough();

const StepLedgerRowSchema = z
  .object({
    logicalStepId: z.string(),
    order: z.number(),
    title: z.string().nullable().optional().transform((value) => value ?? ''),
    tool: StepLedgerToolSchema.default({}),
    dependsOn: z.array(z.string()).default([]),
    status: z.enum(CANONICAL_STEP_STATUSES),
    waitingReason: z.string().nullable().optional(),
    attentionRequired: z.boolean().optional(),
    executionOrdinal: z.number().default(0),
    startedAt: z.string().nullable().optional(),
    updatedAt: z.string().nullable().optional(),
    summary: z.string().nullable().optional(),
    annotations: z.record(z.string(), z.unknown()).default({}),
    checks: z.array(StepLedgerCheckSchema).default([]),
    refs: StepLedgerRefsSchema,
    artifacts: StepLedgerArtifactsSchema,
    workload: StepLedgerWorkloadSchema.nullable().optional(),
    timing: StepTimingSchema.nullable().optional(),
    stateCheckpointRef: z.string().nullable().optional(),
    lastError: z.unknown().nullable().optional(),
  })
  .passthrough();

const StepLedgerSnapshotSchema = z.object({
  workflowId: z.string(),
  runId: z.string(),
  runScope: z.string().default('latest'),
  steps: z.array(StepLedgerRowSchema).default([]),
});

const RunSummaryArtifactSchema = z
  .object({
    agentResult: AgentResultProjectionSchema.nullable().optional(),
    finishOutcome: z
      .object({
        code: z.string().optional(),
        stage: z.string().optional(),
        reason: z.string().optional(),
      })
      .passthrough()
      .optional(),
    publish: z
      .object({
        mode: z.string().optional(),
        status: z.string().optional(),
        reason: z.string().optional(),
      })
      .passthrough()
      .optional(),
    operatorSummary: z.string().nullable().optional(),
    nextAction: z.string().nullable().optional(),
    lastStep: z
      .object({
        id: z.string().nullable().optional(),
        summary: z.string().nullable().optional(),
        diagnosticsRef: z.string().nullable().optional(),
      })
      .passthrough()
      .optional(),
    failure: z
      .object({
        failureCode: z.string().nullable().optional(),
        category: z.string().nullable().optional(),
        stepId: z.string().nullable().optional(),
        stepTitle: z.string().nullable().optional(),
        diagnosticsRef: z.string().nullable().optional(),
        queuedChildCount: z.number().int().nonnegative().optional(),
        queuedChildren: z
          .array(
            z.object({
              workflowId: z.string().nullable().optional(),
              executionId: z.string().nullable().optional(),
              ref: z.string().nullable().optional(),
            }).passthrough(),
          )
          .optional(),
      })
      .passthrough()
      .optional(),
    publishContext: z
      .object({
        branch: z.string().nullable().optional(),
        baseRef: z.string().nullable().optional(),
        commitCount: z.union([z.number(), z.string()]).nullable().optional(),
        pullRequestUrl: z.string().nullable().optional(),
        issueSearch: IssueSearchExplanationSchema.optional().catch(undefined),
        remediationLoop: z
          .object({
            loopId: z.string(),
            status: z.string(),
            attemptOrdinal: z.number().int().nonnegative(),
            hardMaxAttempts: z.number().int().positive(),
            workspaceHeadRef: z.string().nullable().optional(),
            latestVerdict: z.string().nullable().optional(),
            continuationReason: z.string().nullable().optional(),
            continueAsNewCount: z.number().int().nonnegative().optional(),
            sourceRunId: z.string().nullable().optional(),
            consumedBudgets: z.record(z.string(), z.unknown()).optional(),
            materializedAttempts: z.array(z.object({
              attempt: z.number().int().positive(),
              remediationStepExecutionId: z.string().nullable().optional(),
              remediationStatus: z.string().nullable().optional(),
              verificationStepExecutionId: z.string().nullable().optional(),
              verificationStatus: z.string().nullable().optional(),
            }).passthrough()).optional(),
          })
          .passthrough()
          .optional(),
        boundedStoryLoop: z.object({
          continuationDecision: z.object({
            reason: z.string().optional(),
            continueLoop: z.boolean().optional(),
            progressVectorDigest: z.string().optional(),
            gate: z.object({
              progressVector: z.object({
                classification: z.string(),
                unresolvedGapScore: z.number().int().nonnegative(),
                priorUnresolvedGapScore: z.number().int().nonnegative().nullable().optional(),
                requiredChecks: z.record(z.string(), z.number().int().nonnegative()),
                priorRequiredChecks: z.record(z.string(), z.number().int().nonnegative()).nullable().optional(),
                regressions: z.array(z.string()).optional(),
                repeatedFailureSignatures: z.array(z.string()).optional(),
                newAuthoritativeEvidenceDigest: z.string().nullable().optional(),
                relevantDiffDigest: z.string().nullable().optional(),
                gaps: z.array(z.object({ status: z.string() }).passthrough()).optional(),
              }).passthrough().optional(),
            }).passthrough().optional(),
            budget: z.object({
              maxAttempts: z.number().int().positive().optional(),
              maxElapsedSeconds: z.number().int().positive().nullable().optional(),
              providerBudget: z.number().int().nonnegative().nullable().optional(),
              tokenBudget: z.number().int().nonnegative().nullable().optional(),
              costBudget: z.number().int().nonnegative().nullable().optional(),
              consumed: z.record(z.string(), z.number().int().nonnegative()),
            }).passthrough().optional(),
          }).passthrough().optional(),
        }).passthrough().optional(),
      })
      .passthrough()
      .optional(),
    controlStop: z
      .object({
        kind: z.string(),
        controlStopId: z.string().nullable().optional(),
        verdict: z.string().nullable().optional(),
        reasonCode: z.string().nullable().optional(),
        remainingWorkRef: z.string().nullable().optional(),
        workspaceHeadRef: z.string().nullable().optional(),
        publicationFeasible: z.boolean().optional(),
        publicationFeasibilityReason: z.string().nullable().optional(),
        publicationAttempted: z.boolean().optional(),
        auxiliaryOutcomes: z.record(z.string(), z.unknown()).optional(),
      })
      .passthrough()
      .optional(),
    mergeAutomation: MergeAutomationSchema.optional(),
  })
  .passthrough();

function readDashboardConfig(payload: BootPayload): DashboardConfig | undefined {
  const raw = payload.initialData as { dashboardConfig?: DashboardConfig } | undefined;
  return raw?.dashboardConfig;
}

export function expandRouteTemplate(
  template: string | null | undefined,
  params: Record<string, string | null | undefined>,
): string | null {
  if (!template) return null;
  let path = template;
  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined) {
      return null;
    }
    path = path.replaceAll(`{${key}}`, encodeURIComponent(value));
  }
  return path.includes('{') && path.includes('}') ? null : path;
}

function joinApiBasePath(apiBase: string, path: string): string {
  const base = apiBase.replace(/\/+$/g, '');
  const suffix = path.startsWith('/') ? path : `/${path}`;
  return `${base}${suffix}`;
}

function resolveApiBaseTemplate(apiBase: string, expandedTemplate: string): string {
  const template = expandedTemplate.trim();
  if (!template) return template;
  if (/^[a-z][a-z\d+.-]*:\/\//i.test(template)) return template;

  const normalizedApiBase = apiBase.replace(/\/+$/g, '');
  if (!normalizedApiBase) return template;
  if (template.startsWith(normalizedApiBase)) return template;

  if (template === '/api') {
    return normalizedApiBase;
  }
  if (template.startsWith('/api/')) {
    return joinApiBasePath(normalizedApiBase, template.slice('/api'.length));
  }
  return joinApiBasePath(normalizedApiBase, template);
}

function agentRunRoute(
  apiBase: string,
  template: string | null | undefined,
  fallback: string,
  params: Record<string, string | null | undefined>,
): string {
  const expandedTemplate = expandRouteTemplate(template, params);
  if (expandedTemplate) {
    return resolveApiBaseTemplate(apiBase, expandedTemplate);
  }
  return joinApiBasePath(apiBase, fallback);
}

function agentRunRouteParams(agentRunId: string, extra: Record<string, string | null | undefined> = {}) {
  return { agentRunId, ...extra };
}

function formatWhen(iso: string | null | undefined): string {
  if (!iso) return '—';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString();
}

function Card({
  label,
  children,
}: {
  label: string;
  children: ReactNode;
}) {
  return (
    <div className="card">
      <strong>{label}:</strong> <span className="break-words">{children}</span>
    </div>
  );
}

function MetricStrip({
  items,
}: {
  items: Array<{ label: string; value: ReactNode }>;
}) {
  const visibleItems = items.filter((item) => item.value !== null && item.value !== undefined && item.value !== '');
  if (visibleItems.length === 0) return null;
  return (
    <dl className="metric-strip">
      {visibleItems.map((item) => (
        <div key={item.label} className="metric-strip-item">
          <dt>{item.label}</dt>
          <dd>{item.value}</dd>
        </div>
      ))}
    </dl>
  );
}

function SegmentedNav<T extends string>({
  items,
  active,
  ariaLabel,
  onNavigate,
}: {
  items: Array<SegmentedNavItem<T>>;
  active: T | null;
  ariaLabel: string;
  onNavigate: (value: T, href: string) => void;
}) {
  const activeIndex = items.findIndex((item) => item.value === active);
  return (
    <nav
      className={['segmented-control', activeIndex < 0 ? 'segmented-control-no-active' : ''].filter(Boolean).join(' ')}
      data-intensity="quiet"
      aria-label={ariaLabel}
      style={{
        '--segmented-control-count': items.length,
        '--segmented-control-active-index': Math.max(0, activeIndex),
      } as CSSProperties}
    >
      {items.map((item) => (
        <a
          key={item.value}
          className="segmented-control-item"
          href={item.href}
          aria-current={active === item.value ? 'page' : undefined}
          onClick={(event) => {
            event.preventDefault();
            onNavigate(item.value, item.href);
          }}
        >
          <span className="segmented-control-item-label">{item.label}</span>
          {item.badge !== null && item.badge !== undefined ? (
            <span className="segmented-control-badge" aria-hidden="true">{item.badge}</span>
          ) : null}
        </a>
      ))}
    </nav>
  );
}

const KEBAB_ICON = (
  <svg
    aria-hidden="true"
    className="td-workflow-actions-trigger-icon"
    viewBox="0 0 16 16"
    focusable="false"
  >
    <circle cx="8" cy="3" r="1.5" />
    <circle cx="8" cy="8" r="1.5" />
    <circle cx="8" cy="13" r="1.5" />
  </svg>
);

function IconMenuButton({
  items,
  ariaLabel,
  subject,
  subjectId,
}: {
  items: WorkflowActionMenuItem[];
  ariaLabel: string;
  subject: string;
  subjectId: string;
}) {
  return (
    <WorkflowActionsMenu
      items={items}
      triggerContent={KEBAB_ICON}
      triggerAriaLabel={ariaLabel}
      triggerClassName="td-workflow-actions-trigger td-workflow-actions-trigger-compact"
      subject={subject}
      subjectId={subjectId}
    />
  );
}

function workflowDuration(startedAt: string | null | undefined, closedAt: string | null | undefined): string {
  if (!startedAt || !closedAt) return '—';
  const started = new Date(startedAt).getTime();
  const closed = new Date(closedAt).getTime();
  if (Number.isNaN(started) || Number.isNaN(closed) || closed < started) return '—';
  return formatDurationMs(closed - started);
}

/** Workflow duration; a running workflow ticks from its server start time. */
function WorkflowDurationValue({
  startedAt,
  closedAt,
  running,
}: {
  startedAt: string | null | undefined;
  closedAt: string | null | undefined;
  running: boolean;
}) {
  const started = startedAt ? Date.parse(startedAt) : Number.NaN;
  const live = running && !closedAt && Number.isFinite(started);
  const nowMs = useLiveClock(live);
  if (!live) return <>{workflowDuration(startedAt, closedAt)}</>;
  return <>{`${formatDurationMs(Math.max(0, nowMs - started))} so far`}</>;
}

function githubRepositoryHref(repository: string | null | undefined): string | null {
  const normalized = String(repository || '').trim();
  if (/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(normalized)) {
    return `https://github.com/${normalized}`;
  }
  return null;
}

function RepositoryFact({ repository }: { repository: string }) {
  const href = githubRepositoryHref(repository);
  const content = (
    <>
      <svg aria-hidden="true" className="td-repository-icon" viewBox="0 0 16 16" focusable="false">
        <path d="M4 2.5h6.5L13 5v8.5H4A1.5 1.5 0 0 1 2.5 12V4A1.5 1.5 0 0 1 4 2.5Zm6 1.2V5.5h1.8L10 3.7ZM4 4a.5.5 0 0 0-.5.5V12a.5.5 0 0 0 .5.5h8V6.5H9V4H4Zm1.25 4h4.5v1h-4.5V8Zm0 2h3.5v1h-3.5v-1Z" />
      </svg>
      <span className="td-repository-name">
        {repository.includes('/') ? (
          <>
            {repository.slice(0, repository.indexOf('/') + 1)}
            <wbr />
            {repository.slice(repository.indexOf('/') + 1)}
          </>
        ) : repository}
      </span>
    </>
  );
  return (
    <span className="td-repository-value">
      {href ? (
        <a href={href} target="_blank" rel="noreferrer">
          {content}
        </a>
      ) : content}
    </span>
  );
}

export function normalizeStartingBranch(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  return trimmed ? trimmed : null;
}

export type WorkflowSourceBranchState = 'branch' | 'not-recorded' | 'not-applicable';

export type WorkflowSourceContext = {
  repository: string | null;
  startingBranch: string | null;
  hasRepository: boolean;
  startingBranchState: WorkflowSourceBranchState;
};

// Single normalized source-context authority for Workflow Detail (MoonLadderStudios/MoonMind#4228).
// Reads only the selected execution's recorded `repository` / `startingBranch`.
// Never derives from target, generated work, checkpoint, publication, or PR base branches.
// A recorded "<branch> (default)" value is preserved verbatim as resolved-default evidence;
// a missing branch on a repository-backed execution is `not-recorded`, never a guessed `main`.
export function resolveWorkflowSourceContext(execution: {
  repository?: string | null | undefined;
  startingBranch?: string | null | undefined;
} | null | undefined): WorkflowSourceContext {
  const repository = normalizeStartingBranch(execution?.repository);
  const startingBranch = normalizeStartingBranch(execution?.startingBranch);
  const hasRepository = Boolean(repository);
  const startingBranchState: WorkflowSourceBranchState = startingBranch
    ? 'branch'
    : hasRepository
      ? 'not-recorded'
      : 'not-applicable';
  return { repository, startingBranch, hasRepository, startingBranchState };
}

// Recorded targetRuntime presented as Harness and Backend. An Omnigent run
// records its Backend, not a Harness name, so no Harness is guessed for it.
function recordedHarnessLabel(targetRuntime: string | null | undefined): string | null {
  return targetRuntime && targetRuntime !== 'omnigent' ? formatRuntimeLabel(targetRuntime) : null;
}

function recordedBackendLabel(targetRuntime: string | null | undefined): string | null {
  if (!targetRuntime) return null;
  return targetRuntime === 'omnigent' ? 'Omnigent' : 'Direct';
}

// Provider Profile identity and the upstream Provider stay separate facts, so
// a provider name is never presented as the recorded Profile.
function recordedProviderSummary(
  execution: z.infer<typeof ExecutionDetailSchema>,
  launchProfileId?: string | null,
): ReactNode {
  const launchProfileChanged = Boolean(
    launchProfileId?.trim() && launchProfileId?.trim() !== execution.profileId?.trim(),
  );
  if (launchProfileChanged) return null;
  const providerLabel = execution.providerLabel?.trim();
  const providerId = execution.providerId?.trim();
  // The raw Provider ID lives in Technical details; the label leads here.
  return providerLabel || providerId || null;
}

// Operator-facing skill selection; snapshot refs and provenance stay in Technical details.
function workflowSkillSummary(execution: z.infer<typeof ExecutionDetailSchema>): string | null {
  const names = [
    ...(execution.taskSkills ?? []),
    ...(execution.targetSkill ? [execution.targetSkill] : []),
  ]
    .map((name) => name.trim())
    .filter(Boolean);
  const unique = Array.from(new Set(names));
  return unique.length ? unique.join(', ') : null;
}

function persistedModelTierResolution(
  execution: z.infer<typeof ExecutionDetailSchema>,
  observability: z.infer<typeof ObservabilityEventsResponseSchema> | null | undefined,
): z.infer<typeof ModelTierResolutionSchema> | null {
  const events = observability?.events ?? [];
  for (let index = events.length - 1; index >= 0; index -= 1) {
    const event = events[index];
    if (!event) continue;
    if (event.kind !== 'system_annotation') continue;
    const metadata = event.metadata ?? {};
    if (metadata.source !== 'launcher' || metadata.reason !== 'model_tier_resolution') {
      continue;
    }
    const launchAnnotation = ModelTierResolutionSchema.safeParse(
      metadata.modelTierResolution,
    );
    if (launchAnnotation.success) return launchAnnotation.data;
  }

  const metadata = detailObjectValue(execution.inputParameters.metadata);
  const moonmindMetadata = detailObjectValue(metadata.moonmind);
  const launchMetadata = detailObjectValue(moonmindMetadata.modelEffortResolution);
  if (Object.keys(launchMetadata).length > 0) {
    const parsedLaunchMetadata = ModelTierResolutionSchema.safeParse({
      ...launchMetadata,
      providerProfileId: launchMetadata.providerProfileId ?? execution.profileId ?? null,
    });
    if (parsedLaunchMetadata.success) return parsedLaunchMetadata.data;
  }

  const admissionResolution = ModelTierResolutionSchema.safeParse(
    execution.inputParameters.modelTierResolution,
  );
  return admissionResolution.success ? admissionResolution.data : null;
}

function modelTierFallbackExplanation(
  resolution: z.infer<typeof ModelTierResolutionSchema>,
): string | null {
  const fallbackReason = resolution.fallbackReason?.trim();
  if (!fallbackReason) return null;
  if (fallbackReason === 'profile_default_tier') {
    return `Profile default selected Tier ${resolution.effectiveModelTier}.`;
  }
  if (fallbackReason === 'requested_tier_above_configured_range') {
    const configuredTierCount = resolution.effectiveModelTier;
    return (
      `Requested Tier ${resolution.requestedModelTier}, used Tier ${resolution.effectiveModelTier} ` +
      `because the selected profile only defines ${configuredTierCount} ` +
      `${configuredTierCount === 1 ? 'tier' : 'tiers'}.`
    );
  }
  const requestedTier = resolution.requestedModelTier === null
    ? 'Profile default'
    : `Requested Tier ${resolution.requestedModelTier}`;
  return (
    `${requestedTier}, used Tier ${resolution.effectiveModelTier} ` +
    `because backend tier policy reported ${fallbackReason}.`
  );
}

function formatDependencyResolution(value: string | null | undefined): string {
  return formatStatusLabel(value);
}

function dependencyHref(workflowId: string): string {
  return `/workflows/${encodeURIComponent(workflowId)}?source=temporal`;
}

function MergeAutomationPanel({
  mergeAutomation,
}: {
  mergeAutomation: z.infer<typeof MergeAutomationSchema>;
}) {
  const workflowId = mergeAutomation.workflowId || mergeAutomation.childWorkflowId || '';
  const resolverChildren: Array<{
    workflowId: string;
    agentRunId?: string | null;
    status?: string | null;
    detailHref?: string | null;
  }> = mergeAutomation.resolverChildren?.length
    ? mergeAutomation.resolverChildren
    : (mergeAutomation.resolverChildWorkflowIds || []).map((childWorkflowId) => ({
        workflowId: childWorkflowId,
      }));
  const blockers = mergeAutomation.blockers || [];
  const artifactRefs = mergeAutomation.artifactRefs;
  const reviewRequest = mergeAutomation.reviewLoop?.activeRequest;
  const reviewProvider = typeof reviewRequest?.provider === 'string'
    ? reviewRequest.provider.charAt(0).toUpperCase() + reviewRequest.provider.slice(1)
    : null;
  const reviewRequestId = reviewRequest?.requestCommentId;
  const reviewPrUrl = normalizeGitHubPullRequestUrl(mergeAutomation.prUrl);
  const reviewRequestHref = reviewPrUrl && typeof reviewRequestId === 'number' && Number.isSafeInteger(reviewRequestId) && reviewRequestId > 0
    ? `${reviewPrUrl}#issuecomment-${reviewRequestId}`
    : null;
  const reviewPending = ['awaiting_child', 'waiting', 'executing'].includes(mergeAutomation.status || '');
  let resolverStatusMessage = 'Waiting for required checks before launching pr-resolver.';
  if (mergeAutomation.status === 'review_complete') {
    resolverStatusMessage = 'The requested review is complete. CI and any review findings remain separate obligations.';
  } else if (reviewPending && mergeAutomation.reviewLoop?.activeRequest) {
    resolverStatusMessage = 'Review requested. Waiting for the configured reviewer to complete.';
  } else if (mergeAutomation.finishMode === 'review_only') {
    resolverStatusMessage = reviewPending
      ? 'Waiting to request review of the current PR head.'
      : 'Review-only automation does not launch a resolver.';
  }

  return (
    <section className="stack">
      <h3>{mergeAutomation.finishMode === 'review_only' ? 'PR Review' : 'Merge Automation'}</h3>
      <div className="grid-2">
        <Card label="Status">{formatStatusLabel(mergeAutomation.status)}</Card>
        {reviewProvider ? <Card label="External reviewer">{reviewProvider}</Card> : null}
        {reviewRequestHref ? (
          <Card label="Review request">
            <a href={reviewRequestHref} target="_blank" rel="noreferrer">View review request</a>
            {typeof reviewRequest?.requestedAt === 'string' ? (
              <div className="small">Requested {formatWhen(reviewRequest.requestedAt)}</div>
            ) : null}
          </Card>
        ) : null}
        {mergeAutomation.cycles !== undefined && mergeAutomation.cycles !== null ? (
          <Card label="Cycles">{String(mergeAutomation.cycles)}</Card>
        ) : null}
        {mergeAutomation.prUrl ? (
          <Card label="PR Link">
            {(() => {
              const normalizedUrl = normalizeGitHubPullRequestUrl(mergeAutomation.prUrl);
              return normalizedUrl ? (
                <a href={normalizedUrl} target="_blank" rel="noreferrer">
                  {normalizedUrl}
                </a>
              ) : (
                '—'
              );
            })()}
          </Card>
        ) : null}
        {mergeAutomation.latestHeadSha ? (
          <Card label="Latest Head SHA">
            <code className="text-xs break-all">{mergeAutomation.latestHeadSha}</code>
          </Card>
        ) : null}
        {workflowId ? (
          <Card label="Child Workflow">
            <code className="text-xs break-all">{workflowId}</code>
          </Card>
        ) : null}
      </div>

      {resolverChildren.length ? (
        <div>
          <strong>Resolver Children</strong>
          <ul>
            {resolverChildren.map((child) => (
              <li key={child.workflowId}>
                <a href={child.detailHref || dependencyHref(child.workflowId)}>
                  <code className="text-xs break-all">{child.workflowId}</code>
                </a>
                {child.status ? <span className="small"> {formatStatusLabel(child.status)}</span> : null}
                {child.agentRunId ? (
                  <span className="small">
                    {' '}
                    logs: <code className="text-xs break-all">{child.agentRunId}</code>
                  </span>
                ) : null}
              </li>
            ))}
          </ul>
        </div>
      ) : (
        <p className="small">{resolverStatusMessage}</p>
      )}

      {blockers.length ? (
        <div>
          <strong>Blockers</strong>
          <ul>
            {blockers.map((blocker, index) => (
              <li key={`${blocker.kind || 'blocker'}-${index}`}>
                {blocker.summary || blocker.kind || 'Blocked'}
                {blocker.source ? <span className="small"> ({blocker.source})</span> : null}
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      {artifactRefs ? (
        <div>
          <strong>Artifacts</strong>
          <ul>
            {artifactRefs.summary ? (
              <li>
                Summary: <code className="text-xs break-all">{artifactRefs.summary}</code>
              </li>
            ) : null}
            {artifactRefs.gateSnapshots?.map((artifactRef) => (
              <li key={`gate-${artifactRef}`}>
                Gate snapshot: <code className="text-xs break-all">{artifactRef}</code>
              </li>
            ))}
            {artifactRefs.resolverAttempts?.map((artifactRef) => (
              <li key={`resolver-${artifactRef}`}>
                Resolver attempt: <code className="text-xs break-all">{artifactRef}</code>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </section>
  );
}

function formatDebugValue(value: unknown): string {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value === 'boolean') return value ? 'true' : 'false';
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

function buildDebugFieldEntries(execution: z.infer<typeof ExecutionDetailSchema>) {
  const debugFields = execution.debugFields || {};
  const primaryEntries: Array<[string, unknown]> = [
    ['Workflow ID', debugFields.workflowId || execution.workflowId || execution.taskId],
    ['Current Run ID', debugFields.temporalRunId || execution.temporalRunId || execution.runId],
    ['Namespace', debugFields.namespace || execution.namespace],
    ['Temporal Status', debugFields.temporalStatus || execution.temporalStatus],
    ['Workflow State', debugFields.rawState || execution.rawState || execution.state],
    ['Close Status', debugFields.closeStatus ?? execution.closeStatus],
    ['Waiting Reason', debugFields.waitingReason ?? execution.waitingReason],
    ['Attention Required', debugFields.attentionRequired ?? execution.attentionRequired],
  ];
  const knownKeys = new Set([
    'workflowId',
    'temporalRunId',
    'namespace',
    'temporalStatus',
    'rawState',
    'closeStatus',
    'waitingReason',
    'attentionRequired',
  ]);
  const extraEntries = Object.entries(debugFields)
    .filter(([key]) => !knownKeys.has(key))
    .map(([key, value]) => [key, value] as [string, unknown]);
  return [...primaryEntries, ...extraEntries];
}

const TERMINAL_STATES = new Set(['succeeded', 'failed', 'canceled', 'cancelled', 'completed']);

type LogViewerState = 'not_available' | 'starting' | 'live' | 'reconnecting' | 'ended' | 'error';

/** Wording for failed observability requests; a 403 says the operator lacks permission. */
const observabilityRequestMessage: ApiErrorMessage = (failure) =>
  failure.status === 403
    ? 'You do not have permission to view observability for this run.'
    : `Observability request failed: ${failure.status}`;

async function fetchMergedTail(
  apiBase: string,
  agentRunId: string,
  routeTemplate?: string | null,
): Promise<string> {
  let resp: Response;
  try {
    resp = await fetchApiResponse(
      agentRunRoute(
        apiBase,
        routeTemplate,
        `/agent-runs/${encodeURIComponent(agentRunId)}/logs/merged`,
        agentRunRouteParams(agentRunId),
      ),
      { credentials: 'include' },
      observabilityRequestMessage,
    );
  } catch (error) {
    if (getErrorStatus(error) === 404) return '';
    throw error;
  }
  return resp.text();
}

async function fetchStream(
  apiBase: string,
  agentRunId: string,
  stream: 'stdout' | 'stderr',
  routeTemplate?: string | null,
): Promise<string> {
  let resp: Response;
  try {
    resp = await fetchApiResponse(
      agentRunRoute(
        apiBase,
        routeTemplate,
        `/agent-runs/${encodeURIComponent(agentRunId)}/logs/${stream}`,
        agentRunRouteParams(agentRunId),
      ),
      { credentials: 'include' },
      observabilityRequestMessage,
    );
  } catch (error) {
    if (getErrorStatus(error) === 404) return '';
    throw error;
  }
  return resp.text();
}

async function fetchDiagnostics(
  apiBase: string,
  agentRunId: string,
  routeTemplate?: string | null,
): Promise<string> {
  let resp: Response;
  try {
    resp = await fetchApiResponse(
      agentRunRoute(
        apiBase,
        routeTemplate,
        `/agent-runs/${encodeURIComponent(agentRunId)}/diagnostics`,
        agentRunRouteParams(agentRunId),
      ),
      { credentials: 'include' },
      observabilityRequestMessage,
    );
  } catch (error) {
    if (getErrorStatus(error) === 404) return '';
    throw error;
  }
  return resp.text();
}

async function fetchRunSummaryArtifact(
  apiBase: string,
  artifactId: string,
): Promise<z.infer<typeof RunSummaryArtifactSchema> | null> {
  let resp: Response;
  try {
    resp = await fetchApiResponse(
      `${apiBase}/artifacts/${encodeURIComponent(artifactId)}/download`,
      { credentials: 'include' },
      'Run summary',
    );
  } catch (error) {
    if (getErrorStatus(error) === 404) return null;
    throw error;
  }
  const text = await resp.text();
  if (!text.trim()) return null;
  return RunSummaryArtifactSchema.parse(JSON.parse(text));
}

async function fetchArtifactSessionProjection(
  apiBase: string,
  agentRunId: string,
  sessionId: string,
  routeTemplate?: string | null,
): Promise<z.infer<typeof ArtifactSessionProjectionSchema> | null> {
  let resp: Response;
  try {
    resp = await fetchApiResponse(
      agentRunRoute(
        apiBase,
        routeTemplate,
        `/agent-runs/${encodeURIComponent(agentRunId)}/artifact-sessions/${encodeURIComponent(sessionId)}`,
        agentRunRouteParams(agentRunId, { sessionId }),
      ),
      { credentials: 'include' },
      'Session continuity',
    );
  } catch (error) {
    if (getErrorStatus(error) === 404) return null;
    throw error;
  }
  return ArtifactSessionProjectionSchema.parse(await resp.json());
}

async function fetchSessionResources(
  apiBase: string,
  agentRunId: string,
  sessionId: string,
  routeTemplate?: string | null,
): Promise<z.infer<typeof SessionResourceListSchema> | null> {
  let resp: Response;
  try {
    resp = await fetchApiResponse(
      agentRunRoute(
        apiBase,
        routeTemplate,
        `/sessions/${encodeURIComponent(sessionId)}/resources`,
        agentRunRouteParams(agentRunId, { sessionId }),
      ),
      { credentials: 'include' },
      'Session resources',
    );
  } catch (error) {
    if (getErrorStatus(error) === 404) return null;
    throw error;
  }
  return SessionResourceListSchema.parse(await resp.json());
}

async function controlArtifactSession(
  apiBase: string,
  agentRunId: string,
  sessionId: string,
  body: ArtifactSessionControlRequest,
  routeTemplate?: string | null,
): Promise<z.infer<typeof ArtifactSessionControlResponseSchema>> {
  const resp = await fetchApiResponse(
    agentRunRoute(
      apiBase,
      routeTemplate,
      `/agent-runs/${encodeURIComponent(agentRunId)}/artifact-sessions/${encodeURIComponent(sessionId)}/control`,
      agentRunRouteParams(agentRunId, { sessionId }),
    ),
    {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify(body),
    },
  );
  return ArtifactSessionControlResponseSchema.parse(await resp.json());
}

function chatSessionMessageEventToControlRequest(
  event: ChatSessionMessageEvent,
): ArtifactSessionControlRequest {
  return {
    schemaVersion: 1,
    controlRequestId: event.clientEventKey,
    idempotencyKey: event.clientEventKey,
    action: 'continue_same_session',
    message: event.message,
    expectedSessionEpoch: event.sessionEpoch,
  };
}

/** Fetch the observability summary for a agent run. */
async function fetchObservabilitySummary(
  apiBase: string,
  agentRunId: string,
  routeTemplate?: string | null,
): Promise<z.infer<typeof ObservabilitySummarySchema> | null> {
  let resp: Response;
  try {
    resp = await fetchApiResponse(
      agentRunRoute(
        apiBase,
        routeTemplate,
        `/agent-runs/${encodeURIComponent(agentRunId)}/observability-summary`,
        agentRunRouteParams(agentRunId),
      ),
      { credentials: 'include' },
      observabilityRequestMessage,
    );
  } catch (error) {
    if (getErrorStatus(error) === 404) return null;
    throw error;
  }
  const body = (await resp.json()) as { summary: Record<string, unknown> };
  return ObservabilitySummarySchema.parse(body.summary);
}

/**
 * Fetch one page of agent-run events. A page holds the oldest events unless
 * `tail` asks for the newest; `before` limits it to lower sequences, so
 * `{ tail: true, before }` is the page that precedes events already shown.
 */
async function fetchObservabilityEvents(
  apiBase: string,
  agentRunId: string,
  routeTemplate?: string | null,
  page: { tail?: boolean; before?: number } = {},
): Promise<z.infer<typeof ObservabilityEventsResponseSchema> | null> {
  const route = agentRunRoute(
    apiBase,
    routeTemplate,
    `/agent-runs/${encodeURIComponent(agentRunId)}/observability/events`,
    agentRunRouteParams(agentRunId),
  );
  const query = new URLSearchParams();
  if (page.tail) query.set('tail', 'true');
  if (page.before != null) query.set('before', String(page.before));
  const queryString = query.toString();
  let resp: Response;
  try {
    resp = await fetchApiResponse(
      queryString ? `${route}${route.includes('?') ? '&' : '?'}${queryString}` : route,
      { credentials: 'include' },
      observabilityRequestMessage,
    );
  } catch (error) {
    if (getErrorStatus(error) === 404) return null;
    throw error;
  }
  return ObservabilityEventsResponseSchema.parse(await resp.json());
}

type BridgeSessionProjection = {
  bridgeSessionId: string;
  workflowId?: string | undefined;
  runId?: string | undefined;
  stepExecutionId?: string | undefined;
  agentRunId?: string | undefined;
  idempotencyKey?: string | undefined;
  status?: string | undefined;
  compatibilityProfile?: string | undefined;
  providerProfileId?: string | undefined;
  providerLeaseRef?: string | undefined;
  credentialGeneration?: number | undefined;
  hostBindingRef?: string | undefined;
  hostLeaseRef?: string | undefined;
  hostMode?: string | undefined;
  executionProfileRef?: string | undefined;
  launchPolicyRef?: string | undefined;
  effectiveLaunchSnapshotRef?: string | undefined;
  providerSessionRef?: string | undefined;
  omnigentHostRef?: string | undefined;
  omnigentRunnerRef?: string | undefined;
  firstMessageState?: string | undefined;
  compatibilityDiagnostics?: Record<string, unknown> | undefined;
  initialRetrieval?: Record<string, unknown> | undefined;
  capabilities: Record<string, boolean>;
};

function bridgeSessionRoute(apiBase: string, bridgeSessionId: string, suffix: 'events' | 'stream' | 'resources'): string {
  return joinApiBasePath(
    apiBase,
    `/omnigent/bridge-sessions/${encodeURIComponent(bridgeSessionId)}/${suffix}`,
  );
}

type BridgeResourceProjection = {
  completeness: string;
  groups: Array<{ groupKey: string; title: string; resources: Array<{
    label: string;
    artifactRef?: string;
    relatedArtifactRefs?: string[];
    path?: string;
    status: string;
    unavailableReason?: string;
    sourceEventSequence?: number;
    previewAvailable?: boolean;
    downloadAvailable?: boolean;
  }> }>;
};

type BridgeResource = BridgeResourceProjection['groups'][number]['resources'][number];

function chatBlockEventSequences(block: ProjectedChatBlock): Set<number> {
  const sequences = new Set<number>();
  for (const eventId of block.sourceEventIds) {
    const match = eventId.match(/^(\d+)-|(?::seq:|:)(\d+)(?::|$)/);
    const sequence = match?.[1] ?? match?.[2];
    if (sequence) sequences.add(Number(sequence));
  }
  return sequences;
}

function ContextualBridgeResourceLinks({
  apiBase,
  block,
  resources,
}: {
  apiBase: string;
  block: ProjectedChatBlock;
  resources: BridgeResource[];
}) {
  const sequences = chatBlockEventSequences(block);
  const contextual = resources.filter((resource) =>
    resource.sourceEventSequence != null && sequences.has(resource.sourceEventSequence));
  if (contextual.length === 0) return null;
  return <div className="timeline-artifact-links" aria-label="Resources announced by this event">
    {contextual.map((resource, index) => {
      const href = resource.artifactRef ? artifactRefHref(apiBase, resource.artifactRef) : null;
      return <span key={`${resource.label}-${index}`}>
        {href && resource.previewAvailable
          ? <a href={href} target="_blank" rel="noreferrer" aria-label={`Open ${resource.label}`}>Open {resource.label}</a>
          : <span>{resource.label}: {resource.status === 'pending' ? 'Harvesting…' : resource.unavailableReason || resource.status}</span>}
      </span>;
    })}
  </div>;
}

type BridgeTerminalEnvelope = z.infer<typeof BridgeTerminalEnvelopeSchema>;

function BridgeTerminalEvidence({ apiBase, envelope }: { apiBase: string; envelope: BridgeTerminalEnvelope }) {
  const evidence = [
    ['Final snapshot', envelope.finalSnapshotRef],
    ['Capture manifest', envelope.captureManifestRef],
    ['Diagnostics', envelope.diagnosticsRef],
    ['Raw event journal', envelope.rawEventsRef],
    ['Normalized event journal', envelope.normalizedEventsRef],
    ['External-state evidence', envelope.externalStateRef],
  ] as const;
  const links = evidence.flatMap(([label, ref]) => {
    const href = ref ? artifactRefHref(apiBase, ref) : null;
    return href ? [{ label, href }] : [];
  });
  return <section className={`notice ${envelope.status === 'completed' ? '' : 'warning'}`} aria-label="Terminal outcome evidence">
    <strong>Terminal outcome: {formatStatusLabel(envelope.status)}</strong>
    {envelope.summary ? <p>{envelope.summary}</p> : null}
    {links.length > 0 ? <div className="button-group">
      {links.map(({ label, href }) => <a key={label} className="mm-button mm-button--secondary mm-button--sm" href={href} target="_blank" rel="noreferrer" aria-label={`Open terminal ${label.toLowerCase()}`}>{label}</a>)}
    </div> : null}
    {envelope.evidenceIncompleteReason ? <p className="small">Evidence incomplete: {envelope.evidenceIncompleteReason}</p> : null}
    {envelope.cleanupState || envelope.leaseReleaseState ? <p className="small">{[
      envelope.cleanupState ? `Cleanup: ${formatStatusLabel(envelope.cleanupState)}` : null,
      envelope.leaseReleaseState ? `Lease release: ${formatStatusLabel(envelope.leaseReleaseState)}` : null,
    ].filter(Boolean).join(' — ')}</p> : null}
    {envelope.failureClass || envelope.failureCode ? <p className="small">Failure: {[envelope.failureClass, envelope.failureCode].filter(Boolean).join(' — ')}</p> : null}
  </section>;
}

// Per-run governance report (MoonMind#3969): presentation only. The report
// JSON, status, and explanations are owned by
// moonmind/governance/run_reports.py; this block maps the server-provided
// finish-summary block to a safe evidence-surface link. Only that summary
// block is retained with the run (MoonMind#3930), so the copy must not imply
// a stored report body.
function GovernanceReportBlock({ workflowId, report }: { workflowId: string; report: unknown }) {
  if (!report || typeof report !== 'object') return null;
  const block = report as {
    report_id?: unknown;
    status?: unknown;
    link?: { href?: unknown; status?: unknown; explanation?: unknown } | null;
    generation_status?: { status?: unknown; reason_code?: unknown; recoverable?: unknown } | null;
  };
  const reportId = typeof block.report_id === 'string' && block.report_id.trim() ? block.report_id : null;
  const generation =
    block.generation_status && typeof block.generation_status === 'object' ? block.generation_status : null;
  const generationStatus = generation ? generation.status : undefined;
  const generationReason =
    generation && typeof generation.reason_code === 'string' && generation.reason_code.trim()
      ? generation.reason_code.trim()
      : null;
  const generationRecoverable =
    typeof generation?.recoverable === 'boolean' ? generation.recoverable : null;
  if (!reportId && !block.link && generationStatus === undefined) return null;
  const status = normalizeGovernanceReportStatus(block.status ?? block.link?.status ?? generationStatus);
  const serverHref = block.link && typeof block.link.href === 'string' ? block.link.href : null;
  const href = serverHref || governanceReportHref(workflowId, reportId);
  const serverExplanation =
    block.link && typeof block.link.explanation === 'string' ? block.link.explanation : undefined;
  return (
    <section className="td-summary-block" aria-label="Governance report">
      <h4>Governance report</h4>
      <p className="small">Status: {formatStatusLabel(status)}</p>
      <p className="small">{governanceReportExplanation(status, serverExplanation)}</p>
      {generationReason ? (
        <p className="small">
          Reason: {generationReason}
          {generationRecoverable === null ? '' : generationRecoverable ? ' (recoverable)' : ' (not recoverable)'}
        </p>
      ) : null}
      <p className="small">
        Only this summary is kept with the run; the full report body is not stored. Run artifacts
        remain on the Evidence tab.
      </p>
      <div className="button-group">
        <a className="mm-button mm-button--secondary mm-button--sm" href={href}>
          Open run evidence
        </a>
      </div>
    </section>
  );
}

async function fetchBridgeSessionResources(apiBase: string, bridgeSessionId: string): Promise<BridgeResourceProjection> {
  const resp = await fetchApiResponse(
    bridgeSessionRoute(apiBase, bridgeSessionId, 'resources'),
    { credentials: 'include' },
    observabilityRequestMessage,
  );
  const body = (await resp.json()) as Partial<BridgeResourceProjection>;
  return {
    completeness: body.completeness || 'pending',
    groups: Array.isArray(body.groups) ? body.groups : [],
  };
}

async function resolveBridgeSessionProjection({
  apiBase,
  workflowId,
  agentRunId,
  idempotencyKey,
}: {
  apiBase: string;
  workflowId?: string | null;
  agentRunId?: string | null;
  idempotencyKey?: string | null;
}): Promise<BridgeSessionProjection | null> {
  const params = new URLSearchParams();
  if (workflowId) params.set('workflowId', workflowId);
  if (agentRunId) params.set('agentRunId', agentRunId);
  if (idempotencyKey) params.set('idempotencyKey', idempotencyKey);
  if (!params.toString()) return null;

  let resp: Response;
  try {
    resp = await fetchApiResponse(
      joinApiBasePath(apiBase, `/omnigent/bridge-sessions/resolve?${params.toString()}`),
      { credentials: 'include' },
      observabilityRequestMessage,
    );
  } catch (error) {
    if (getErrorStatus(error) === 404) return null;
    throw error;
  }
  const body = (await resp.json()) as Record<string, unknown>;
  const bridgeSessionId = typeof body.bridgeSessionId === 'string' ? body.bridgeSessionId.trim() : '';
  if (!bridgeSessionId) return null;
  return {
    bridgeSessionId,
    workflowId: typeof body.workflowId === 'string' ? body.workflowId : undefined,
    runId: typeof body.runId === 'string' ? body.runId : undefined,
    stepExecutionId: typeof body.stepExecutionId === 'string' ? body.stepExecutionId : undefined,
    agentRunId: typeof body.agentRunId === 'string' ? body.agentRunId : undefined,
    idempotencyKey: typeof body.idempotencyKey === 'string' ? body.idempotencyKey : undefined,
    status: typeof body.status === 'string' ? body.status : undefined,
    compatibilityProfile: typeof body.compatibilityProfile === 'string' ? body.compatibilityProfile : undefined,
    providerProfileId: typeof body.providerProfileId === 'string' ? body.providerProfileId : undefined,
    providerLeaseRef: typeof body.providerLeaseRef === 'string' ? body.providerLeaseRef : undefined,
    credentialGeneration: typeof body.credentialGeneration === 'number' ? body.credentialGeneration : undefined,
    hostBindingRef: typeof body.hostBindingRef === 'string' ? body.hostBindingRef : undefined,
    hostLeaseRef: typeof body.hostLeaseRef === 'string' ? body.hostLeaseRef : undefined,
    hostMode: typeof body.hostMode === 'string' ? body.hostMode : undefined,
    executionProfileRef: typeof body.executionProfileRef === 'string' ? body.executionProfileRef : undefined,
    launchPolicyRef: typeof body.launchPolicyRef === 'string' ? body.launchPolicyRef : undefined,
    effectiveLaunchSnapshotRef: typeof body.effectiveLaunchSnapshotRef === 'string' ? body.effectiveLaunchSnapshotRef : undefined,
    providerSessionRef: typeof body.providerSessionRef === 'string' ? body.providerSessionRef : undefined,
    omnigentHostRef: typeof body.omnigentHostRef === 'string' ? body.omnigentHostRef : undefined,
    omnigentRunnerRef: typeof body.omnigentRunnerRef === 'string' ? body.omnigentRunnerRef : undefined,
    firstMessageState: typeof body.firstMessageState === 'string' ? body.firstMessageState : undefined,
    compatibilityDiagnostics: body.compatibilityDiagnostics && typeof body.compatibilityDiagnostics === 'object'
      ? body.compatibilityDiagnostics as Record<string, unknown>
      : undefined,
    initialRetrieval: body.initialRetrieval && typeof body.initialRetrieval === 'object'
      ? body.initialRetrieval as Record<string, unknown>
      : undefined,
    capabilities: body.capabilities && typeof body.capabilities === 'object'
      ? Object.fromEntries(Object.entries(body.capabilities).filter((entry): entry is [string, boolean] => typeof entry[1] === 'boolean'))
      : {},
  };
}

type BridgeEventsPage = z.infer<typeof BridgeSessionEventsPageSchema>;
type BridgeRetentionGap = z.infer<typeof BridgeRetentionGapSchema>;

/** Events per bridge history read: the newest page, each earlier page and each catch-up read. */
const BRIDGE_EVENT_PAGE_LIMIT = 200;

/**
 * Read one page of bridge events: those after a sequence, or with `tail` the
 * newest ones (below `before` when given). Null when the session is unknown.
 */
async function fetchBridgeSessionEventsPage(
  apiBase: string,
  bridgeSessionId: string,
  position: { after: number } | { tail: true; before?: number | undefined },
  signal?: AbortSignal,
): Promise<BridgeEventsPage | null> {
  const query = new URLSearchParams({ limit: String(BRIDGE_EVENT_PAGE_LIMIT) });
  if ('after' in position) {
    query.set('after', String(position.after));
  } else {
    query.set('tail', 'true');
    if (position.before != null) query.set('before', String(position.before));
  }
  let resp: Response;
  try {
    resp = await fetchApiResponse(
      `${bridgeSessionRoute(apiBase, bridgeSessionId, 'events')}?${query.toString()}`,
      { credentials: 'include', ...(signal ? { signal } : {}) },
      observabilityRequestMessage,
    );
  } catch (error) {
    if (getErrorStatus(error) === 404) return null;
    throw error;
  }
  return BridgeSessionEventsPageSchema.parse(await resp.json());
}

async function fetchStepLedger(stepsHref: string): Promise<z.infer<typeof StepLedgerSnapshotSchema>> {
  const resp = await fetchApiResponse(stepsHref, { credentials: 'include' }, `Steps (${stepsHref})`);
  return StepLedgerSnapshotSchema.parse(await resp.json());
}

async function fetchCheckpointBranches(
  apiBase: string,
  workflowId: string,
): Promise<z.infer<typeof CheckpointBranchListSchema>> {
  const resp = await fetchApiResponse(
    `${apiBase}/executions/${encodeURIComponent(workflowId)}/checkpoint-branches`,
    { credentials: 'include' },
    'Checkpoint branches',
  );
  return CheckpointBranchListSchema.parse(await resp.json());
}

async function fetchCheckpointBranchTurns(
  apiBase: string,
  workflowId: string,
  branchId: string,
): Promise<z.infer<typeof CheckpointBranchTurnListSchema>> {
  const resp = await fetchApiResponse(
    `${apiBase}/executions/${encodeURIComponent(workflowId)}/checkpoint-branches/${encodeURIComponent(branchId)}/turns`,
    { credentials: 'include' },
    'Branch turns',
  );
  return CheckpointBranchTurnListSchema.parse(await resp.json());
}

const TERMINAL_RUN_STATUSES = new Set([
  'completed',
  'no_commit',
  'failed',
  'canceled',
  'cancelled',
  'timed_out',
]);

function isExecutionTerminal(
  execution: z.infer<typeof ExecutionDetailSchema> | null | undefined,
): boolean {
  if (!execution) {
    return false;
  }
  const lifecycleState = (execution.rawState || execution.state || execution.status || '').toLowerCase();
  const temporalStatus = (execution.temporalStatus || execution.closeStatus || '').toLowerCase();
  return Boolean(
    execution.closedAt ||
      TERMINAL_STATES.has(lifecycleState) ||
      TERMINAL_RUN_STATUSES.has(lifecycleState) ||
      TERMINAL_RUN_STATUSES.has(temporalStatus),
  );
}

export function workflowEvidenceStaleTime({
  detailPoll,
}: {
  isTerminal: boolean;
  detailPoll: number;
}): number {
  return Math.max(detailPoll, 5000);
}

export function workflowDetailQueryOptions({
  apiBase,
  workflowId,
  sourceTemporal,
  detailPoll,
}: {
  apiBase: string;
  workflowId: string | null | undefined;
  sourceTemporal: boolean;
  detailPoll: number;
}) {
  const encodedWorkflowId = workflowId ? encodeURIComponent(workflowId) : null;
  return {
    queryKey: workflowDetailQueryKey(workflowId, sourceTemporal),
    enabled: Boolean(encodedWorkflowId),
    queryFn: async () => {
      if (!encodedWorkflowId) {
        throw new Error('Workflow ID is required.');
      }
      const suffix = sourceTemporal ? '?source=temporal' : '';
      const response = await fetchApiResponse(
        `${apiBase}/executions/${encodedWorkflowId}${suffix}`,
        undefined,
        'Failed to fetch workflow',
      );
      return ExecutionDetailSchema.parse(await response.json());
    },
    refetchInterval: (query: {
      state: { data: z.infer<typeof ExecutionDetailSchema> | undefined; error: unknown };
    }) => {
      // A missing or forbidden workflow stays that way, so polling would only
      // repeat the 4xx. Transient failures keep polling and the page recovers.
      if (query.state.error && !isTransientError(query.state.error)) return false;
      return !isExecutionTerminal(query.state.data) ? detailPoll : false;
    },
    staleTime: detailPoll,
  };
}

function usePageVisibility() {
  const [isVisible, setIsVisible] = useState(!document.hidden);

  useEffect(() => {
    const handleVisibilityChange = () => {
      setIsVisible(!document.hidden);
    };
    document.addEventListener('visibilitychange', handleVisibilityChange);
    return () => {
      document.removeEventListener('visibilitychange', handleVisibilityChange);
    };
  }, []);

  return isVisible;
}

type ObservabilityEvent = z.infer<typeof ObservabilityEventSchema>;
type SessionSnapshot = z.infer<typeof SessionSnapshotSchema>;
type TimelineStream = 'stdout' | 'stderr' | 'system' | 'session' | 'unknown';
export type TimelineRow = {
  id: string;
  text: string;
  stream: TimelineStream;
  kind: string | null;
  sequence: number | null;
  timestamp: string | null;
  sessionId: string | null;
  sessionEpoch: number | null;
  containerId: string | null;
  threadId: string | null;
  turnId: string | null;
  activeTurnId: string | null;
  metadata: Record<string, unknown>;
  rowType:
    | 'output'
    | 'system'
    | 'session'
    | 'approval'
    | 'publication'
    | 'boundary'
    | 'user'
    | 'assistant'
    | 'tool'
    | 'reasoning'
    | 'turn'
    | 'turn-failure'
    | 'fallback';
  /** Which line of its event this row shows, for an event split into lines. */
  lineIndex?: number;
  /** The event's whole text, on its first row: the chat view shows it unsplit. */
  eventText?: string;
};

function splitLogText(content: string): string[] {
  if (!content) return [];
  const normalized = content.endsWith('\n') ? content.slice(0, -1) : content;
  return normalized ? normalized.split('\n') : [];
}

function copyTextToClipboard(text: string): void {
  if (
    typeof navigator === 'undefined' ||
    !navigator.clipboard ||
    typeof navigator.clipboard.writeText !== 'function'
  ) {
    return;
  }
  try {
    const maybePromise = navigator.clipboard.writeText(text);
    if (maybePromise && typeof maybePromise.catch === 'function') {
      void maybePromise.catch(() => {});
    }
  } catch {
    // Ignore synchronous clipboard failures for now; the UI should stay stable.
  }
}

function parseArtifactToRows(content: string): TimelineRow[] {
  const lines = splitLogText(content);
  let currentStream: TimelineStream = 'unknown';

  return lines.map((line, i) => {
    if (line.startsWith('--- stdout ---')) currentStream = 'stdout';
    else if (line.startsWith('--- stderr ---')) currentStream = 'stderr';
    else if (line.startsWith('--- system ---')) currentStream = 'system';
    else if (line.startsWith('--- session ---')) currentStream = 'session';

    return {
      id: `artifact-${i}`,
      text: line,
      stream: currentStream,
      kind: null,
      sequence: null,
      timestamp: null,
      sessionId: null,
      sessionEpoch: null,
      containerId: null,
      threadId: null,
      turnId: null,
      activeTurnId: null,
      metadata: {},
      rowType: 'fallback',
    };
  });
}

const USER_MESSAGE_EVENT_KINDS = new Set(['user_message_submitted']);
const ASSISTANT_MESSAGE_EVENT_KINDS = new Set([
  'assistant_message_delta',
  'assistant_message_completed',
  'assistant_message',
]);
const TOOL_CALL_EVENT_KINDS = new Set([
  'tool_call_started',
  'tool_call_output',
  'tool_call_output_delta',
  'tool_call_completed',
  'tool_call_failed',
]);
const REASONING_EVENT_KINDS = new Set([
  'reasoning_started',
  'reasoning_delta',
  'reasoning_summary_delta',
  'reasoning',
]);
// Streamed fragments, which announce nothing on their own.
const STREAMED_FRAGMENT_EVENT_KINDS = new Set([
  'assistant_message_delta',
  'tool_call_output_delta',
  'reasoning_delta',
  'reasoning_summary_delta',
]);
// A bridge response's outcome ends its turn, which closes the streamed answer.
const TURN_BOUNDARY_EVENT_KINDS = new Set(['turn_started', 'turn_completed', 'response_completed']);
const TURN_FAILURE_EVENT_KINDS = new Set(['turn_failed', 'turn_interrupted', 'response_failed']);
const OPERATOR_ATTENTION_EVENT_KINDS = new Set([
  'approval_requested',
  'approval_resolved',
  'approval_granted',
  'approval_denied',
  'approval_unanswered',
  'intervention_requested',
  'intervention_resolved',
]);

export function classifyTimelineRow(event: ObservabilityEvent): TimelineRow['rowType'] {
  const kind = event.kind ?? '';
  if (kind === 'session_reset_boundary' || kind === 'session_cleared') {
    return 'boundary';
  }
  if (USER_MESSAGE_EVENT_KINDS.has(kind)) {
    return 'user';
  }
  if (ASSISTANT_MESSAGE_EVENT_KINDS.has(kind)) {
    return 'assistant';
  }
  if (TOOL_CALL_EVENT_KINDS.has(kind)) {
    return 'tool';
  }
  if (REASONING_EVENT_KINDS.has(kind)) {
    return 'reasoning';
  }
  if (TURN_FAILURE_EVENT_KINDS.has(kind)) {
    return 'turn-failure';
  }
  if (TURN_BOUNDARY_EVENT_KINDS.has(kind)) {
    return 'turn';
  }
  if (OPERATOR_ATTENTION_EVENT_KINDS.has(kind)) {
    return 'approval';
  }
  if (event.stream === 'system' || kind.startsWith('lifecycle_')) {
    return 'system';
  }
  if (event.stream === 'session') {
    if (kind.startsWith('approval_') || kind.startsWith('intervention_')) {
      return 'approval';
    }
    if (kind.endsWith('_published')) {
      return 'publication';
    }
    return 'session';
  }
  return 'output';
}

function eventToTimelineRows(event: ObservabilityEvent): TimelineRow[] {
  const stream = event.stream as TimelineStream;
  const rowType = classifyTimelineRow(event);
  const lines = splitLogText(event.text);
  const sourceLines = lines.length > 0 ? lines : [event.text];
  return sourceLines.map((line, index) => ({
    id: `${event.sequence}-${index}-${event.kind ?? 'event'}`,
    text: line,
    lineIndex: index,
    ...(index === 0 ? { eventText: event.text } : {}),
    stream,
    kind: event.kind ?? null,
    sequence: event.sequence,
    timestamp: event.timestamp ?? null,
    sessionId: event.session_id ?? null,
    sessionEpoch: event.session_epoch ?? null,
    containerId: event.container_id ?? null,
    threadId: event.thread_id ?? null,
    turnId: event.turn_id ?? null,
    activeTurnId: event.active_turn_id ?? null,
    metadata: event.metadata ?? {},
    rowType,
  }));
}

export function mapEventsToTimelineRows(
  payload: z.infer<typeof ObservabilityEventsResponseSchema> | null | undefined,
): TimelineRow[] {
  if (!payload) return [];
  return payload.events.flatMap((event) => eventToTimelineRows(event));
}

/**
 * The `before` cursor for the events page preceding these events, or null when
 * one has no positive sequence: the API cannot exclude those by sequence (the
 * artifact fallback numbers every chunk 0), so they would repeat on every page.
 */
function earlierEventsCursor(events: readonly ObservabilityEvent[]): number | null {
  let oldest: number | null = null;
  for (const event of events) {
    if (!(event.sequence > 0)) return null;
    if (oldest == null || event.sequence < oldest) oldest = event.sequence;
  }
  return oldest;
}

/**
 * The newest finite sequence among these events and `floor`. A loop, not
 * `Math.max(...)`: spreading a long history into arguments throws RangeError.
 */
function newestEventSequence(events: readonly ObservabilityEvent[], floor: number | null): number | null {
  let newest = floor;
  for (const event of events) {
    if (Number.isFinite(event.sequence) && (newest == null || event.sequence > newest)) newest = event.sequence;
  }
  return newest;
}

// The event index and every live reconnect fold into the visible timeline
// through this reducer: rows are keyed by their deterministic `id`
// (`<sequence>-<line>-<kind>`) so a re-delivered (duplicate) frontier collapses
// to one row, and the result is sorted by sequence so an out-of-order (reordered)
// delivery still renders monotonically. This is the production dedup/order the
// Workflow Detail client relies on to absorb the transport faults the fault lab
// injects; it is exported so tests can assert the real normalization result
// rather than re-deriving it.
export function mergeObservabilityTimelineRows(
  previous: TimelineRow[],
  incoming: TimelineRow[],
): TimelineRow[] {
  const rowsById = new Map(previous.map((row) => [row.id, row]));
  for (const row of incoming) {
    rowsById.set(row.id, row);
  }
  return Array.from(rowsById.values()).sort(
    (a, b) => (a.sequence ?? 0) - (b.sequence ?? 0),
  );
}

function timelineRowsToObservabilityRows(rows: TimelineRow[]): RunObservabilityEventRow[] {
  return rows
    .filter((row) => (
      // One chat row per event, with its whole text: a fragment's line breaks
      // and spacing are part of the transcript.
      !(row.lineIndex && row.lineIndex > 0)
      && row.rowType !== 'fallback'
      && row.rowType !== 'output'
      && (
        row.rowType !== 'system'
        || row.kind?.startsWith('lifecycle.')
        || row.kind?.startsWith('lifecycle_')
      )
    ))
    .map((row) => ({
      id: row.id,
      runId: null,
      agentRunId: null,
      sequence: row.sequence,
      timestamp: row.timestamp,
      stream: row.stream,
      text: row.eventText ?? row.text,
      kind: row.kind?.startsWith('lifecycle_')
        ? `lifecycle.${row.kind.slice('lifecycle_'.length)}`
        : row.kind,
      sessionId: row.sessionId,
      sessionEpoch: row.sessionEpoch,
      turnId: row.turnId,
      activeTurnId: row.activeTurnId,
      metadata: row.metadata,
    }));
}

function optimisticMessagesToChatSeeds(
  agentRunId: string,
  messages: OptimisticChatSessionMessage[],
): OptimisticUserMessage[] {
  return messages.map((message) => ({
    key: message.clientEventKey,
    agentRunId,
    text: message.message,
    sessionId: message.sessionId,
    sessionEpoch: message.sessionEpoch,
    timestamp: undefined,
  }));
}

export function reduceTimelineRowsToChatBlocks(
  rows: TimelineRow[],
  agentRunId = '',
  optimisticMessages: OptimisticChatSessionMessage[] = [],
): ProjectedChatBlock[] {
  return projectChatSessionBlocks(
    timelineRowsToObservabilityRows(rows),
    agentRunId,
    optimisticMessagesToChatSeeds(agentRunId, optimisticMessages),
  ).blocks;
}

function deriveSessionSnapshotFromEvent(
  event: ObservabilityEvent,
  previous: SessionSnapshot | null,
): SessionSnapshot | null {
  if (!event.session_id || typeof event.session_epoch !== 'number') {
    return previous;
  }
  return {
    sessionId: event.session_id,
    sessionEpoch: event.session_epoch,
    containerId: event.container_id ?? previous?.containerId ?? '',
    threadId: event.thread_id ?? previous?.threadId ?? '',
    activeTurnId: event.active_turn_id ?? previous?.activeTurnId ?? null,
    status: previous?.status,
    latestSummaryRef: previous?.latestSummaryRef ?? null,
    latestCheckpointRef: previous?.latestCheckpointRef ?? null,
    latestControlEventRef: previous?.latestControlEventRef ?? null,
    latestResetBoundaryRef: previous?.latestResetBoundaryRef ?? null,
  };
}

function renderAnsiFragments(text: string): ReactNode {
  const fragments = Anser.ansiToJson(text, { json: true, remove_empty: true });
  if (fragments.length === 0) {
    return text;
  }
  return fragments.map((fragment, index) => {
    const style: Record<string, string> = {};
    const foreground = fragment.fg_truecolor || fragment.fg;
    const background = fragment.bg_truecolor || fragment.bg;
    // Anser reports colors as "r, g, b" component lists.
    if (foreground) {
      style.color = `rgb(${foreground})`;
    }
    if (background) {
      style.backgroundColor = `rgb(${background})`;
    }
    if (fragment.decorations.includes('bold')) {
      style.fontWeight = '700';
    }
    if (fragment.decorations.includes('italic')) {
      style.fontStyle = 'italic';
    }
    const textDecoration = [
      fragment.decorations.includes('underline') ? 'underline' : null,
      fragment.decorations.includes('strikethrough') ? 'line-through' : null,
    ]
      .filter(Boolean)
      .join(' ');
    if (textDecoration) {
      style.textDecoration = textDecoration;
    }
    return (
      <span key={`${fragment.content}-${index}`} data-ansi-fragment="true" style={style}>
        {fragment.content}
      </span>
    );
  });
}

// Both log viewers convert ANSI escapes into styled React text nodes; raw
// escapes never reach the page and no HTML is injected.
function renderTimelineRowText(row: TimelineRow): ReactNode {
  if (row.stream === 'stdout' || row.stream === 'stderr') {
    return renderAnsiFragments(row.text);
  }
  return row.text;
}

function getTimelineRowTreatmentLabel(row: TimelineRow): string | null {
  if (row.rowType === 'user') {
    return 'User turn';
  }
  if (row.rowType === 'assistant') {
    return 'Assistant output';
  }
  if (row.rowType === 'tool') {
    if (row.kind === 'tool_call_failed') return 'Tool failed';
    if (row.kind === 'tool_call_completed') return 'Tool completed';
    if (row.kind === 'tool_call_output' || row.kind === 'tool_call_output_delta') return 'Tool output';
    return 'Tool call';
  }
  if (row.rowType === 'reasoning') {
    return 'Reasoning';
  }
  if (row.rowType === 'approval') {
    return row.kind?.startsWith('intervention_') ? 'Operator intervention' : 'Operator approval';
  }
  if (row.rowType === 'turn-failure') {
    return row.kind === 'turn_interrupted' ? 'Turn interrupted' : 'Turn failed';
  }
  if (row.rowType === 'turn') {
    return row.kind === 'turn_started' ? 'Turn started' : 'Turn completed';
  }
  return null;
}

function getCopyableRowText(row: TimelineRow): string {
  if (row.stream === 'stdout' || row.stream === 'stderr') {
    return Anser.ansiToText(row.text, { remove_empty: true });
  }
  return row.text;
}

type TimelineArtifactLink = {
  key: string;
  label: string;
  href: string;
};

function TimelineArtifactLinks({ links }: { links: TimelineArtifactLink[] }): ReactNode {
  if (links.length === 0) {
    return null;
  }

  return (
    <div className="live-logs-artifact-links">
      {links.map((link) => (
        <a
          key={link.key}
          className="live-logs-artifact-link"
          href={link.href}
          target="_blank"
          rel="noreferrer"
          aria-label={link.label}
        >
          {link.label}
        </a>
      ))}
    </div>
  );
}

function coerceArtifactRef(value: unknown): string | null {
  if (typeof value === 'string') {
    const normalized = value.trim();
    return normalized || null;
  }
  if (value && typeof value === 'object') {
    const candidate = (value as { artifactRef?: unknown; artifact_id?: unknown; artifactId?: unknown }).artifactRef
      ?? (value as { artifactRef?: unknown; artifact_id?: unknown; artifactId?: unknown }).artifact_id
      ?? (value as { artifactRef?: unknown; artifact_id?: unknown; artifactId?: unknown }).artifactId;
    if (typeof candidate === 'string') {
      const normalized = candidate.trim();
      return normalized || null;
    }
  }
  return null;
}

function buildArtifactDownloadHref(apiBase: string, artifactId: string): string {
  return joinApiBasePath(apiBase, `/artifacts/${encodeURIComponent(artifactId)}/download`);
}

function artifactDownloadHref(
  apiBase: string,
  artifact: z.infer<typeof ArtifactSummarySchema>,
  options: { preferMoonMindEndpoint?: boolean } = {},
): string {
  if (!options.preferMoonMindEndpoint && artifact.downloadUrl) {
    return artifact.downloadUrl;
  }
  return buildArtifactDownloadHref(apiBase, artifact.artifactId);
}

function reportOpenHref(
  apiBase: string,
  artifact: z.infer<typeof ArtifactSummarySchema>,
): string {
  const defaultReadArtifactId = artifact.defaultReadRef?.artifactId;
  if (defaultReadArtifactId) {
    return buildArtifactDownloadHref(apiBase, defaultReadArtifactId);
  }
  return artifactDownloadHref(apiBase, artifact);
}

function metadataString(metadata: Record<string, unknown>, ...keys: string[]): string {
  for (const key of keys) {
    const value = metadata[key];
    if (typeof value === 'string') {
      const normalized = value.trim();
      if (normalized) {
        return normalized;
      }
    }
  }
  return '';
}

function metadataStrings(metadata: Record<string, unknown>, ...keys: string[]): string {
  return keys
    .map((key) => {
      const value = metadata[key];
      return typeof value === 'string' ? value.trim() : '';
    })
    .filter(Boolean)
    .join(' ');
}

function artifactReportLinkType(
  artifact: z.infer<typeof ArtifactSummarySchema>,
): string | null {
  return artifact.links.find((link) => link.linkType.startsWith('report.'))?.linkType ?? null;
}

function artifactReportLinkLabel(
  artifact: z.infer<typeof ArtifactSummarySchema>,
): string {
  return artifact.links.find((link) => link.linkType.startsWith('report.'))?.label || '';
}

function reportArtifactTitle(artifact: z.infer<typeof ArtifactSummarySchema>): string {
  return (
    metadataString(artifact.metadata, 'title', 'name') ||
    artifactReportLinkLabel(artifact) ||
    artifact.artifactId
  );
}

function reportViewerLabel(artifact: z.infer<typeof ArtifactSummarySchema>): string {
  const renderHint = metadataString(artifact.metadata, 'render_hint', 'renderHint').toLowerCase();
  if (renderHint) return renderHint;
  const contentType = String(artifact.contentType || '').toLowerCase();
  if (contentType.includes('markdown')) return 'markdown';
  if (contentType.includes('json')) return 'json';
  if (contentType.startsWith('text/x-diff')) return 'diff';
  if (contentType.startsWith('text/')) return 'text';
  if (contentType.startsWith('image/')) return 'image';
  if (contentType.includes('pdf')) return 'pdf';
  return 'download';
}

function relatedReportArtifacts(
  artifacts: z.infer<typeof ArtifactSummarySchema>[],
): z.infer<typeof ArtifactSummarySchema>[] {
  const relatedTypes = new Set(['report.summary', 'report.structured', 'report.evidence']);
  return artifacts.filter((artifact) => {
    const linkType = artifactReportLinkType(artifact);
    return linkType ? relatedTypes.has(linkType) : false;
  });
}

type InputImageArtifact = {
  artifact: z.infer<typeof ArtifactSummarySchema>;
  targetKey: string;
  targetLabel: string;
  filename: string;
};

function inputImageArtifactFrom(artifact: z.infer<typeof ArtifactSummarySchema>): InputImageArtifact | null {
  const contentType = String(artifact.contentType || '').trim().toLowerCase();
  if (!contentType.startsWith('image/')) {
    return null;
  }
  const metadata = artifact.metadata || {};
  const source = metadataString(metadata, 'source');
  if (
    source !== 'workflow-console-objective-attachment' &&
    source !== 'workflow-console-step-attachment'
  ) {
    return null;
  }

  const target = metadataString(metadata, 'target', 'targetKind', 'target_kind').toLowerCase();
  if (target === 'objective') {
    return {
      artifact,
      targetKey: 'objective',
      targetLabel: 'Objective',
      filename: metadataString(metadata, 'filename', 'name', 'label') || artifact.artifactId,
    };
  }

  if (source === 'workflow-console-step-attachment') {
    const stepLabel = metadataString(metadata, 'stepLabel', 'step_label');
    if (!stepLabel) {
      return null;
    }
    return {
      artifact,
      targetKey: `step:${stepLabel}`,
      targetLabel: stepLabel,
      filename: metadataString(metadata, 'filename', 'name', 'label') || artifact.artifactId,
    };
  }

  return null;
}

function InputImagesSection({
  artifacts,
  apiBase,
}: {
  artifacts: z.infer<typeof ArtifactSummarySchema>[];
  apiBase: string;
}) {
  const [failedPreviewIds, setFailedPreviewIds] = useState<Record<string, boolean>>({});
  const inputImages = artifacts
    .map((artifact) => inputImageArtifactFrom(artifact))
    .filter((item): item is InputImageArtifact => item !== null);

  if (inputImages.length === 0) {
    return null;
  }

  const groups = Object.values(
    inputImages.reduce<Record<string, { key: string; label: string; items: InputImageArtifact[] }>>(
      (acc, item) => {
        const group =
          acc[item.targetKey] ||
          (acc[item.targetKey] = { key: item.targetKey, label: item.targetLabel, items: [] });
        group.items.push(item);
        return acc;
      },
      {},
    ),
  );

  return (
    <section className="stack">
      <h3>Input Images</h3>
      <p className="small">
        Images are grouped by the persisted workflow target from the execution snapshot.
      </p>
      <div className="queue-step-attachments">
        {groups.map((group) => (
          <div key={group.key} className="queue-attachment-target">
            <h4>{group.label}</h4>
            <ul className="list queue-step-attachments-list">
              {group.items.map(({ artifact, filename }) => {
                const href = artifactDownloadHref(apiBase, artifact, {
                  preferMoonMindEndpoint: true,
                });
                const failed = Boolean(failedPreviewIds[artifact.artifactId]);
                return (
                  <li key={artifact.artifactId}>
                    <span>
                      <strong>{filename}</strong>{' '}
                      <span className="small">
                        {`${artifact.contentType || 'image'}, ${formatBytes(artifact.sizeBytes)}`}
                      </span>
                    </span>
                    {!failed ? (
                      <AttachmentImagePreview
                        filename={filename}
                        contentType={artifact.contentType}
                        href={href}
                        download={filename}
                        detail={`${group.label} · ${artifact.contentType || 'image'}, ${formatBytes(artifact.sizeBytes)}`}
                        onPreviewError={() =>
                          setFailedPreviewIds((current) => ({
                            ...current,
                            [artifact.artifactId]: true,
                          }))
                        }
                      />
                    ) : (
                      <p className="small notice error">
                        {`${group.label}: Preview unavailable for ${filename}. Attachment metadata remains available.`}
                      </p>
                    )}
                    <a
                      className="mm-button mm-button--secondary"
                      href={href}
                      download={filename}
                    >
                      Download
                    </a>
                  </li>
                );
              })}
            </ul>
          </div>
        ))}
      </div>
    </section>
  );
}

function ReportPresentationSection({
  primaryReport,
  relatedArtifacts,
  apiBase,
}: {
  primaryReport: z.infer<typeof ArtifactSummarySchema> | null;
  relatedArtifacts: z.infer<typeof ArtifactSummarySchema>[];
  apiBase: string;
}) {
  if (!primaryReport) {
    return null;
  }

  const reportType = metadataString(primaryReport.metadata, 'report_type', 'reportType');
  const reportScope = metadataString(primaryReport.metadata, 'report_scope', 'reportScope');

  return (
    <section className="stack td-report-region td-evidence-region">
      <div>
        <h3>Report</h3>
        <p className="small">
          Canonical final report selected from server report artifact linkage.
        </p>
      </div>
      <div className="td-evidence-slab stack">
        <div className="grid-2">
          <Card label="Title">{reportArtifactTitle(primaryReport)}</Card>
          <Card label="Viewer">{reportViewerLabel(primaryReport)}</Card>
          {reportType ? <Card label="Report Type">{reportType}</Card> : null}
          {reportScope ? <Card label="Report Scope">{reportScope}</Card> : null}
        </div>
        <div className="actions">
          <a
            className="mm-button mm-button--secondary"
            href={reportOpenHref(apiBase, primaryReport)}
            title="Open report"
          >
            Open report
          </a>
        </div>
      </div>
      {relatedArtifacts.length > 0 ? (
        <div className="stack">
          <h4>Related Report Content</h4>
          <div className="queue-table-wrapper td-evidence-slab" data-layout="table">
            <table>
              <thead>
                <tr>
                  <th>Content</th>
                  <th>Type</th>
                  <th>Viewer</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {relatedArtifacts.map((artifact) => (
                  <tr key={artifact.artifactId}>
                    <td>{reportArtifactTitle(artifact)}</td>
                    <td>{artifactReportLinkType(artifact) || 'report'}</td>
                    <td>{reportViewerLabel(artifact)}</td>
                    <td>
                      <a
                        className="mm-button mm-button--secondary"
                        href={reportOpenHref(apiBase, artifact)}
                        title={`Open ${artifactReportLinkLabel(artifact) || 'report content'}`}
                      >
                        Open {artifactReportLinkLabel(artifact) || 'content'}
                      </a>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      ) : null}
    </section>
  );
}

function buildTimelineArtifactLinks(row: TimelineRow, apiBase: string): TimelineArtifactLink[] {
  const links: TimelineArtifactLink[] = [];
  const seen = new Set<string>();
  const addLink = (label: string, value: unknown) => {
    const artifactId = coerceArtifactRef(value);
    if (!artifactId) return;
    const key = `${label}:${artifactId}`;
    if (seen.has(key)) return;
    seen.add(key);
    links.push({
      key,
      label,
      href: buildArtifactDownloadHref(apiBase, artifactId),
    });
  };

  if (row.kind === 'summary_published') {
    addLink('Open summary artifact', row.metadata?.summaryRef ?? row.metadata?.artifactRef);
  }
  if (row.kind === 'checkpoint_published') {
    addLink('Open checkpoint artifact', row.metadata?.checkpointRef ?? row.metadata?.artifactRef);
  }
  if (row.kind === 'session_cleared' || row.kind === 'session_reset_boundary') {
    addLink(
      'Open control event artifact',
      row.metadata?.controlEventRef ?? (row.kind === 'session_cleared' ? row.metadata?.artifactRef : null),
    );
    addLink(
      'Open reset boundary artifact',
      row.metadata?.resetBoundaryRef ?? (row.kind === 'session_reset_boundary' ? row.metadata?.artifactRef : null),
    );
  }
  if (row.metadata?.terminalStatus) {
    addLink('Open diagnostics', row.metadata?.diagnosticsRef);
    addLink('Open capture manifest', row.metadata?.captureManifestRef);
    addLink('Open initial snapshot', row.metadata?.initialSnapshotRef);
    addLink('Open final snapshot', row.metadata?.finalSnapshotRef);
    addLink('Open raw events', row.metadata?.rawEventsRef);
    addLink('Open normalized events', row.metadata?.normalizedEventsRef);
    addLink('Open external state', row.metadata?.externalStateRef);
  }

  return links;
}

function renderTimelineRow(
  row: TimelineRow,
  wrapLines: boolean,
  timelineViewerEnabled: boolean,
  apiBase: string,
): ReactNode {
  const rowClasses = [
    'live-logs-row',
    `live-logs-row-${row.rowType}`,
    `live-logs-stream-${row.stream}`,
    wrapLines ? 'is-wrapped' : 'is-unwrapped',
  ].join(' ');
  const artifactLinks = timelineViewerEnabled ? buildTimelineArtifactLinks(row, apiBase) : [];

  if (timelineViewerEnabled && row.rowType === 'boundary') {
    return (
      <div
        key={row.id}
        className={rowClasses}
      >
        <div className="live-logs-boundary-label">Session reset boundary</div>
        <div
          className="live-logs-row-text"
          data-stream={row.stream}
          data-kind={row.kind ?? undefined}
          data-row-type={row.rowType}
        >
          {row.text}
        </div>
        <TimelineArtifactLinks links={artifactLinks} />
      </div>
    );
  }

  return (
    <div
      key={row.id}
      className={rowClasses}
    >
      {timelineViewerEnabled && (row.kind || getTimelineRowTreatmentLabel(row)) ? (
        <div className="live-logs-row-heading">
          {getTimelineRowTreatmentLabel(row) ? (
            <span className="live-logs-treatment-label">{getTimelineRowTreatmentLabel(row)}</span>
          ) : null}
          {row.kind ? (
            <span className="live-logs-kind-chip">{row.kind.replaceAll('_', ' ')}</span>
          ) : null}
        </div>
      ) : null}
      <div
        className="live-logs-row-text"
        data-stream={row.stream}
        data-kind={row.kind ?? undefined}
        data-row-type={row.rowType}
      >
        {renderTimelineRowText(row)}
      </div>
      <TimelineArtifactLinks links={artifactLinks} />
    </div>
  );
}

function chatBlockLabel(block: ProjectedChatBlock): string {
  if (block.kind === 'user') return 'User';
  if (block.kind === 'assistant') return 'Assistant';
  if (block.kind === 'tool') return 'Tool';
  if (block.kind === 'reasoning') return 'Reasoning';
  if (block.kind === 'approval') return 'Approval';
  if (block.kind === 'boundary') return 'Session boundary';
  if (block.kind === 'error') return 'Error';
  if (block.kind === 'system') return 'System';
  return 'Status';
}

function chatBlockKindLabel(block: ProjectedChatBlock): string | null {
  const kind = chatBlockSourceKind(block)
    ?? (typeof block.status === 'string'
      ? block.status
      : null);
  return kind ? kind.replaceAll('_', ' ') : null;
}

function chatBlockStatus(block: ProjectedChatBlock): string {
  return block.status || chatBlockSourceKind(block) || block.kind;
}

function chatBlockRowType(block: ProjectedChatBlock): string {
  const sourceKind = chatBlockSourceKind(block);
  if (sourceKind && sourceKind.endsWith('_published')) return 'publication';
  if (sourceKind === 'turn_started' || sourceKind === 'turn_completed') return 'turn';
  if (sourceKind === 'turn_failed' || sourceKind === 'turn_interrupted') return 'turn-failure';
  return block.kind;
}

function chatBlockSourceKind(block: ProjectedChatBlock): string | null {
  if (typeof block.metadata?.sourceKind === 'string') {
    return block.metadata.sourceKind;
  }
  for (const eventId of block.sourceEventIds) {
    const seqMatch = eventId.match(/:seq:\d+:([^:]+)$/);
    if (seqMatch?.[1]) return seqMatch[1];
    const kindMatch = eventId.match(/^[^:]+:([^:]+):/);
    if (kindMatch?.[1] && kindMatch[1] !== 'seq') return kindMatch[1];
  }
  return null;
}

function chatBlockArtifactLinks(block: ProjectedChatBlock, apiBase: string): TimelineArtifactLink[] {
  const metadata = block.metadata ?? {};
  const sourceKind = chatBlockSourceKind(block);
  const links: TimelineArtifactLink[] = [];
  const seen = new Set<string>();
  const addLink = (label: string, value: unknown) => {
    const artifactId = coerceArtifactRef(value);
    if (!artifactId) return;
    const key = `${label}:${artifactId}`;
    if (seen.has(key)) return;
    seen.add(key);
    links.push({
      key,
      label,
      href: buildArtifactDownloadHref(apiBase, artifactId),
    });
  };

  if (sourceKind === 'summary_published') {
    addLink('Open summary artifact', metadata.summaryRef ?? metadata.artifactRef);
  }
  if (sourceKind === 'checkpoint_published') {
    addLink('Open checkpoint artifact', metadata.checkpointRef ?? metadata.artifactRef);
  }
  if (sourceKind === 'session_cleared' || sourceKind === 'session_reset_boundary') {
    addLink(
      'Open control event artifact',
      metadata.controlEventRef ?? (sourceKind === 'session_cleared' ? metadata.artifactRef : null),
    );
    addLink(
      'Open reset boundary artifact',
      metadata.resetBoundaryRef ?? (sourceKind === 'session_reset_boundary' ? metadata.artifactRef : null),
    );
  }
  if (sourceKind?.startsWith('lifecycle.')) {
    addLink('Open diagnostics', metadata.diagnosticsRef);
  }
  if (metadata.terminalStatus) {
    addLink('Open diagnostics', metadata.diagnosticsRef);
    addLink('Open capture manifest', metadata.captureManifestRef);
    addLink('Open initial snapshot', metadata.initialSnapshotRef);
    addLink('Open final snapshot', metadata.finalSnapshotRef);
    addLink('Open raw events', metadata.rawEventsRef);
    addLink('Open normalized events', metadata.normalizedEventsRef);
    addLink('Open external state', metadata.externalStateRef);
  }

  return links;
}

/** Marks text shown from a stored preview, which may miss spacing or later text. */
function LossyPreviewChip({ block }: { block: ProjectedChatBlock }) {
  if (block.metadata?.lossyPreview !== true) return null;
  return (
    <span
      className="chat-session-kind-chip chat-session-lossy-chip"
      data-lossy-preview="true"
      title="Shown from a stored preview: spacing and text past its length may be missing."
    >
      preview only
    </span>
  );
}

function renderChatBlock(block: ProjectedChatBlock, wrapLines: boolean, apiBase: string, resources: BridgeResource[] = []): ReactNode {
  const className = [
    'chat-session-block',
    `chat-session-block-${block.kind}`,
    wrapLines ? 'is-wrapped' : 'is-unwrapped',
  ].join(' ');
  const roleLabel = chatBlockLabel(block);
  const kindLabel = chatBlockKindLabel(block);
  const displayKindLabel = kindLabel && kindLabel.toLowerCase() !== roleLabel.toLowerCase() ? kindLabel : null;
  const artifactLinks = chatBlockArtifactLinks(block, apiBase);

  if (block.kind === 'tool') {
    return (
      <div key={block.id} className={className} data-chat-block-type="tool" data-call-id={block.callId}>
        <div className="chat-session-block-heading">
          <span className="chat-session-role-label">{roleLabel}</span>
          <span className={`chat-session-status-chip chat-session-status-${chatBlockStatus(block)}`}>
            {chatBlockStatus(block)}
          </span>
          {block.toolName ? <span className="chat-session-kind-chip">{block.toolName}</span> : null}
          {displayKindLabel && displayKindLabel !== block.toolName ? (
            <span className="chat-session-kind-chip">{displayKindLabel}</span>
          ) : null}
          <LossyPreviewChip block={block} />
        </div>
        <div
          className="chat-session-block-text"
          data-kind={chatBlockSourceKind(block) ?? undefined}
          data-row-type="tool"
        >
          {block.text || block.toolName || 'Tool call'}
        </div>
        <TimelineArtifactLinks links={artifactLinks} />
        <ContextualBridgeResourceLinks apiBase={apiBase} block={block} resources={resources} />
      </div>
    );
  }

  if (block.kind === 'approval') {
    return (
      <div key={block.id} className={className} data-chat-block-type="approval">
        <div className="chat-session-block-heading">
          <span className="chat-session-role-label">{roleLabel}</span>
          <span className={`chat-session-status-chip chat-session-status-${chatBlockStatus(block)}`}>
            {chatBlockStatus(block)}
          </span>
          {displayKindLabel ? <span className="chat-session-kind-chip">{displayKindLabel}</span> : null}
        </div>
        <div
          className="chat-session-block-text"
          data-kind={chatBlockSourceKind(block) ?? undefined}
          data-row-type="approval"
        >
          {block.text}
        </div>
        <TimelineArtifactLinks links={artifactLinks} />
      </div>
    );
  }

  return (
    <div key={block.id} className={className} data-chat-block-type={block.kind}>
      <div className="chat-session-block-heading">
        <span className="chat-session-role-label">{roleLabel}</span>
        {block.sourceEventIds.length === 0 ? <span className="chat-session-kind-chip">pending</span> : null}
        {displayKindLabel ? <span className="chat-session-kind-chip">{displayKindLabel}</span> : null}
        <LossyPreviewChip block={block} />
      </div>
      <div
        className="chat-session-block-text"
        data-kind={chatBlockSourceKind(block) ?? undefined}
        data-row-type={chatBlockRowType(block)}
      >
        {block.text}
      </div>
      <TimelineArtifactLinks links={artifactLinks} />
      <ContextualBridgeResourceLinks apiBase={apiBase} block={block} resources={resources} />
    </div>
  );
}

function ChatSessionView({
  apiBase,
  chatBlocks,
  rows,
  wrapLines,
  resources = [],
  liveAnnouncement,
}: {
  apiBase: string;
  chatBlocks: ProjectedChatBlock[];
  rows: TimelineRow[];
  wrapLines: boolean;
  resources?: BridgeResource[];
  liveAnnouncement?: string | undefined;
}) {
  const hasFallbackRows = rows.some((row) => row.rowType === 'fallback' || row.rowType === 'output');
  return (
    <div className="chat-session-view" aria-label="Chat session projection">
      {liveAnnouncement ? <div className="sr-only" aria-live="polite" aria-atomic="true">{liveAnnouncement}</div> : null}
      <div className="chat-session-header">
        <div>
          <h3>Chat Session</h3>
          <p className="small">Messages, tools, approvals, status, and session boundaries.</p>
        </div>
        {hasFallbackRows ? (
          <span className="chat-session-fallback-chip">Raw history fallback active</span>
        ) : null}
      </div>
      {chatBlocks.length === 0 ? (
        <div className="chat-session-empty">
          Structured chat projection is unavailable for these rows. Use Raw Timeline for durable history.
        </div>
      ) : (
        <div
          className="chat-session-blocks"
          data-testid="chat-session-blocks"
        >
          <Virtuoso
            style={{ height: 'min(480px, 62vh)' }}
            data={chatBlocks}
            followOutput={(atBottom) => atBottom ? 'smooth' : false}
            computeItemKey={(index, block) => `${block.id}:${index}`}
            itemContent={(index, block) => renderChatBlock({ ...block, id: `${block.id}:${index}` }, wrapLines, apiBase, resources)}
          />
        </div>
      )}
    </div>
  );
}

type AgentRunRouteTemplates = {
  observabilitySummary?: string | undefined;
  observabilityEvents?: string | undefined;
  logsStream?: string | undefined;
  logsStdout?: string | undefined;
  logsStderr?: string | undefined;
  logsMerged?: string | undefined;
  diagnostics?: string | undefined;
  artifactSession?: string | undefined;
  artifactSessionControl?: string | undefined;
  sessionResources?: string | undefined;
};

function readAgentRunRouteTemplates(config: DashboardConfig | undefined): AgentRunRouteTemplates {
  const sourceRoutes = config?.sources?.agentRuns;
  return {
    observabilitySummary: sourceRoutes?.observabilitySummary,
    observabilityEvents: sourceRoutes?.observabilityEvents,
    logsStream: sourceRoutes?.logsStream,
    logsStdout: sourceRoutes?.logsStdout,
    logsStderr: sourceRoutes?.logsStderr,
    logsMerged: sourceRoutes?.logsMerged,
    diagnostics: sourceRoutes?.diagnostics,
    artifactSession: sourceRoutes?.artifactSession,
    artifactSessionControl: sourceRoutes?.artifactSessionControl,
    sessionResources: sourceRoutes?.sessionResources,
  };
}

function formatStepToolLabel(tool: z.infer<typeof StepLedgerToolSchema>): string {
  const name = String(tool.name || '').trim();
  const type = String(tool.type || '').trim();
  if (name) return name;
  if (type) return type;
  return 'unknown';
}

function formatStepLastError(lastError: unknown): string | null {
  if (!lastError) return null;
  if (typeof lastError === 'string') return lastError;
  if (typeof lastError === 'object') {
    const candidate = (lastError as { summary?: unknown; message?: unknown }).summary
      ?? (lastError as { summary?: unknown; message?: unknown }).message;
    return candidate ? String(candidate) : JSON.stringify(lastError);
  }
  return String(lastError);
}

// MoonLadderStudios/MoonMind#1130: honest provider-wait timing labels.
// Queue position renders only from an ordered snapshot, cooldown only from
// an authoritative deadline, next-check timing labeled as such — never a
// promised start time or an ETA derived from active-count arithmetic.
export function formatProviderWaitTiming(input: {
  queuePosition?: number | null;
  queueOrdered?: boolean;
  queueFresh?: boolean;
  cooldownUntil?: string | null;
  nextCheck?: string | null;
}): { queueLabel: string | null; cooldownLabel: string | null; nextCheckLabel: string | null } {
  const position = input.queuePosition;
  const queueLabel =
    input.queueOrdered && input.queueFresh && typeof position === 'number' && position > 0
      ? `Queue position ${position} (ordered snapshot)`
      : null;
  const deadline = (input.cooldownUntil ?? '').trim();
  const cooldownLabel = deadline ? `Cooldown until ${deadline}` : null;
  const check = (input.nextCheck ?? '').trim();
  const nextCheckLabel = check ? `Next check ${check} (not a promised start time)` : null;
  return { queueLabel, cooldownLabel, nextCheckLabel };
}

export function parseProviderQueuePosition(waitingReason: string | null | undefined): number | null {
  if (!waitingReason) return null;
  const match = /queue_position=(\d+)/.exec(waitingReason);
  if (!match) return null;
  const position = Number.parseInt(match[1] ?? '', 10);
  return Number.isFinite(position) && position > 0 ? position : null;
}

export function parseProviderCooldownUntil(waitingReason: string | null | undefined): string | null {
  if (!waitingReason) return null;
  const match = /cooldown_until=([^\s;,]+)/.exec(waitingReason);
  if (!match) return null;
  const deadline = (match[1] ?? '').trim().replace(/\.+$/, '');
  return deadline ? deadline : null;
}

function parseProviderFlagFragment(waitingReason: string | null | undefined, name: string): boolean | null {
  if (!waitingReason) return null;
  const match = new RegExp(`${name}=(\\d+)`).exec(waitingReason);
  if (!match) return null;
  return match[1] === '1';
}

export function parseProviderQueueOrdered(waitingReason: string | null | undefined): boolean | null {
  return parseProviderFlagFragment(waitingReason, 'queue_ordered');
}

export function parseProviderQueueFresh(waitingReason: string | null | undefined): boolean | null {
  return parseProviderFlagFragment(waitingReason, 'queue_fresh');
}

export function parseProviderNextCheck(waitingReason: string | null | undefined): string | null {
  if (!waitingReason) return null;
  const match = /next_check=([^\s;,]+)/.exec(waitingReason);
  if (!match) return null;
  const check = (match[1] ?? '').trim().replace(/\.+$/, '');
  return check ? check : null;
}

export function parseProviderWaitEnteredAt(waitingReason: string | null | undefined): string | null {
  if (!waitingReason) return null;
  const match = /wait_entered_at=([^\s;,]+)/.exec(waitingReason);
  if (!match) return null;
  const entered = (match[1] ?? '').trim().replace(/\.+$/, '');
  return entered ? entered : null;
}

export function formatWaitElapsedSince(enteredAt: string | null | undefined, nowMs?: number): string | null {
  if (!enteredAt) return null;
  const startMs = Date.parse(enteredAt);
  if (!Number.isFinite(startMs)) return null;
  const endMs = typeof nowMs === 'number' && Number.isFinite(nowMs) ? nowMs : Date.now();
  const elapsedMs = endMs - startMs;
  if (!Number.isFinite(elapsedMs) || elapsedMs < 0) return null;
  const totalSeconds = Math.floor(elapsedMs / 1000);
  if (totalSeconds < 60) return `${totalSeconds}s`;
  const totalMinutes = Math.floor(totalSeconds / 60);
  if (totalMinutes < 60) {
    const seconds = totalSeconds % 60;
    return seconds > 0 ? `${totalMinutes}m ${seconds}s` : `${totalMinutes}m`;
  }
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  return minutes > 0 ? `${hours}h ${minutes}m` : `${hours}h`;
}

// MoonLadderStudios/MoonMind#1130: documented new safe wait fields. The
// step-ledger row schema is passthrough, so a future backend may attach
// these structured observation fields beside waitingReason; the card reads
// them when present and otherwise falls back to reason fragments. Unknown
// stays unknown: absent fields render nothing.
function readOptionalWaitField<T>(row: unknown, name: string): T | null {
  if (!row || typeof row !== 'object') return null;
  const value = (row as Record<string, unknown>)[name];
  return value === null || value === undefined ? null : (value as T);
}

export function ProviderWaitDetails({
  waitingReason,
  cooldownUntil,
  queuePosition,
  queueOrdered,
  queueFresh,
  nextCheck,
  waitEnteredAt,
  elapsedLabel,
}: {
  waitingReason: string | null | undefined;
  cooldownUntil?: string | null;
  queuePosition?: number | null;
  queueOrdered?: boolean | null;
  queueFresh?: boolean | null;
  nextCheck?: string | null;
  waitEnteredAt?: string | null;
  elapsedLabel?: string | null;
}) {
  const parsedNextCheck = nextCheck ?? parseProviderNextCheck(waitingReason) ?? null;
  const parsedEnteredAt = waitEnteredAt ?? parseProviderWaitEnteredAt(waitingReason) ?? null;
  if (
    !waitingReason
    && !cooldownUntil
    && queuePosition == null
    && parsedNextCheck == null
    && parsedEnteredAt == null
    && !elapsedLabel
  ) return null;
  // The canonical backend reason carries queue_position only from an
  // ordered scoped snapshot (artifacts guard), and newer reasons carry
  // explicit queue_ordered/queue_fresh attestations. Explicit props win,
  // then explicit fragments; legacy reasons without flag fragments keep
  // the historical inference (position presence implies the ordered
  // precondition) so retained history still renders. Structured
  // cooldown/next-check render only from authoritative observation fields
  // or explicit fragments; no deadline is invented here and no ETA is
  // ever derived from active-count arithmetic.
  const parsedPosition = queuePosition ?? parseProviderQueuePosition(waitingReason);
  const parsedCooldown = (cooldownUntil ?? parseProviderCooldownUntil(waitingReason) ?? '').trim() || null;
  const parsedOrdered = parseProviderQueueOrdered(waitingReason);
  const parsedFresh = parseProviderQueueFresh(waitingReason);
  const ordered = queueOrdered ?? parsedOrdered ?? parsedPosition !== null;
  const fresh = queueFresh ?? parsedFresh ?? parsedPosition !== null;
  const { queueLabel, cooldownLabel, nextCheckLabel } = formatProviderWaitTiming({
    queuePosition: parsedPosition,
    queueOrdered: ordered,
    queueFresh: fresh,
    cooldownUntil: parsedCooldown,
    nextCheck: parsedNextCheck,
  });
  const elapsed = (elapsedLabel ?? '').trim()
    || formatWaitElapsedSince(parsedEnteredAt) || '';
  return (
    <>
      {queueLabel ? <p className="small">{queueLabel} — not a promised start time.</p> : null}
      {cooldownLabel ? <p className="small">{cooldownLabel}.</p> : null}
      {nextCheckLabel ? <p className="small">{nextCheckLabel}.</p> : null}
      {elapsed ? <p className="small">Waiting {elapsed} so far.</p> : null}
      <p className="small">Wait times are observations, not an ETA.</p>
    </>
  );
}

function stepTerminal(status: string | null | undefined): boolean {
  const normalized = String(status || '').trim().toLowerCase();
  return normalized === 'completed'
    || normalized === 'succeeded'
    || normalized === 'failed'
    || normalized === 'canceled'
    || normalized === 'cancelled'
    || normalized === 'skipped';
}

function stepCheckStatusClass(status: string | null | undefined): string {
  const normalized = String(status || '')
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');
  return `check-${normalized || 'unknown'}`;
}

function stepCheckStatusPillProps(status: string | null | undefined): Readonly<{
  className: string;
  'data-state'?: string;
  'data-effect'?: 'shimmer-sweep';
  'data-shimmer-label'?: string;
}> {
  const normalized = String(status || '').trim().toLowerCase();
  if (normalized === 'pending') {
    return {
      ...executionStatusPillProps('executing'),
      'data-shimmer-label': STEP_CHECK_STATUS.label(status),
    };
  }
  return STEP_CHECK_STATUS.pillProps(status);
}

function StepCheckBadge({ check }: { check: z.infer<typeof StepLedgerCheckSchema> }) {
  const checkStatusClass = stepCheckStatusClass(check.status);
  const statusPillProps = stepCheckStatusPillProps(check.status);
  const label = `${check.kind.replaceAll('_', ' ')}: ${STEP_CHECK_STATUS.label(check.status)}`;
  const hasShimmerSweep = statusPillProps['data-effect'] === 'shimmer-sweep';
  return (
    <span
      {...statusPillProps}
      className={`step-check-badge ${checkStatusClass} ${statusPillProps.className}`}
    >
      {hasShimmerSweep ? (
        <span className="status-label">
          {label}
        </span>
      ) : (
        label
      )}
    </span>
  );
}

function StepCheckDetails({ check }: { check: z.infer<typeof StepLedgerCheckSchema> }) {
  return (
    <div className="step-check-details">
      {typeof check.retryCount === 'number' ? (
        <span className="small">Retry count: {check.retryCount}</span>
      ) : null}
      {check.artifactRef ? (
        <span className="small">
          Review artifact: <code className="text-xs break-all">{check.artifactRef}</code>
        </span>
      ) : (
        <span className="small">No review artifact linked yet.</span>
      )}
    </div>
  );
}

function StepArtifactsList({
  artifacts,
}: {
  artifacts: z.infer<typeof StepLedgerArtifactsSchema>;
}) {
  const entries = [
    ['Output summary', artifacts.outputSummary],
    ['Output primary', artifacts.outputPrimary],
    ['Runtime stdout', artifacts.runtimeStdout],
    ['Runtime stderr', artifacts.runtimeStderr],
    ['Runtime merged logs', artifacts.runtimeMergedLogs],
    ['Runtime diagnostics', artifacts.runtimeDiagnostics],
    ['Provider snapshot', artifacts.providerSnapshot],
  ].filter(([, value]) => Boolean(value)) as Array<[string, string]>;

  if (entries.length === 0) {
    return <p className="small">No step artifacts linked yet.</p>;
  }

  return (
    <ul className="step-detail-list">
      {entries.map(([label, value]) => (
        <li key={`${label}-${value}`}>
          <strong>{label}:</strong> <code className="text-xs break-all">{value}</code>
        </li>
      ))}
    </ul>
  );
}

function StepMetadataList({
  row,
  runId,
}: {
  row: z.infer<typeof StepLedgerRowSchema>;
  runId: string;
}) {
  return (
    <ul className="step-detail-list">
      <li><strong>Logical step id:</strong> <code className="text-xs break-all">{row.logicalStepId}</code></li>
      <li><strong>Run id:</strong> <code className="text-xs break-all">{runId}</code></li>
      <li><strong>Tool:</strong> <code className="text-xs break-all">{formatStepToolLabel(row.tool)}</code></li>
      <li><strong>Execution ordinal:</strong> {row.executionOrdinal}</li>
      {row.dependsOn && row.dependsOn.length > 0 ? (
        <li><strong>Prior step evidence:</strong> {row.dependsOn.join(', ')}</li>
      ) : null}
      <li><strong>Child workflow:</strong> {row.refs.childWorkflowId ? <code className="text-xs break-all">{row.refs.childWorkflowId}</code> : '—'}</li>
      <li><strong>Child run:</strong> {row.refs.childRunId ? <code className="text-xs break-all">{row.refs.childRunId}</code> : '—'}</li>
      <li><strong>Workflow run:</strong> {row.refs.agentRunId ? <code className="text-xs break-all">{row.refs.agentRunId}</code> : '—'}</li>
      <li><strong>Started:</strong> {formatWhen(row.startedAt)}</li>
      <li><strong>Updated:</strong> {formatWhen(row.updatedAt)}</li>
    </ul>
  );
}

type RemediationCadenceInfo = {
  role: 'controller' | 'remediation' | 'verification';
  attempt: number | null;
  maxAttempts: number | null;
};

function positiveInt(value: unknown): number | null {
  if (typeof value === 'number' && Number.isInteger(value) && value > 0) return value;
  if (typeof value === 'string' && /^\d+$/.test(value.trim())) {
    const parsed = Number.parseInt(value.trim(), 10);
    return parsed > 0 ? parsed : null;
  }
  return null;
}

function remediationCadenceInfo(row: z.infer<typeof StepLedgerRowSchema>): RemediationCadenceInfo | null {
  const annotations = row.annotations ?? {};
  const role = String(
    annotations.jiraOrchestrateRole ?? annotations.issueImplementRole ?? '',
  ).toLowerCase();
  const rowTitle = row.title ?? '';
  const title = rowTitle.toLowerCase();
  const isRemediation = role === 'moonspec-remediation'
    || title.startsWith('remediate verification gaps')
    || title.startsWith('remediate remaining gaps');
  const isVerification = role === 'moonspec-verification-gate'
    || title.startsWith('verify remediation');
  const isController = role === 'moonspec-remediation-loop';
  if (!isController && !isRemediation && !isVerification) return null;
  const loop = annotations.remediationLoop;
  const loopBudgets = loop && typeof loop === 'object' && !Array.isArray(loop)
    ? (loop as Record<string, unknown>).budgets
    : null;
  const hardMaxAttempts = loopBudgets && typeof loopBudgets === 'object' && !Array.isArray(loopBudgets)
    ? (loopBudgets as Record<string, unknown>).hardMaxAttempts
    : null;
  const titleMatch = rowTitle
    ? (rowTitle.match(/\battempt\s+(\d+)\s+of\s+(\d+)\b/i) ?? rowTitle.match(/\b(\d+)\s+of\s+(\d+)\b/i))
    : null;
  return {
    role: isController ? 'controller' : (isRemediation ? 'remediation' : 'verification'),
    attempt: positiveInt(annotations.moonSpecRemediationAttempt) ?? positiveInt(titleMatch?.[1]),
    maxAttempts: positiveInt(annotations.moonSpecRemediationMaxAttempts)
      ?? positiveInt(titleMatch?.[2])
      ?? positiveInt(hardMaxAttempts),
  };
}

function RemediationCadenceChip({ row }: { row: z.infer<typeof StepLedgerRowSchema> }) {
  const cadence = remediationCadenceInfo(row);
  if (!cadence) return null;
  const attemptLabel = cadence.role === 'controller' && cadence.maxAttempts
    ? `Up to ${cadence.maxAttempts} attempts`
    : cadence.attempt && cadence.maxAttempts
    ? `Attempt ${cadence.attempt} of ${cadence.maxAttempts}`
    : 'Attempt scoped';
  return (
    <span
      className="step-execution-pill"
      title={cadence.role === 'verification'
        ? 'Full verification for the remediation attempt.'
        : 'Attempt-scoped remediation; gap details and targeted checks belong inside this attempt.'}
    >
      {cadence.role === 'controller' ? 'Remediation loop' : cadence.role === 'verification' ? 'Full verification' : 'Remediation'} · {attemptLabel}
    </span>
  );
}

function RemediationCadenceDetails({ row }: { row: z.infer<typeof StepLedgerRowSchema> }) {
  const cadence = remediationCadenceInfo(row);
  if (!cadence) return null;
  const attemptLabel = cadence.role === 'controller' && cadence.maxAttempts
    ? `0 of ${cadence.maxAttempts} attempts materialized initially`
    : cadence.attempt && cadence.maxAttempts
    ? `Attempt ${cadence.attempt} of ${cadence.maxAttempts}`
    : 'Attempt scoped';
  return (
    <section className="step-tl-detail-section">
      <h4>Remediation cadence</h4>
      <ul className="step-detail-list">
        <li><strong>Attempt progress:</strong> {attemptLabel}</li>
        <li><strong>Cadence role:</strong> {cadence.role === 'controller' ? 'Workflow-owned loop controller' : cadence.role === 'verification' ? 'Full attempt verification' : 'Remediation attempt'}</li>
        <li><strong>Gap progress:</strong> Recorded inside the remediation attempt artifact.</li>
        <li><strong>Targeted checks:</strong> Recorded inside the remediation attempt, not as sibling full-verifier steps.</li>
      </ul>
    </section>
  );
}

function formatOptionalValue(value: unknown): string {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value === 'number') return String(value);
  if (typeof value === 'boolean') return value ? 'true' : 'false';
  return String(value);
}

function StepWorkloadDetails({
  workload,
}: {
  workload: z.infer<typeof StepLedgerWorkloadSchema> | null | undefined;
}) {
  if (!workload) return null;

  const sessionContext = workload.sessionContext;
  const hasSessionContext = Boolean(sessionContext && Object.keys(sessionContext).length > 0);

  return (
    <section className="step-tl-detail-section">
      <h4>Workload</h4>
      <ul className="step-detail-list">
        <li><strong>Runner profile:</strong> <code className="text-xs break-all">{formatOptionalValue(workload.profileId)}</code></li>
        <li><strong>Image:</strong> <code className="text-xs break-all">{formatOptionalValue(workload.imageRef)}</code></li>
        <li><strong>Status:</strong> {formatStatusLabel(workload.status)}</li>
        <li><strong>Exit code:</strong> {formatOptionalValue(workload.exitCode)}</li>
        <li><strong>Duration:</strong> {formatOptionalValue(workload.durationSeconds)}s</li>
        <li><strong>Tool:</strong> <code className="text-xs break-all">{formatOptionalValue(workload.toolName)}</code></li>
        <li><strong>Step:</strong> <code className="text-xs break-all">{formatOptionalValue(workload.stepId)}</code></li>
        <li><strong>Workflow run:</strong> <code className="text-xs break-all">{formatOptionalValue(workload.agentRunId)}</code></li>
        {workload.timeoutReason ? <li><strong>Timeout reason:</strong> {workload.timeoutReason}</li> : null}
        {workload.cancelReason ? <li><strong>Cancel reason:</strong> {workload.cancelReason}</li> : null}
        {workload.artifactPublication?.status === 'failed' ? (
          <li>
            <strong>Artifact publication:</strong>{' '}
            <span className="text-red-500">{workload.artifactPublication.error || 'failed'}</span>
          </li>
        ) : null}
        {hasSessionContext ? (
          <li>
            <strong>Session association:</strong>{' '}
            <code className="text-xs break-all">{JSON.stringify(sessionContext)}</code>
          </li>
        ) : null}
      </ul>
    </section>
  );
}

function StepObservabilityGroup({
  apiBase,
  logStreamingEnabled,
  row,
  workflowId,
  routes,
}: {
  apiBase: string;
  logStreamingEnabled: boolean;
  row: z.infer<typeof StepLedgerRowSchema>;
  workflowId: string;
  routes: AgentRunRouteTemplates;
}) {
  const agentRunId = row.refs.agentRunId;
  const explicitBridgeSessionId =
    row.refs.bridgeSessionId ||
    row.refs.bridge_session_id ||
    row.refs.omnigentBridgeSessionId ||
    row.refs.omnigent_bridge_session_id ||
    '';
  const bridgeIdempotencyKey = row.refs.idempotencyKey || row.refs.idempotency_key || '';
  const bridgeWorkflowId = workflowId;
  const bridgeResolutionQuery = useQuery({
    queryKey: [
      'omnigent-bridge-step-projection',
      bridgeWorkflowId,
      row.logicalStepId,
      row.executionOrdinal,
      agentRunId,
      bridgeIdempotencyKey,
    ],
    queryFn: () =>
      resolveBridgeSessionProjection({
        apiBase,
        workflowId: bridgeWorkflowId,
        agentRunId: agentRunId ?? null,
        idempotencyKey: agentRunId ? null : bridgeIdempotencyKey,
      }),
    enabled: Boolean(
        logStreamingEnabled &&
        !explicitBridgeSessionId &&
        bridgeWorkflowId &&
        (agentRunId || bridgeIdempotencyKey),
    ),
    staleTime: stepTerminal(row.status) ? Infinity : 2000,
    retry: false,
  });
  const bridgeSessionId = explicitBridgeSessionId || bridgeResolutionQuery.data?.bridgeSessionId || '';

  if (!logStreamingEnabled) {
    return (
      <p className="small">Live log streaming is disabled in the server dashboard config.</p>
    );
  }

  if (!agentRunId) {
    if (bridgeSessionId) {
      return (
        <BridgeSessionLogsPanel
          apiBase={apiBase}
          bridgeSessionId={bridgeSessionId}
          isTerminal={stepTerminal(row.status)}
          projection={bridgeResolutionQuery.data ?? { bridgeSessionId, capabilities: {} }}
        />
      );
    }
    if (bridgeResolutionQuery.isLoading) {
      return <p className="small">Checking bridge session evidence.</p>;
    }
    return (
      <p className="small">
        {renderMissingAgentRunCopy(
          row.status === 'executing' || row.status === 'awaiting_external'
            ? 'waiting_for_launch'
            : 'binding_missing',
        )}
      </p>
    );
  }

  return (
    <div className="stack">
      <LiveLogsPanel
        apiBase={apiBase}
        agentRunId={agentRunId}
        isTerminal={stepTerminal(row.status)}
        autoExpand
        disclosure={false}
        routes={routes}
      />
      <StaticLogPanel
        apiBase={apiBase}
        agentRunId={agentRunId}
        stream="stdout"
        routes={routes}
      />
      <StaticLogPanel
        apiBase={apiBase}
        agentRunId={agentRunId}
        stream="stderr"
        routes={routes}
      />
      <DiagnosticsPanel
        apiBase={apiBase}
        agentRunId={agentRunId}
        routes={routes}
      />
    </div>
  );
}

// MM-815: Collect the latest attempt's evidence refs for the default (collapsed)
// step row. These are ref-only pointers (artifact + gate refs) derived from the
// current row; no transcripts, diffs, or provider payloads are inlined, and no
// prior-attempt history is mixed in.
function collectStepEvidenceRefs(
  row: z.infer<typeof StepLedgerRowSchema>,
): Array<{ label: string; ref: string }> {
  if (!row) return [];
  const manifestRefs = row.artifacts?.stepExecutionManifestRefs ?? [];
  const latestManifestRef =
    row.artifacts?.stepExecutionManifestRef ??
    (manifestRefs.length > 0 ? manifestRefs[manifestRefs.length - 1] : null);
  const entries: Array<[string, string | null | undefined]> = [
    ['Output', row.artifacts?.outputPrimary ?? row.artifacts?.outputSummary],
    ['Diagnostics', row.artifacts?.runtimeDiagnostics],
    ['Provider', row.artifacts?.providerSnapshot],
    ['Manifest', latestManifestRef],
    ['Checkpoint', row.stateCheckpointRef],
  ];
  const refs = entries
    .filter(([, value]) => Boolean(value))
    .map(([label, value]) => ({ label, ref: value as string }));
  const checks = row.checks ?? [];
  for (const check of checks) {
    if (check.artifactRef) {
      refs.push({ label: `${check.kind.replaceAll('_', ' ')} verdict`, ref: check.artifactRef });
    }
  }
  return refs;
}

function StepEvidenceRefs({ row }: { row: z.infer<typeof StepLedgerRowSchema> }) {
  const refs = collectStepEvidenceRefs(row);
  if (refs.length === 0) return null;
  return (
    <div className="step-evidence-refs" aria-label="Latest evidence refs">
      <span className="step-evidence-label">Evidence</span>
      {refs.map(({ label, ref }, index) => (
        <span className="step-evidence-ref" key={`${label}-${ref}-${index}`} title={ref}>
          {label}: <code className="text-xs break-all">{ref}</code>
        </span>
      ))}
    </div>
  );
}

const ACTIVE_STEP_TIMING_STATUSES = new Set(['executing', 'reviewing', 'awaiting_external']);

type StepTiming = z.infer<typeof StepTimingSchema> | null | undefined;
type StepLedgerRow = z.infer<typeof StepLedgerRowSchema>;
type CheckpointBranch = z.infer<typeof CheckpointBranchModelSchema>;
type CheckpointBranchTurn = z.infer<typeof CheckpointBranchTurnModelSchema>;
type StepExecutionProjection = z.infer<typeof StepExecutionProjectionSchema>;

type BranchCreateDraft = {
  sourceStepId: string;
  label: string;
  instructions: string;
  workspacePolicy: string;
  runtimeContextPolicy: string;
  publishMode: string;
  gitWorkBranch: string;
  maxBudgetUsd: string;
  providerProfileRef: string;
  agentProfileId: string;
  agentProfileVersion: number | null;
  executionProfileRef: string;
  model: string;
  effort: string;
};

type BranchMutationKind = 'create' | 'continue' | 'fork' | 'promote' | 'publish' | 'archive' | 'compare';

type BranchMutationRequest =
  | { kind: 'create'; draft: BranchCreateDraft; source: StepLedgerRow; idempotencyKey: string }
  | { kind: 'continue'; branch: CheckpointBranch; instructions: string; idempotencyKey: string }
  | { kind: 'fork'; branch: CheckpointBranch; instructions: string; idempotencyKey: string }
  | { kind: 'promote'; branch: CheckpointBranch; competingBranches: CheckpointBranch[]; idempotencyKey: string }
  | { kind: 'publish'; branch: CheckpointBranch; idempotencyKey: string }
  | { kind: 'archive'; branch: CheckpointBranch; idempotencyKey: string }
  | { kind: 'compare'; branch: CheckpointBranch; againstBranchId: string };

const BRANCH_MUTATING_STATES = new Set(['created', 'active', 'blocked', 'failed', 'succeeded', 'promotable']);
const DEFAULT_BRANCH_CREATE_DRAFT: BranchCreateDraft = {
  sourceStepId: '',
  label: 'Checkpoint branch',
  instructions: 'Continue from this checkpoint with a bounded alternative implementation.',
  workspacePolicy: 'apply_previous_execution_diff_to_clean_baseline',
  runtimeContextPolicy: 'fresh_agent_run',
  publishMode: 'none',
  gitWorkBranch: '',
  maxBudgetUsd: '',
  providerProfileRef: '',
  agentProfileId: '',
  agentProfileVersion: null,
  executionProfileRef: '',
  model: '',
  effort: '',
};

function stepCheckpointRef(row: StepLedgerRow): string | null {
  return row.stateCheckpointRef || null;
}

function isSupportedCheckpointRef(ref: string | null): boolean {
  return Boolean(ref?.startsWith('artifact://'));
}

function stepBranchKey(row: StepLedgerRow): string {
  return `${row.logicalStepId}:${row.executionOrdinal}`;
}

function branchStepKey(branch: CheckpointBranch): string {
  return `${branch.logicalStepId || ''}:${branch.sourceExecutionOrdinal ?? 0}`;
}

function buildBranchGroups(branches: CheckpointBranch[]): Map<string, CheckpointBranch[]> {
  const groups = new Map<string, CheckpointBranch[]>();
  for (const branch of branches) {
    const key = branchStepKey(branch);
    groups.set(key, [...(groups.get(key) ?? []), branch]);
  }
  return groups;
}

function branchArtifactEntries(branch: CheckpointBranch): Array<{ label: string; ref: string }> {
  const entries: Array<{ label: string; ref: string }> = [];
  for (const [key, value] of Object.entries(branch.artifactRefs || {})) {
    const ref = coerceArtifactRef(value);
    if (ref) entries.push({ label: formatStatusLabel(key), ref });
  }
  if (branch.currentHeadCheckpointRef) {
    entries.push({ label: 'Head checkpoint', ref: branch.currentHeadCheckpointRef });
  }
  return entries;
}

function artifactRefHref(apiBase: string, ref: string): string | null {
  const artifactId = coerceArtifactRef(ref);
  if (!artifactId) return null;
  if (/^https?:\/\//i.test(artifactId)) return artifactId;
  if (artifactId.startsWith('artifact://')) return null;
  return buildArtifactDownloadHref(apiBase, artifactId);
}

// Producers record diagnostics as canonical ``artifact://<artifact_id>`` refs
// (MoonMind#3930). Resolve that single-id form to its download; path-shaped
// refs have no download target and stay null.
function canonicalArtifactRefHref(apiBase: string, ref: string): string | null {
  const artifactId = ref.trim().replace(/^artifact:\/\//, '');
  if (!artifactId || artifactId.includes('/')) return null;
  return artifactRefHref(apiBase, artifactId);
}

function branchEvidenceLinks(apiBase: string, branch: CheckpointBranch): ReactNode {
  const entries = branchArtifactEntries(branch);
  if (entries.length === 0 && !branch.pullRequestUrl) {
    return <span className="small">No evidence refs linked yet.</span>;
  }
  return (
    <div className="live-logs-artifact-links">
      {entries.map((entry) => {
        const href = artifactRefHref(apiBase, entry.ref);
        return href ? (
          <a
            key={`${entry.label}-${entry.ref}`}
            className="live-logs-artifact-link"
            href={href}
            target="_blank"
            rel="noreferrer"
          >
            {entry.label}
          </a>
        ) : (
          <code key={`${entry.label}-${entry.ref}`} className="text-xs break-all">{entry.ref}</code>
        );
      })}
      {branch.pullRequestUrl ? (
        <a className="live-logs-artifact-link" href={branch.pullRequestUrl} target="_blank" rel="noreferrer">
          Pull request
        </a>
      ) : null}
    </div>
  );
}

function BranchStatusAffordance({ branches }: { branches: CheckpointBranch[] }) {
  if (branches.length === 0) return null;
  const states = Array.from(new Set(branches.map((branch) => branch.state || 'unknown')));
  const stateLabels = states.map((state) => formatStatusLabel(state));
  return (
    <span className="step-execution-pill" title={stateLabels.join(', ')}>
      {branches.length} branch{branches.length === 1 ? '' : 'es'} · {stateLabels.join(', ')}
    </span>
  );
}

function safeBranchSlug(value: string): string {
  const slug = value
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 48);
  return slug || 'checkpoint-branch';
}

function branchIdempotencyKey(kind: BranchMutationKind, workflowId: string, subject: string): string {
  return `dashboard:${kind}:${workflowId}:${subject}:${Date.now()}`;
}

function branchCanMutate(branch: CheckpointBranch): boolean {
  return BRANCH_MUTATING_STATES.has(branch.state);
}

function firstBranchBlockedReason(reasons: Array<string | null | false | undefined>): string | null {
  return reasons.find((reason): reason is string => Boolean(reason)) ?? null;
}

function branchCreateBlockedReason({
  actionsEnabled,
  busy,
  selectedSource,
  draft,
  publishModeRequiresBranch,
}: {
  actionsEnabled: boolean;
  busy: boolean;
  selectedSource: StepLedgerRow | null;
  draft: BranchCreateDraft;
  publishModeRequiresBranch: boolean;
}): string | null {
  return firstBranchBlockedReason([
    !actionsEnabled && 'Branch actions are disabled by workflow policy.',
    busy && 'Another workflow action is in progress.',
    !selectedSource && 'Select a checkpoint with an artifact-backed checkpoint ref.',
    !draft.label.trim() && 'Enter a branch label.',
    !draft.instructions.trim() && 'Enter branch instructions.',
    publishModeRequiresBranch && !draft.gitWorkBranch.trim() && 'Enter a git work branch for the selected publish mode.',
  ]);
}

function branchActionBlockedReason({
  actionsEnabled,
  busy,
  selectedBranch,
  selectedMutable,
  action,
  againstBranchId,
}: {
  actionsEnabled: boolean;
  busy: boolean;
  selectedBranch: CheckpointBranch | null;
  selectedMutable: boolean;
  action: 'continue' | 'fork' | 'compare' | 'promote' | 'publish' | 'archive';
  againstBranchId?: string;
}): string | null {
  const baseReason = firstBranchBlockedReason([
    !actionsEnabled && 'Branch actions are disabled by workflow policy.',
    busy && 'Another workflow action is in progress.',
    !selectedBranch && 'Select a checkpoint branch.',
  ]);
  if (baseReason) return baseReason;
  const branch = selectedBranch!;
  if ((action === 'continue' || action === 'fork' || action === 'archive') && !selectedMutable) {
    return `Branch state ${formatStatusLabel(branch.state)} cannot be changed.`;
  }
  if (action === 'compare' && (!againstBranchId || againstBranchId === branch.branchId)) {
    return 'Select a different branch to compare against.';
  }
  if (action === 'promote' && !branch.currentHeadStepExecutionId) {
    return 'Promotion requires a current head step execution.';
  }
  if (
    action === 'publish' &&
    (!branch.gitRepository || !branch.gitBaseBranch || !branch.gitWorkBranch)
  ) {
    return 'Publishing requires repository, base branch, and git work branch refs.';
  }
  return null;
}

function branchPromotionGateVerdict(branch: CheckpointBranch): string {
  return branch.state === 'promotable' || branch.state === 'succeeded' ? 'passed' : branch.state;
}

function branchPromotionSideEffectStatus(branch: CheckpointBranch): string {
  const publishStatus = branch.publishStatus || 'unpublished';
  return publishStatus === 'unpublished' ? 'none' : 'accepted';
}

function BranchExplorerPanel({
  apiBase,
  workflowId,
  runId,
  rows,
  branches,
  selectedBranch,
  turns,
  isLoading,
  error,
  turnsError,
  staleNotice,
  actionsEnabled,
  busy,
  latestCompare,
  onSelectBranch,
  onBranchAction,
}: {
  apiBase: string;
  workflowId: string;
  runId: string;
  rows: StepLedgerRow[];
  branches: CheckpointBranch[];
  selectedBranch: CheckpointBranch | null;
  turns: CheckpointBranchTurn[];
  isLoading: boolean;
  error: Error | null;
  turnsError: Error | null;
  /** Shown above known branches when a refresh failed. */
  staleNotice?: ReactNode;
  actionsEnabled: boolean;
  busy: boolean;
  latestCompare: z.infer<typeof CheckpointBranchCompareSchema> | null;
  onSelectBranch: (branchId: string) => void;
  onBranchAction: (request: BranchMutationRequest) => void;
}) {
  const profilesQuery = useQuery({
    queryKey: ['checkpoint-branch', 'profiles'],
    enabled: actionsEnabled,
    queryFn: async (): Promise<Array<{ profile_id: string; account_label?: string; enabled?: boolean; launch_ready?: boolean }>> => {
      const response = await fetchApiResponse(
        `${apiBase}/v1/provider-profiles?include_execution=true`,
        { credentials: 'same-origin' },
        'Provider Profiles',
      );
      const value: unknown = await response.json();
      return Array.isArray(value) ? value : [];
    },
  });
  const checkpointRows = rows.filter((row) => isSupportedCheckpointRef(stepCheckpointRef(row)));
  const branchGroups = useMemo(() => buildBranchGroups(branches), [branches]);
  const [draft, setDraft] = useState<BranchCreateDraft>(() => DEFAULT_BRANCH_CREATE_DRAFT);
  const [branchInstructions, setBranchInstructions] = useState('Continue this branch with bounded instructions.');
  const [againstBranchId, setAgainstBranchId] = useState('');

  useEffect(() => {
    const firstCheckpointRow = checkpointRows[0];
    const selectedCheckpointExists = checkpointRows.some((row) => stepBranchKey(row) === draft.sourceStepId);
    if ((!draft.sourceStepId || !selectedCheckpointExists) && firstCheckpointRow) {
      setDraft((current) => ({ ...current, sourceStepId: stepBranchKey(firstCheckpointRow) }));
    }
  }, [checkpointRows, draft.sourceStepId]);

  useEffect(() => {
    if (!selectedBranch) {
      if (againstBranchId) setAgainstBranchId('');
      return;
    }
    const targetExists = branches.some((branch) => branch.branchId === againstBranchId);
    if (againstBranchId === selectedBranch.branchId || !againstBranchId || !targetExists) {
      const next = branches.find((branch) => branch.branchId !== selectedBranch.branchId);
      setAgainstBranchId(next?.branchId || '');
    }
  }, [againstBranchId, branches, selectedBranch]);

  const selectedSource = checkpointRows.find((row) => stepBranchKey(row) === draft.sourceStepId) || checkpointRows[0] || null;
  const competingBranches = selectedBranch
    ? branches.filter((branch) => (
      branch.branchId !== selectedBranch.branchId &&
      branch.sourceCheckpointRef === selectedBranch.sourceCheckpointRef &&
      branch.state !== 'archived'
    ))
    : [];
  const publishModeRequiresBranch = draft.publishMode !== 'none';
  const selectedMutable = Boolean(selectedBranch && branchCanMutate(selectedBranch));
  const createBlockedReason = branchCreateBlockedReason({
    actionsEnabled,
    busy,
    selectedSource,
    draft,
    publishModeRequiresBranch,
  });
  const continueBlockedReason = branchActionBlockedReason({
    actionsEnabled,
    busy,
    selectedBranch,
    selectedMutable,
    action: 'continue',
  });
  const forkBlockedReason = branchActionBlockedReason({
    actionsEnabled,
    busy,
    selectedBranch,
    selectedMutable,
    action: 'fork',
  });
  const compareBlockedReason = branchActionBlockedReason({
    actionsEnabled,
    busy,
    selectedBranch,
    selectedMutable,
    action: 'compare',
    againstBranchId,
  });
  const promoteBlockedReason = branchActionBlockedReason({
    actionsEnabled,
    busy,
    selectedBranch,
    selectedMutable,
    action: 'promote',
  });
  const publishBlockedReason = branchActionBlockedReason({
    actionsEnabled,
    busy,
    selectedBranch,
    selectedMutable,
    action: 'publish',
  });
  const archiveBlockedReason = branchActionBlockedReason({
    actionsEnabled,
    busy,
    selectedBranch,
    selectedMutable,
    action: 'archive',
  });
  // Policy or a missing checkpoint makes creation impossible, so the form is
  // replaced by its one-line reason; draft validation keeps the form visible.
  const createUnavailableReason = firstBranchBlockedReason([
    !actionsEnabled && 'Branch actions are disabled by workflow policy.',
    checkpointRows.length === 0 && 'No checkpoint is available to branch from yet.',
  ]);
  const createDisabled = Boolean(createBlockedReason);
  const promoteDisabled = Boolean(promoteBlockedReason);
  const publishDisabled = Boolean(publishBlockedReason);
  const compareDisabled = Boolean(compareBlockedReason);
  const selectedActionBlockedReason = firstBranchBlockedReason([
    !actionsEnabled && 'Branch actions are disabled by workflow policy.',
    busy && 'Another workflow action is in progress.',
  ]);

  return (
    <section className="stack td-branch-explorer td-evidence-region" aria-label="Branch Explorer">
      <div className="step-tl-section-header">
        <div>
          <h3>Branch Explorer</h3>
          <p className="small">Mainline remains selected by default; checkpoint branches are listed from persisted branch records.</p>
        </div>
        <span className="step-tl-header-meta">
          <span className="step-tl-count">{branches.length} branch{branches.length === 1 ? '' : 'es'}</span>
        </span>
      </div>
      {staleNotice}
      {isLoading ? (
        <LoadingPlaceholder surface="workflow-detail" region="checkpoint-branches" variant="list" density="compact" preserveContext />
      ) : error ? (
        <div className="notice error">{error.message}</div>
      ) : branches.length === 0 ? (
        <p className="notice subtle">No checkpoint branches recorded for this workflow yet.</p>
      ) : (
        <div className="stack">
          {checkpointRows.map((row) => {
            const rowBranches = branchGroups.get(stepBranchKey(row)) ?? [];
            if (rowBranches.length === 0) return null;
            return (
              <div key={stepBranchKey(row)} className="card">
                <div className="stack gap-1">
                  <strong>{row.title}</strong>
                  <p className="small">
                    Checkpoint <code className="text-xs break-all">{stepCheckpointRef(row)}</code>
                  </p>
                  <ul className="stack" style={{ listStyle: 'none', margin: 0, padding: 0 }}>
                    {rowBranches.map((branch) => {
                      const childCount = branches.filter((candidate) => candidate.parentBranchId === branch.branchId).length;
                      return (
                        <li key={branch.branchId} className="stack gap-1">
                          <Button variant="secondary"
                            type="button"
                            aria-pressed={selectedBranch?.branchId === branch.branchId}
                            onClick={() => onSelectBranch(branch.branchId)}
                          >
                            {branch.label}
                          </Button>
                          <dl className="td-facts-grid">
                            <Fact label="State"><CheckpointBranchStatusPill status={branch.state} /></Fact>
                            <Fact label="Branch ID"><code className="text-xs break-all">{branch.branchId}</code></Fact>
                            <Fact label="Kind">{formatStatusLabel(branch.branchKind || 'root')}</Fact>
                            <Fact label="Children">{childCount}</Fact>
                            {branch.parentBranchId ? <Fact label="Parent"><code className="text-xs break-all">{branch.parentBranchId}</code></Fact> : null}
                            {branch.gitWorkBranch ? <Fact label="Git Branch"><code className="text-xs break-all">{branch.gitWorkBranch}</code></Fact> : null}
                          </dl>
                          {branchEvidenceLinks(apiBase, branch)}
                        </li>
                      );
                    })}
                  </ul>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {createUnavailableReason ? (
        <p id="branch-create-unavailable" className="notice subtle">Create branch unavailable: {createUnavailableReason}</p>
      ) : (
      <div className="stack td-branch-preview">
        <h4>Create branch preview</h4>
        <div className="grid-2">
          <label>
            Source checkpoint
            <select value={draft.sourceStepId} disabled={checkpointRows.length === 0 || busy} onChange={(event) => setDraft((current) => ({ ...current, sourceStepId: event.target.value }))}>
              {checkpointRows.map((row) => (
                <option key={stepBranchKey(row)} value={stepBranchKey(row)}>
                  {row.title} · execution {row.executionOrdinal}
                </option>
              ))}
            </select>
          </label>
          <label>
            Branch label
            <input value={draft.label} disabled={busy} onChange={(event) => setDraft((current) => ({ ...current, label: event.target.value }))} />
          </label>
          <label>
            Workspace policy
            <select value={draft.workspacePolicy} disabled={busy} onChange={(event) => setDraft((current) => ({ ...current, workspacePolicy: event.target.value }))}>
              <option value="apply_previous_execution_diff_to_clean_baseline">Apply previous diff to clean baseline</option>
              <option value="restore_pre_execution">Restore pre-execution checkpoint</option>
              <option value="start_from_last_passed_commit">Start from last passed commit</option>
              <option value="fresh_branch_from_source">Fresh branch from source</option>
            </select>
          </label>
          <label>
            Runtime/session policy
            <select value={draft.runtimeContextPolicy} disabled={busy} onChange={(event) => setDraft((current) => ({ ...current, runtimeContextPolicy: event.target.value }))}>
              <option value="fresh_agent_run">Fresh agent run</option>
              <option value="reuse_session_new_epoch">Reuse session new epoch</option>
              <option value="reuse_session_same_epoch">Reuse session same epoch</option>
            </select>
          </label>
          <label>
            Provider Profile
            <select value={draft.providerProfileRef} disabled={busy} onChange={(event) => setDraft((current) => ({ ...current, providerProfileRef: event.target.value }))}>
              <option value="">Inherit execution Provider Profile</option>
              {draft.providerProfileRef && !(profilesQuery.data || []).some((profile) => profile.profile_id === draft.providerProfileRef) ? <option value={draft.providerProfileRef}>{draft.providerProfileRef} · Unavailable</option> : null}
              {(profilesQuery.data || []).map((profile) => <option key={profile.profile_id} value={profile.profile_id}>{profile.account_label || profile.profile_id}{profile.enabled === false ? ' · Disabled' : profile.launch_ready === false ? ' · Needs setup' : ''}</option>)}
            </select>
            {profilesQuery.isError ? <span role="status">Provider Profiles could not be loaded. Your selection is preserved.</span> : null}
          </label>
          <label>
            Execution profile / launch policy
            <input value={draft.executionProfileRef} disabled={busy} placeholder="Inherited launch policy" onChange={(event) => setDraft((current) => ({ ...current, executionProfileRef: event.target.value }))} />
          </label>
          <label>
            Model
            <input value={draft.model} disabled={busy} placeholder="Runtime default" onChange={(event) => setDraft((current) => ({ ...current, model: event.target.value }))} />
          </label>
          <label>
            Effort
            <select value={draft.effort} disabled={busy} onChange={(event) => setDraft((current) => ({ ...current, effort: event.target.value }))}>
              <option value="">Runtime default</option>
              <option value="low">Low</option>
              <option value="medium">Medium</option>
              <option value="high">High</option>
              <option value="xhigh">Extra high</option>
              <option value="max">Max</option>
            </select>
          </label>
          <label>
            Publish mode
            <select value={draft.publishMode} disabled={busy} onChange={(event) => setDraft((current) => ({ ...current, publishMode: event.target.value }))}>
              <option value="none">None</option>
              <option value="branch">Git branch</option>
              <option value="pull_request">Pull request</option>
            </select>
          </label>
          <label>
            Git work branch
            <input value={draft.gitWorkBranch} disabled={busy} placeholder={`mm/${safeBranchSlug(workflowId)}/${safeBranchSlug(draft.label)}`} onChange={(event) => setDraft((current) => ({ ...current, gitWorkBranch: event.target.value }))} />
          </label>
          <label>
            Budget impact
            <input value={draft.maxBudgetUsd} disabled={busy} inputMode="decimal" placeholder="No explicit cap" onChange={(event) => setDraft((current) => ({ ...current, maxBudgetUsd: event.target.value }))} />
          </label>
          <Card label="Approval requirements">Policy evaluated by checkpoint branch API</Card>
        </div>
        <label>
          Branch instructions
          <textarea value={draft.instructions} disabled={busy} rows={3} onChange={(event) => setDraft((current) => ({ ...current, instructions: event.target.value }))} />
        </label>
        <dl className="td-facts-grid">
          <Fact label="Checkpoint"><code className="text-xs break-all">{selectedSource ? stepCheckpointRef(selectedSource) : '—'}</code></Fact>
          <Fact label="Side-effect risk">{draft.publishMode === 'none' ? 'No publish side effect requested' : 'Git publication requested'}</Fact>
          <Fact label="Run"><code className="text-xs break-all">{runId || '—'}</code></Fact>
        </dl>
        <Button variant="primary"
          type="button"
          disabled={createDisabled}
          title={createBlockedReason || undefined}
          aria-describedby={createBlockedReason ? "branch-create-unavailable" : undefined}
          onClick={() => selectedSource && onBranchAction({
            kind: 'create',
            draft,
            source: selectedSource,
            idempotencyKey: branchIdempotencyKey('create', workflowId, stepBranchKey(selectedSource)),
          })}
        >
          Create branch from checkpoint
        </Button>
        {createBlockedReason ? <p id="branch-create-unavailable" className="notice subtle">Create branch unavailable: {createBlockedReason}</p> : null}
      </div>
      )}

      {selectedBranch ? (
        <div className="stack td-branch-preview">
          <h4>Promotion preview</h4>
          <MetricStrip
            items={[
              { label: 'State', value: formatStatusLabel(selectedBranch.state) },
              { label: 'Turns', value: String(turns.length) },
              { label: 'Publish', value: formatStatusLabel(selectedBranch.publishStatus || 'unpublished') },
              { label: 'Competing Branches', value: String(competingBranches.length) },
            ]}
          />
          <dl className="td-facts-grid">
            <Fact label="Branch head"><code className="text-xs break-all">{selectedBranch.currentHeadStepExecutionId || selectedBranch.currentHeadCommit || selectedBranch.currentHeadCheckpointRef || '—'}</code></Fact>
            <Fact label="Gate verdict">{formatStatusLabel(selectedBranch.state)}</Fact>
            <Fact label="Git / PR">{selectedBranch.pullRequestUrl ? <a href={selectedBranch.pullRequestUrl} target="_blank" rel="noreferrer">Pull request</a> : <code className="text-xs break-all">{selectedBranch.currentHeadCommit || selectedBranch.gitWorkBranch || '—'}</code>}</Fact>
            <Fact label="Invalidations">Recorded during promotion</Fact>
            <Fact label="Side effects">{selectedBranch.publishStatus ? formatStatusLabel(selectedBranch.publishStatus) : 'Unpublished'}</Fact>
            <Fact label="Approvals">Policy evidence required by promote API</Fact>
          </dl>
          {turnsError ? <p className="small step-tl-error">{turnsError.message}</p> : null}
          {turns.length > 0 ? (
            <ol className="step-execution-history" aria-label="Branch turns">
              {turns.map((turn, index) => (
                <li key={turn.branchTurnId}>
                  <strong>Turn {index + 1}</strong> <CheckpointBranchTurnStatusPill status={turn.status} />
                  <dl className="td-facts-grid">
                    <Fact label="Turn ID"><code className="text-xs break-all">{turn.branchTurnId}</code></Fact>
                    <Fact label="Instructions"><code className="text-xs break-all">{turn.instructionRef}</code></Fact>
                    {turn.stepExecutionManifestRef ? <Fact label="Manifest"><code className="text-xs break-all">{turn.stepExecutionManifestRef}</code></Fact> : null}
                    {turn.createdStepExecutionId ? <Fact label="Step Execution"><code className="text-xs break-all">{turn.createdStepExecutionId}</code></Fact> : null}
                  </dl>
                </li>
              ))}
            </ol>
          ) : (
            <p className="small">No branch turns recorded for this branch yet.</p>
          )}
          <label>
            Branch action instructions
            <textarea value={branchInstructions} disabled={busy} rows={2} onChange={(event) => setBranchInstructions(event.target.value)} />
          </label>
          <label>
            Compare against
            <select value={againstBranchId} disabled={busy || branches.length < 2} onChange={(event) => setAgainstBranchId(event.target.value)}>
              <option value="">Select branch</option>
              {branches.filter((branch) => branch.branchId !== selectedBranch.branchId).map((branch) => (
                <option key={branch.branchId} value={branch.branchId}>{branch.label}</option>
              ))}
            </select>
          </label>
          <div className="button-row">
            <Button variant="secondary" type="button" disabled={Boolean(continueBlockedReason)} disabledReason={continueBlockedReason} onClick={() => onBranchAction({ kind: 'continue', branch: selectedBranch, instructions: branchInstructions, idempotencyKey: branchIdempotencyKey('continue', workflowId, selectedBranch.branchId) })}>Continue branch</Button>
            <Button variant="secondary" type="button" disabled={Boolean(forkBlockedReason)} disabledReason={forkBlockedReason} onClick={() => onBranchAction({ kind: 'fork', branch: selectedBranch, instructions: branchInstructions, idempotencyKey: branchIdempotencyKey('fork', workflowId, selectedBranch.branchId) })}>Fork from this branch</Button>
            <Button variant="secondary" type="button" disabled={compareDisabled} disabledReason={compareBlockedReason} onClick={() => onBranchAction({ kind: 'compare', branch: selectedBranch, againstBranchId })}>Compare branches</Button>
            <Button variant="secondary" type="button" disabled={promoteDisabled} disabledReason={promoteBlockedReason} onClick={() => onBranchAction({ kind: 'promote', branch: selectedBranch, competingBranches, idempotencyKey: branchIdempotencyKey('promote', workflowId, selectedBranch.branchId) })}>Promote branch</Button>
            <Button variant="secondary" type="button" disabled={publishDisabled} disabledReason={publishBlockedReason} onClick={() => onBranchAction({ kind: 'publish', branch: selectedBranch, idempotencyKey: branchIdempotencyKey('publish', workflowId, selectedBranch.branchId) })}>Publish branch</Button>
            <Button variant="secondary" type="button" disabled={Boolean(archiveBlockedReason)} disabledReason={archiveBlockedReason} onClick={() => onBranchAction({ kind: 'archive', branch: selectedBranch, idempotencyKey: branchIdempotencyKey('archive', workflowId, selectedBranch.branchId) })}>Archive branch</Button>
          </div>
          {selectedActionBlockedReason ? (
            <p className="notice subtle">
              Branch action unavailable: {selectedActionBlockedReason}
            </p>
          ) : null}
          {latestCompare ? <p className="small">Latest comparison summary: <code className="text-xs break-all">{latestCompare.summaryRef}</code></p> : null}
        </div>
      ) : null}
    </section>
  );
}

function stepTimingMs(timing: StepTiming): number | null {
  const value = timing?.elapsedMs ?? timing?.durationMs ?? null;
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null;
}

function fallbackTimingMs(startedAt: string | null | undefined, endedAt: string | null | undefined): number | null {
  if (!startedAt || !endedAt) return null;
  const started = Date.parse(startedAt);
  const ended = Date.parse(endedAt);
  if (!Number.isFinite(started) || !Number.isFinite(ended)) return null;
  return Math.max(0, ended - started);
}

/**
 * Elapsed time of an active attempt: the server's start time to `nowMs`. The
 * server's own elapsed figure is as of its last write to the row, so it only
 * sets a floor (covering a client clock that runs behind the server's).
 */
function liveElapsedMs(
  timing: StepTiming,
  startedAt: string | null | undefined,
  nowMs: number,
): number | null {
  const started = Date.parse(timing?.startedAt ?? startedAt ?? '');
  if (!Number.isFinite(started)) return null;
  return Math.max(stepTimingMs(timing) ?? 0, nowMs - started);
}

function isLiveStepRow(row: StepLedgerRow): boolean {
  return ACTIVE_STEP_TIMING_STATUSES.has(row.status);
}

function rowTimingValueMs(row: StepLedgerRow, nowMs: number): number | null {
  const live = isLiveStepRow(row) ? liveElapsedMs(row.timing, row.startedAt, nowMs) : null;
  return live ?? stepTimingMs(row.timing) ?? fallbackTimingMs(row.startedAt, row.updatedAt);
}

function stepTimingLabel(row: StepLedgerRow, nowMs: number): string {
  const status = row.status;
  const timing = row.timing;
  const valueMs = rowTimingValueMs(row, nowMs);
  if (status === 'pending') return 'Not started';
  if (status === 'ready') return 'Ready';
  if (valueMs === null || timing?.precision === 'unavailable') return 'Timing unavailable';
  if (ACTIVE_STEP_TIMING_STATUSES.has(status)) return `${formatDurationMs(valueMs)} so far`;
  return formatDurationMs(valueMs);
}

const ACTIVE_STEP_EXECUTION_TIMING_STATUSES = new Set(['preparing', 'executing', 'running', 'checking']);

function isLiveStepExecution(execution: StepExecutionProjection): boolean {
  return ACTIVE_STEP_EXECUTION_TIMING_STATUSES.has(execution.status);
}

function executionTimingValueMs(execution: StepExecutionProjection, nowMs: number): number | null {
  const live = isLiveStepExecution(execution)
    ? liveElapsedMs(execution.timing, execution.startedAt, nowMs)
    : null;
  return live ?? stepTimingMs(execution.timing) ?? fallbackTimingMs(execution.startedAt, execution.updatedAt);
}

function executionTimingLabel(execution: StepExecutionProjection, nowMs: number): string {
  const valueMs = executionTimingValueMs(execution, nowMs);
  if (valueMs === null || execution.timing?.precision === 'unavailable') return 'Timing unavailable';
  const suffix = isLiveStepExecution(execution) ? ' so far' : '';
  return `${formatDurationMs(valueMs)}${suffix}`;
}

function visibleStepTimingOverview(rows: StepLedgerRow[], nowMs: number) {
  const completed = rows.filter((row) => row.status === 'completed').length;
  const active = rows.find((row) => ACTIVE_STEP_TIMING_STATUSES.has(row.status));
  const timedRows = rows
    .map((row) => ({ row, valueMs: rowTimingValueMs(row, nowMs) }))
    .filter((item): item is { row: StepLedgerRow; valueMs: number } => item.valueMs !== null);
  const longest = timedRows.reduce<{ row: StepLedgerRow; valueMs: number } | null>(
    (current, item) => (!current || item.valueMs > current.valueMs ? item : current),
    null,
  );
  return {
    completed,
    total: rows.length,
    active,
    longest,
  };
}

function StepTimingChip({ row }: { row: StepLedgerRow }) {
  const nowMs = useLiveClock(isLiveStepRow(row));
  return <span className="step-timing-chip">{stepTimingLabel(row, nowMs)}</span>;
}

function StepTimingDetails({ row }: { row: StepLedgerRow }) {
  const timing = row.timing;
  const nowMs = useLiveClock(isLiveStepRow(row));
  const valueMs = rowTimingValueMs(row, nowMs);
  const elapsed = valueMs === null
    ? 'Timing unavailable'
    : ACTIVE_STEP_TIMING_STATUSES.has(row.status)
      ? `${formatDurationMs(valueMs)} so far`
      : formatDurationMs(valueMs);
  return (
    <section className="step-tl-detail-section">
      <h4>Timing</h4>
      <ul className="step-detail-list">
        <li><strong>Started:</strong> {formatWhen(timing?.startedAt ?? row.startedAt)}</li>
        {timing?.endedAt ? <li><strong>Ended:</strong> {formatWhen(timing.endedAt)}</li> : null}
        <li><strong>Elapsed:</strong> {elapsed}</li>
        <li><strong>Last update:</strong> {formatWhen(row.updatedAt)}</li>
      </ul>
    </section>
  );
}

function StepTimingOverview({ rows }: { rows: StepLedgerRow[] }) {
  const nowMs = useLiveClock(rows.some(isLiveStepRow));
  const overview = visibleStepTimingOverview(rows, nowMs);
  return (
    <div className="step-timing-overview" aria-label="Step timing overview">
      <span>
        Current step{' '}
        <strong>
          {overview.active ? `${overview.active.title} · ${stepTimingLabel(overview.active, nowMs)}` : 'None'}
        </strong>
      </span>
      <span>
        Longest step{' '}
        <strong>
          {overview.longest
            ? `${overview.longest.row.title} · ${formatDurationMs(overview.longest.valueMs)}`
            : 'Timing unavailable'}
        </strong>
      </span>
      <span>
        Completed steps <strong>{overview.completed} of {overview.total}</strong>
      </span>
    </div>
  );
}

// MM-831: flatten a ref map into renderable [label, ref] entries. Only string
// values are surfaced (these are artifact refs, never raw bodies).
function stepRefEntries(
  refs: Record<string, unknown> | null | undefined,
): Array<[string, string]> {
  if (!refs) return [];
  const entries: Array<[string, string]> = [];
  for (const [key, value] of Object.entries(refs)) {
    if (typeof value === 'string' && value) {
      entries.push([key, value]);
    }
  }
  return entries;
}

function StepExecutionRefList({ entries }: { entries: Array<[string, string]> }) {
  if (entries.length === 0) return null;
  return (
    <span className="step-execution-ref-list">
      {entries.map(([label, ref], index) => (
        <span className="step-execution-ref" key={`${label}-${ref}-${index}`}>
          <span className="small">{formatStatusLabel(label)}:</span>{' '}
          <code className="text-xs break-all">{ref}</code>
        </span>
      ))}
    </span>
  );
}

// MM-831: one compact Step Execution row inside the expanded history. Surfaces
// the full enumerated evidence field set (reason,
// runtime child refs, context bundle ref, workspace policy, git disposition,
// gate verdict, output/diagnostic/diff refs, side effects, terminal
// disposition, downstream invalidation) as refs and typed diagnostics only.
function StepExecutionHistoryRow({
  execution,
  nowMs,
}: {
  execution: StepExecutionProjection;
  nowMs: number;
}) {
  const contextBundleRef = execution.stepEvidence?.contextBundleRef?.artifactRef ?? null;
  const gateVerdict =
    execution.qualityGateVerdict ?? execution.stepEvidence?.gateSummary?.verdict ?? null;
  const diagnosticRefs = (execution.stepEvidence?.diagnosticRefs ?? []).filter(
    (item) => item.diagnosticsRef,
  );
  const sideEffect = execution.stepEvidence?.sideEffectSummary ?? null;
  const sideEffectRefs = stepRefEntries(sideEffect?.artifactRefs);
  const outputRefs = stepRefEntries(execution.outputRefs);
  const runtimeChildRefs = stepRefEntries(execution.runtimeChildRefs);
  const downstreamInvalidated = execution.reason === 'dependency_invalidated';

  return (
    <li className="step-execution-history-item">
      <div className="step-execution-history-head">
        <span className="step-execution-pill">Execution {execution.executionOrdinal}</span>
        <StepExecutionStatusPill status={execution.status} />
        <span className="step-timing-chip">{executionTimingLabel(execution, nowMs)}</span>
        <span className="step-execution-reason">{formatStatusLabel(execution.reason)}</span>
        {downstreamInvalidated ? (
          <span
            className="step-invalidation-marker"
            title="This step re-ran because a changed upstream output invalidated it."
          >
            Downstream invalidation
          </span>
        ) : null}
      </div>
      <dl className="step-execution-history-facts">
        {execution.terminalDisposition ? (
          <div className="step-execution-fact">
            <dt>Terminal disposition</dt>
            <dd>{formatStatusLabel(execution.terminalDisposition)}</dd>
          </div>
        ) : null}
        {execution.workspacePolicy ? (
          <div className="step-execution-fact">
            <dt>Workspace policy</dt>
            <dd>{formatStatusLabel(execution.workspacePolicy)}</dd>
          </div>
        ) : null}
        {execution.gitDisposition ? (
          <div className="step-execution-fact">
            <dt>Git disposition</dt>
            <dd>{formatStatusLabel(execution.gitDisposition)}</dd>
          </div>
        ) : null}
        {gateVerdict ? (
          <div className="step-execution-fact">
            <dt>Gate verdict</dt>
            <dd>{formatStatusLabel(gateVerdict)}</dd>
          </div>
        ) : null}
        {contextBundleRef ? (
          <div className="step-execution-fact">
            <dt>Context bundle</dt>
            <dd>
              <code className="text-xs break-all">{contextBundleRef}</code>
            </dd>
          </div>
        ) : null}
        {runtimeChildRefs.length > 0 ? (
          <div className="step-execution-fact">
            <dt>Runtime child refs</dt>
            <dd>
              <StepExecutionRefList entries={runtimeChildRefs} />
            </dd>
          </div>
        ) : null}
        {outputRefs.length > 0 ? (
          <div className="step-execution-fact">
            <dt>Output &amp; diff refs</dt>
            <dd>
              <StepExecutionRefList entries={outputRefs} />
            </dd>
          </div>
        ) : null}
        {diagnosticRefs.length > 0 ? (
          <div className="step-execution-fact">
            <dt>Diagnostics refs</dt>
            <dd>
              <StepExecutionRefList
                entries={diagnosticRefs.map((item) => [item.kind, item.diagnosticsRef as string])}
              />
            </dd>
          </div>
        ) : null}
        {sideEffect ? (
          <div className="step-execution-fact">
            <dt>Side effects</dt>
            <dd>
              {formatStatusLabel(sideEffect.status || 'skipped')}
              {sideEffectRefs.length > 0 ? (
                <>
                  {' '}
                  <StepExecutionRefList entries={sideEffectRefs} />
                </>
              ) : null}
            </dd>
          </div>
        ) : null}
      </dl>
      {execution.summary ? <p className="small">{execution.summary}</p> : null}
    </li>
  );
}

// MM-831: expanded Step Execution history. Consumes the step-executions LIST
// endpoint (keyed by execution_ordinal) and renders newest-first compact rows.
function StepExecutionHistory({
  apiBase,
  workflowId,
  logicalStepId,
  sourceTemporal,
  enabled,
  pollInterval,
  staleTime,
}: {
  apiBase: string;
  workflowId: string;
  logicalStepId: string;
  sourceTemporal: boolean;
  enabled: boolean;
  pollInterval: number | false;
  staleTime: number;
}) {
  const historyQuery = useQuery({
    queryKey: ['workflow-detail-step-executions', workflowId, logicalStepId, sourceTemporal],
    queryFn: async () => {
      const suffix = sourceTemporal ? '?source=temporal' : '';
      const response = await fetchApiResponse(
        `${apiBase}/executions/${encodeURIComponent(workflowId)}/steps/${encodeURIComponent(
          logicalStepId,
        )}/step-executions${suffix}`,
        { credentials: 'include' },
        'Step executions',
      );
      return StepExecutionListSchema.parse(await response.json());
    },
    enabled: enabled && Boolean(workflowId) && Boolean(logicalStepId),
    refetchInterval: enabled ? pollInterval : false,
    staleTime,
  });

  const executions = historyQuery.data?.stepExecutions ?? [];
  const nowMs = useLiveClock(enabled && executions.some(isLiveStepExecution));

  if (!enabled) return null;

  const ordered = [...executions].sort((a, b) => b.executionOrdinal - a.executionOrdinal);
  const totalMs = executions
    .map((execution) => executionTimingValueMs(execution, nowMs))
    .filter((value): value is number => value !== null)
    .reduce((sum, value) => sum + value, 0);

  return (
    <section className="step-tl-detail-section">
      <h4>Step Execution history</h4>
      <QueryStaleNotice query={historyQuery} />
      {historyQuery.isLoading ? (
        <p className="small">Loading step executions…</p>
      ) : historyQuery.isLoadingError ? (
        <p className="small step-tl-error">{(historyQuery.error as Error).message}</p>
      ) : ordered.length > 0 ? (
        <>
          <p className="small step-execution-history-count">
            {ordered.length} step execution{ordered.length === 1 ? '' : 's'}
            {totalMs > 0 ? ` · Total across executions: ${formatDurationMs(totalMs)}` : ''}
          </p>
          <ol className="step-execution-history" aria-label="Step Execution history">
            {ordered.map((execution) => (
              <StepExecutionHistoryRow key={execution.stepExecutionId} execution={execution} nowMs={nowMs} />
            ))}
          </ol>
        </>
      ) : (
        <p className="small">No step executions recorded for this step yet.</p>
      )}
    </section>
  );
}

function StepLedgerRowCard({
  apiBase,
  logStreamingEnabled,
  row,
  workflowId,
  runId,
  sourceTemporal,
  historyPollInterval,
  evidenceStaleTime,
  expanded,
  onToggle,
  isLast,
  routes,
  branches,
}: {
  apiBase: string;
  logStreamingEnabled: boolean;
  row: z.infer<typeof StepLedgerRowSchema>;
  workflowId: string;
  runId: string;
  sourceTemporal: boolean;
  historyPollInterval: number | false;
  evidenceStaleTime: number;
  expanded: boolean;
  onToggle: () => void;
  isLast: boolean;
  routes: AgentRunRouteTemplates;
  branches: CheckpointBranch[];
}) {
  const lastError = formatStepLastError(row.lastError);

  return (
    <article className={`step-tl-row${expanded ? ' step-tl-expanded' : ''}${isLast ? ' step-tl-last' : ''}`}>
      <div className="step-tl-gutter">
        <StatusIcon status={row.status} domain="step" className="step-tl-icon" title={formatStatusLabel(row.status)} />
        {!isLast ? <span className="step-tl-line" /> : null}
      </div>
      <div className="step-tl-content">
        <button
          type="button"
          className="step-tl-toggle"
          onClick={onToggle}
          aria-expanded={expanded}
        >
          <span className="sr-only">{expanded ? "Hide details for " : "Show details for "}</span>
          <div className="step-tl-header">
            <span className="step-tl-title">{row.title}</span>
            <span className="step-tl-right">
              <code className="step-tl-tool">{formatStepToolLabel(row.tool)}</code>
              <StepLedgerStatusPill status={row.status} />
              <StepTimingChip row={row} />
              <RemediationCadenceChip row={row} />
              <BranchStatusAffordance branches={branches} />
              <span className="sr-only">{formatStatusLabel(row.status)}</span>
              {row.executionOrdinal > 1 ? <span className="step-execution-pill">Execution {row.executionOrdinal}</span> : null}
              <span className={`step-tl-chevron${expanded ? ' step-tl-chevron-open' : ''}`} aria-hidden="true">›</span>
            </span>
          </div>
          {!expanded && row.summary ? (
            <p className="step-tl-summary">{row.summary}</p>
          ) : null}
          {!expanded && row.dependsOn && row.dependsOn.length > 0 ? (
            <p className="step-tl-summary">Prior step evidence: {row.dependsOn.join(', ')}</p>
          ) : null}
          {!expanded && row.checks.length > 0 ? (
            <div className="step-check-badges">
              {row.checks.map((check, index) => (
                <StepCheckBadge key={`${check.kind}-${check.status}-${index}`} check={check} />
              ))}
            </div>
          ) : null}
          {!expanded ? <StepEvidenceRefs row={row} /> : null}
        </button>
        {expanded ? (
          <div className="step-tl-details">
            <section className="step-tl-detail-section">
              <h4>Summary</h4>
              <p className="small">{row.summary || 'No step summary yet.'}</p>
              {row.waitingReason ? <p className="small">Waiting reason: {row.waitingReason}</p> : null}
              <ProviderWaitDetails
                waitingReason={row.waitingReason}
                queuePosition={readOptionalWaitField<number>(row, 'queuePosition')}
                cooldownUntil={readOptionalWaitField<string>(row, 'cooldownUntil')}
                queueOrdered={readOptionalWaitField<boolean>(row, 'queueOrdered')}
                queueFresh={readOptionalWaitField<boolean>(row, 'queueFresh')}
                nextCheck={readOptionalWaitField<string>(row, 'nextCheck')}
                waitEnteredAt={readOptionalWaitField<string>(row, 'waitEnteredAt')}
              />
              {lastError ? <p className="small step-tl-error">Last error: {lastError}</p> : null}
            </section>
            {row.checks.length > 0 ? (
              <section className="step-tl-detail-section">
                <h4>Checks</h4>
                <ul className="step-detail-list">
                  {row.checks.map((check, index) => (
                    <li key={`${check.kind}-${check.status}-${index}`}>
                      <StepCheckBadge check={check} />
                      {check.summary ? <span className="small"> {check.summary}</span> : null}
                      <StepCheckDetails check={check} />
                    </li>
                  ))}
                </ul>
              </section>
            ) : null}
            <RemediationCadenceDetails row={row} />
            <StepTimingDetails row={row} />
            <section className="step-tl-detail-section step-tl-detail-section--logs">
              <h4>Logs & Diagnostics</h4>
              <StepObservabilityGroup
                apiBase={apiBase}
                logStreamingEnabled={logStreamingEnabled}
                row={row}
                workflowId={workflowId}
                routes={routes}
              />
            </section>
            <section className="step-tl-detail-section">
              <h4>Artifacts</h4>
              <StepArtifactsList artifacts={row.artifacts} />
            </section>
            <StepExecutionHistory
              apiBase={apiBase}
              workflowId={workflowId}
              logicalStepId={row.logicalStepId}
              sourceTemporal={sourceTemporal}
              enabled={expanded}
              pollInterval={historyPollInterval}
              staleTime={evidenceStaleTime}
            />
            <StepWorkloadDetails workload={row.workload} />
            <section className="step-tl-detail-section">
              <h4>Metadata</h4>
              <StepMetadataList row={row} runId={runId} />
            </section>
          </div>
        ) : null}
      </div>
    </article>
  );
}

function LiveLogsPanel({
  apiBase,
  agentRunId,
  isTerminal,
  autoExpand = false,
  disclosure = true,
  routes,
}: {
  apiBase: string;
  agentRunId: string;
  isTerminal: boolean;
  autoExpand?: boolean;
  // When false, render the log content directly without the collapsible
  // "Live Logs" disclosure chrome (used when the panel is embedded under an
  // existing heading, e.g. the step's "Logs & Diagnostics" section).
  disclosure?: boolean;
  routes: AgentRunRouteTemplates;
}) {
  const [logContent, setLogContent] = useState<TimelineRow[]>([]);
  const [viewerState, setViewerState] = useState<LogViewerState>('starting');
  // When rendered without disclosure chrome the panel is always visible, so it
  // must start expanded; otherwise honor autoExpand. This avoids delaying the
  // initial log fetch by a render cycle and prevents the embedded toolbar from
  // being permanently hidden when autoExpand is not set.
  const [expanded, setExpanded] = useState(!disclosure || autoExpand);
  const isVisible = usePageVisibility();
  const lastSeqRef = useRef<number | null>(null);
  const isTerminalRef = useRef(isTerminal);
  const agentRunIdRef = useRef(agentRunId);
  const [sessionSnapshot, setSessionSnapshot] = useState<SessionSnapshot | null>(null);
  // History loads the newest page. `omitted` says older events exist that are not
  // shown; `before` is the cursor that loads them, or null when they can only be
  // read through Download.
  const [earlierOutput, setEarlierOutput] = useState<{ omitted: boolean; before: number | null }>({
    omitted: false,
    before: null,
  });

  // Keep isTerminalRef current so the onerror handler always sees the latest value.
  useEffect(() => {
    isTerminalRef.current = isTerminal;
  }, [isTerminal]);

  const loadEarlierMutation = useMutation({
    mutationFn: ({ runId, before }: { runId: string; before: number }) =>
      fetchObservabilityEvents(apiBase, runId, routes.observabilityEvents, { tail: true, before }),
    onSuccess: (page, { runId }) => {
      if (!page || runId !== agentRunIdRef.current) return;
      setLogContent((prev) => mergeObservabilityTimelineRows(prev, mapEventsToTimelineRows(page)));
      setEarlierOutput({ omitted: page.truncated, before: earlierEventsCursor(page.events) });
    },
  });
  const { reset: resetLoadEarlier } = loadEarlierMutation;

  // Reset log state whenever we switch to a different agent run.
  useEffect(() => {
    agentRunIdRef.current = agentRunId;
    setLogContent([]);
    lastSeqRef.current = null;
    setViewerState('starting');
    setEarlierOutput({ omitted: false, before: null });
    resetLoadEarlier();
  }, [agentRunId, resetLoadEarlier]);

  useEffect(() => {
    if (autoExpand) {
      setExpanded(true);
    }
  }, [autoExpand]);

  // Query for observability summary
  const summaryQuery = useQuery({
    queryKey: ['observability-summary', agentRunId],
    queryFn: () => fetchObservabilitySummary(apiBase, agentRunId, routes.observabilitySummary),
    enabled: !!agentRunId && expanded,
    // The summary indicates stream availability; refetch occasionally if not terminal
    staleTime: 1000 * 10,
    refetchOnMount: 'always',
  });

  // The newest page, because the end of a finished run's log is where its
  // failure usually is. The Details tab reads the oldest page under its own key.
  const historyQuery = useQuery({
    queryKey: ['agent-run-observability-events', agentRunId, 'tail'],
    queryFn: () => fetchObservabilityEvents(apiBase, agentRunId, routes.observabilityEvents, { tail: true }),
    enabled: !!agentRunId && expanded && summaryQuery.isSuccess,
    staleTime: Infinity,
    retry: false,
  });
  const historyRows = useMemo(() => mapEventsToTimelineRows(historyQuery.data), [historyQuery.data]);
  const historyUnavailable = historyQuery.isError || historyQuery.data === null;
  const historyEmpty = historyQuery.isSuccess && historyRows.length === 0;

  // Legacy fallback: keep merged text available for older runs or partial failures.
  const tailQuery = useQuery({
    queryKey: ['agent-run-tail', agentRunId],
    queryFn: () => fetchMergedTail(apiBase, agentRunId, routes.logsMerged),
    enabled:
      !!agentRunId &&
      expanded &&
      summaryQuery.isSuccess &&
      (historyUnavailable || historyEmpty),
    staleTime: Infinity,
    retry: false,
  });

  // Keep viewerState in sync with query boundaries
  useEffect(() => {
    if (!expanded) {
      setViewerState('starting');
      return;
    }
    if (historyQuery.isError && tailQuery.isError) {
      setViewerState('error');
    } else if (
      summaryQuery.isSuccess &&
      (historyQuery.isSuccess || tailQuery.isSuccess)
    ) {
      const summary = summaryQuery.data;
      const runIsTerminal =
        isTerminalRef.current || (summary ? TERMINAL_RUN_STATUSES.has(summary.status) : false);
      const supportsStreaming = summary?.supportsLiveStreaming ?? false;

      if (!supportsStreaming) {
        setViewerState(
          historyRows.length > 0 || Boolean(tailQuery.data)
            ? 'ended'
            : 'not_available',
        );
      } else if (runIsTerminal) {
        setViewerState('ended');
      }
    }
  }, [
    expanded,
    historyQuery.data,
    historyQuery.isError,
    historyQuery.isSuccess,
    summaryQuery.data,
    summaryQuery.isSuccess,
    tailQuery.data,
    tailQuery.isError,
    tailQuery.isSuccess,
  ]);

  useEffect(() => {
    if (summaryQuery.data?.sessionSnapshot) {
      setSessionSnapshot(summaryQuery.data.sessionSnapshot);
    }
  }, [summaryQuery.data]);

  // Sync structured history into the local timeline when history fetch completes.
  useEffect(() => {
    if (historyQuery.isSuccess) {
      const sequences = historyQuery.data?.events
        .map((event) => event.sequence)
        .filter((sequence) => Number.isFinite(sequence));
      if (lastSeqRef.current === null && historyRows.length > 0) {
        setLogContent(historyRows);
        setEarlierOutput({
          omitted: Boolean(historyQuery.data?.truncated),
          before: earlierEventsCursor(historyQuery.data?.events ?? []),
        });
      }
      lastSeqRef.current = sequences && sequences.length > 0 ? Math.max(...sequences) : null;
      if (historyQuery.data?.sessionSnapshot) {
        setSessionSnapshot(historyQuery.data.sessionSnapshot);
      } else {
        const latestSessionEvent = (historyQuery.data?.events ?? []).findLast(
          (event) => event.session_id && typeof event.session_epoch === 'number',
        );
        if (latestSessionEvent) {
          setSessionSnapshot((prev) => deriveSessionSnapshotFromEvent(latestSessionEvent, prev));
        }
      }
    }
  }, [historyQuery.data, historyQuery.isSuccess, historyRows]);

  // Sync legacy merged-text fallback only when structured history is unavailable.
  useEffect(() => {
    if (tailQuery.isSuccess && tailQuery.data && (historyUnavailable || historyEmpty)) {
      if (lastSeqRef.current === null) {
        setLogContent(parseArtifactToRows(tailQuery.data));
      }
    }
  }, [historyEmpty, historyUnavailable, tailQuery.data, tailQuery.isSuccess]);

  const handleLogChunk = (event: MessageEvent) => {
    try {
      const data = ObservabilityEventSchema.parse(JSON.parse(event.data));
      lastSeqRef.current = data.sequence;
      setLogContent((prev) => [...prev, ...eventToTimelineRows(data)]);
      setSessionSnapshot((prev) => deriveSessionSnapshotFromEvent(data, prev));
    } catch {
      // ignore malformed events
    }
  };

  // Stream after initial content loads, while streaming is supported and the run is active.
  const streamSummary = summaryQuery.data;
  const streamReady =
    expanded &&
    isVisible &&
    summaryQuery.isSuccess &&
    (historyQuery.isSuccess || tailQuery.isSuccess) &&
    !(streamSummary && TERMINAL_RUN_STATUSES.has(streamSummary.status)) &&
    (streamSummary?.supportsLiveStreaming ?? false);
  useResumableEventStream({
    url: agentRunId
      ? agentRunRoute(
          apiBase,
          routes.logsStream,
          `/agent-runs/${encodeURIComponent(agentRunId)}/logs/stream`,
          agentRunRouteParams(agentRunId),
        )
      : null,
    enabled: streamReady && !isTerminal,
    lastSequence: () => lastSeqRef.current,
    isFinished: () => isTerminal,
    listeners: { message: handleLogChunk, log_chunk: handleLogChunk },
    onOpen: () => setViewerState('live'),
    onReconnecting: () => setViewerState('reconnecting'),
    onEnded: () => setViewerState('ended'),
    onExhausted: () => setViewerState('error'),
  });

  // The stream ends with the task; a stream that already gave up stays disconnected.
  useEffect(() => {
    if (isTerminal && streamReady) {
      setViewerState((state) => (state === 'error' ? state : 'ended'));
    }
  }, [isTerminal, streamReady]);

  const statusLabel =
    viewerState === 'live'
      ? 'Connected'
      : viewerState === 'reconnecting'
        ? 'Reconnecting…'
        : viewerState === 'ended'
          ? 'Stream ended'
          : viewerState === 'error'
            ? 'Disconnected — showing artifact backup'
            : viewerState === 'not_available'
              ? 'Not yet available'
              : 'Loading…';

  const emptyLabel =
    viewerState === 'not_available'
      ? '(no log output available yet)'
      : '(waiting for output…)';

  const [wrapLines, setWrapLines] = useState(true);

  const handleCopy = () => {
    if (logContent.length === 0) return;
    copyTextToClipboard(logContent.map((line) => getCopyableRowText(line)).join('\n'));
  };

  const downloadUrl = agentRunRoute(
    apiBase,
    routes.logsMerged,
    `/agent-runs/${encodeURIComponent(agentRunId)}/logs/merged`,
    agentRunRouteParams(agentRunId),
  );
  const summaryErrorMessage = summaryQuery.isError ? (summaryQuery.error as Error).message : null;
  const liveStatusValue =
    summaryQuery.data?.liveStreamStatus
    ?? sessionSnapshot?.status
    ?? (viewerState === 'live' ? 'live' : viewerState);
  const sessionBadges = sessionSnapshot
    ? [
        ['Session', sessionSnapshot.sessionId],
        ['Epoch', String(sessionSnapshot.sessionEpoch)],
        ['Container', sessionSnapshot.containerId],
        ['Thread', sessionSnapshot.threadId],
        ['Active Turn', sessionSnapshot.activeTurnId ?? null],
        ['Live', liveStatusValue],
      ].filter(([, value]) => value) as Array<[string, string]>
    : [];

  const panelBody = (
    <div className="stack live-logs-panel">
      {summaryErrorMessage ? <div className="notice error">{summaryErrorMessage}</div> : null}
      {expanded ? (
        <div className="button-group live-logs-toolbar">
          <label className="live-logs-wrap-toggle">
            <input type="checkbox" checked={wrapLines} onChange={(e) => setWrapLines(e.target.checked)} />
            <span className="small">Wrap lines</span>
          </label>
          <Button variant="ghost" size="sm" onClick={handleCopy}>Copy</Button>
          <a className="mm-button mm-button--secondary mm-button--sm" href={downloadUrl} target="_blank" rel="noreferrer">Download</a>
        </div>
      ) : null}
      <p className="small">
        Workflow run <code className="text-xs">{agentRunId}</code> — {statusLabel}
      </p>
      {sessionBadges.length > 0 ? (
        <div className="live-logs-session-badges">
          {sessionBadges.map(([label, value]) => (
            <span key={`${label}-${value}`} className="card live-logs-session-badge">
              <strong>{label}:</strong> <code className="text-xs break-all">{value}</code>
            </span>
          ))}
        </div>
      ) : null}
      {earlierOutput.omitted && logContent.length > 0 ? (
        <div className="notice warning live-logs-omitted-notice" role="status" aria-label="Earlier output omitted">
          <span>Earlier output omitted; showing the end of the log.</span>
          {earlierOutput.before != null ? (
            <Button
              variant="secondary"
              size="sm"
              disabled={loadEarlierMutation.isPending}
              onClick={() => {
                if (earlierOutput.before != null) {
                  loadEarlierMutation.mutate({ runId: agentRunId, before: earlierOutput.before });
                }
              }}
            >
              {loadEarlierMutation.isPending ? 'Loading earlier output…' : 'Load earlier output'}
            </Button>
          ) : null}
          <a href={downloadUrl} target="_blank" rel="noreferrer">Download full log</a>
          {loadEarlierMutation.isError ? (
            <span className="small">{(loadEarlierMutation.error as Error).message}</span>
          ) : null}
        </div>
      ) : null}
      <div className={`live-logs-viewer-shell ${wrapLines ? 'is-wrapped' : 'is-unwrapped'}`}>
        {logContent.length === 0 ? (
          <div className="live-logs-empty">{emptyLabel}</div>
        ) : (
          <div data-testid="live-logs-legacy-viewer" className="live-logs-legacy-viewer">
            <Virtuoso
              style={{ height: 400 }}
              data={logContent}
              computeItemKey={(_, row) => row.id}
              itemContent={(_, row) => renderTimelineRow(row, wrapLines, false, apiBase)}
            />
          </div>
        )}
      </div>
    </div>
  );

  if (!disclosure) {
    return panelBody;
  }

  return (
    <details
      className="stack"
      open={expanded}
    >
      <summary
        onClick={(e) => {
          e.preventDefault();
          setExpanded((prev) => !prev);
        }}
        style={{ cursor: 'pointer', fontWeight: 'bold', fontSize: '1.2rem', marginBottom: '0.5rem' }}
      >
        <span>Live Logs</span>
      </summary>
      {panelBody}
    </details>
  );
}

/**
 * Read-only bridge-event diagnostic projection (MoonLadderStudios/MoonMind#3640).
 *
 * The native Omnigent application is the only interactive Workflow Chat surface.
 * This panel projects durable evidence only — the normalized chat view, the Raw
 * Timeline escape hatch, runtime identity, compatibility/launch diagnostics,
 * terminal evidence, and harvested resource groups. It carries no composer,
 * approval cards, or interrupt/stop/clear/cancel/harvest/remove controls, so no
 * legacy bridge-control endpoint remains an easier policy bypass around the
 * scoped native path.
 */
type BridgeSessionLogsPanelProps = {
  apiBase: string;
  bridgeSessionId: string;
  isTerminal: boolean;
  projection: BridgeSessionProjection;
};

/** Rows naming the sequences a retention gap removed; nothing stands in for the events. */
function bridgeRetentionGapRows(bridgeSessionId: string, gap: BridgeRetentionGap): TimelineRow[] {
  const first = gap.requestedAfter + 1;
  const last = gap.earliestAvailable - 1;
  if (last < first) return [];
  const missing = first === last ? `Event ${first} is` : `Events ${first}–${last} are`;
  return [{
    id: `${bridgeSessionId}-retention-gap-${first}-${last}`,
    text: `${missing} outside the retained replay window. Use diagnostic artifacts for missing evidence.`,
    // A session row, so the chat view shows it too, not only the Raw Timeline.
    stream: 'session',
    kind: 'retention_gap',
    // Sorts between the last event before the gap and the first retained one.
    sequence: gap.earliestAvailable - 0.5,
    timestamp: null,
    sessionId: bridgeSessionId,
    sessionEpoch: null,
    containerId: null,
    threadId: null,
    turnId: null,
    activeTurnId: null,
    metadata: { degradedEvidence: true, missingFromSequence: first, missingToSequence: last },
    rowType: 'session',
  }];
}

function bridgeTerminalEnvelopeRow(
  bridgeSessionId: string,
  envelope: BridgeTerminalEnvelope,
  sequence: number,
): TimelineRow {
  const refs = [
    envelope.diagnosticsRef,
    envelope.captureManifestRef,
    envelope.initialSnapshotRef,
    envelope.finalSnapshotRef,
    envelope.rawEventsRef,
    envelope.normalizedEventsRef,
    envelope.externalStateRef,
  ].filter((ref): ref is string => Boolean(ref));
  const details = [
    envelope.failureClass ? `Failure class: ${envelope.failureClass}.` : '',
    envelope.failureCode ? `Reason: ${envelope.failureCode}.` : '',
    envelope.evidenceIncompleteReason ? `Evidence incomplete: ${envelope.evidenceIncompleteReason}` : '',
    envelope.cleanupState ? `Cleanup: ${envelope.cleanupState}.` : '',
    envelope.leaseReleaseState ? `Lease release: ${envelope.leaseReleaseState}.` : '',
    /configuration|profile|authori[sz]ation/i.test(`${envelope.failureClass ?? ''} ${envelope.failureCode ?? ''}`)
      ? 'Remediation: verify the provider profile, credentials, and execution authorization, then retry.'
      : '',
  ].filter(Boolean).join(' ');
  return {
    id: `${bridgeSessionId}-terminal-envelope`,
    text: [envelope.summary || `Session ${envelope.status}.`, details].filter(Boolean).join(' '),
    stream: 'system',
    kind: envelope.status === 'completed' ? 'response_completed' : 'response_failed',
    sequence,
    timestamp: null,
    sessionId: bridgeSessionId,
    sessionEpoch: null,
    containerId: null,
    threadId: null,
    turnId: null,
    activeTurnId: null,
    metadata: { terminalStatus: envelope.status, artifactRefs: refs, ...envelope },
    rowType: 'boundary',
  };
}

function parseStreamData<T>(schema: z.ZodType<T>, event: MessageEvent): T | null {
  try {
    const parsed = schema.safeParse(JSON.parse(String(event.data)));
    return parsed.success ? parsed.data : null;
  } catch {
    return null;
  }
}

function readErrorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/**
 * Each bridge binding gets its own history: a new binding remounts the view,
 * which aborts the previous binding's reads and stream.
 */
export function BridgeSessionLogsPanel(props: BridgeSessionLogsPanelProps) {
  return <BridgeSessionLogsView key={props.bridgeSessionId} {...props} />;
}

function BridgeSessionLogsView({
  apiBase,
  bridgeSessionId,
  isTerminal,
  projection,
}: BridgeSessionLogsPanelProps) {
  const [logContent, setLogContent] = useState<TimelineRow[]>([]);
  const [terminalEnvelope, setTerminalEnvelope] = useState<BridgeTerminalEnvelope | null>(null);
  const [streamEnded, setStreamEnded] = useState(false);
  // The `before` cursor of the page preceding the shown events, or null once
  // the oldest retained event is shown.
  const [earlierBefore, setEarlierBefore] = useState<number | null>(null);
  const [earlierPending, setEarlierPending] = useState(false);
  const [earlierError, setEarlierError] = useState<string | null>(null);
  // `lagging` when the stream stopped before the session ended, so events may
  // be missing until a catch-up read.
  const [history, setHistory] = useState<'loading' | 'failed' | 'current' | 'lagging' | 'reading'>('loading');
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [viewerState, setViewerState] = useState<LogViewerState>('starting');
  const [wrapLines, setWrapLines] = useState(true);
  const [liveAnnouncement, setLiveAnnouncement] = useState('');
  // The newest shown sequence. Pages and live events advance it, and the
  // stream and catch-up reads resume after it.
  const cursorRef = useRef<number | null>(null);
  const readsRef = useRef<AbortController | null>(null);
  // Changes when a catch-up replaces the shown window, so an earlier page read
  // for the old window cannot land and leave an unreachable hole.
  const windowRef = useRef(0);
  const streamedRef = useRef(false);
  const terminalEventSeenRef = useRef(false);
  const isVisible = usePageVisibility();
  const finished = streamEnded || terminalEnvelope != null;

  const shownRows = useMemo(
    () => (terminalEnvelope
      ? logContent.concat(
        bridgeTerminalEnvelopeRow(bridgeSessionId, terminalEnvelope, (logContent.at(-1)?.sequence ?? 0) + 1),
      )
      : logContent),
    [bridgeSessionId, logContent, terminalEnvelope],
  );
  const chatBlocks = useMemo(
    () => reduceTimelineRowsToChatBlocks(shownRows, bridgeSessionId, []),
    [bridgeSessionId, shownRows],
  );

  const [resourcesPoller] = useState(createResourceEvidencePoller);
  const resourcesQuery = useQuery({
    queryKey: ['omnigent-bridge-session-resources', bridgeSessionId],
    queryFn: () => fetchBridgeSessionResources(apiBase, bridgeSessionId),
    enabled: Boolean(bridgeSessionId),
    refetchInterval: (query) => resourcesPoller(query, isTerminal),
    retry: false,
  });

  // `replace` starts a new window at the newest page; `earlier` adds an older
  // page; `merge` adds events after the cursor.
  const applyPage = useCallback((page: BridgeEventsPage, mode: 'replace' | 'earlier' | 'merge') => {
    const rows = page.retentionGap
      ? mapEventsToTimelineRows(page).concat(bridgeRetentionGapRows(bridgeSessionId, page.retentionGap))
      : mapEventsToTimelineRows(page);
    if (mode === 'replace') windowRef.current += 1;
    if (mode !== 'earlier') {
      cursorRef.current = newestEventSequence(page.events, mode === 'replace' ? null : cursorRef.current);
    }
    setLogContent((prev) => mergeObservabilityTimelineRows(mode === 'replace' ? [] : prev, rows));
    if (mode !== 'merge') setEarlierBefore(page.hasEarlier ? earlierEventsCursor(page.events) : null);
    if (page.terminalEnvelope) setTerminalEnvelope(page.terminalEnvelope);
  }, [bridgeSessionId]);

  // The newest page only: the end of a session is where its outcome is.
  useEffect(() => {
    const reads = new AbortController();
    readsRef.current = reads;
    fetchBridgeSessionEventsPage(apiBase, bridgeSessionId, { tail: true }, reads.signal).then(
      (page) => {
        if (reads.signal.aborted) return;
        if (page) applyPage(page, 'replace');
        setHistory('current');
        setViewerState('live');
      },
      (error: unknown) => {
        if (reads.signal.aborted) return;
        setHistoryError(readErrorMessage(error));
        setHistory('failed');
      },
    );
    return () => reads.abort();
  }, [apiBase, applyPage, bridgeSessionId]);

  const streamEnabled = history === 'current' && !finished && !isTerminal && isVisible;

  // A stream that stops before the session ends (a hidden tab, or the workflow
  // finishing first) may miss events; read them when the panel is visible.
  useEffect(() => {
    if (streamEnabled) {
      streamedRef.current = true;
    } else if (streamedRef.current && !finished) {
      streamedRef.current = false;
      setHistory('lagging');
    }
  }, [finished, streamEnabled]);

  // Read only the events after the cursor, with the terminal envelope once the
  // session has ended. More than a page behind, show the newest page instead;
  // the skipped events stay reachable as earlier pages.
  useEffect(() => {
    const reads = readsRef.current;
    if (history !== 'lagging' || !isVisible || !reads) return;
    setHistory('reading');
    const catchUp = async () => {
      const page = await fetchBridgeSessionEventsPage(
        apiBase, bridgeSessionId, { after: cursorRef.current ?? 0 }, reads.signal,
      );
      if (reads.signal.aborted || !page) return;
      if (!page.hasMore) {
        applyPage(page, 'merge');
        return;
      }
      const newest = await fetchBridgeSessionEventsPage(apiBase, bridgeSessionId, { tail: true }, reads.signal);
      if (newest && !reads.signal.aborted) applyPage(newest, 'replace');
    };
    catchUp().then(
      () => {
        if (!reads.signal.aborted) setHistory('current');
      },
      (error: unknown) => {
        if (reads.signal.aborted) return;
        setHistoryError(readErrorMessage(error));
        setHistory('current');
      },
    );
  }, [apiBase, applyPage, bridgeSessionId, history, isVisible]);

  const loadEarlier = () => {
    const reads = readsRef.current;
    const before = earlierBefore;
    if (before == null || !reads || earlierPending) return;
    const shownWindow = windowRef.current;
    setEarlierPending(true);
    setEarlierError(null);
    fetchBridgeSessionEventsPage(apiBase, bridgeSessionId, { tail: true, before }, reads.signal).then(
      (page) => {
        if (reads.signal.aborted) return;
        setEarlierPending(false);
        if (shownWindow !== windowRef.current) return;
        if (page) applyPage(page, 'earlier');
        else setEarlierBefore(null);
      },
      (error: unknown) => {
        if (reads.signal.aborted) return;
        setEarlierPending(false);
        setEarlierError(readErrorMessage(error));
      },
    );
  };

  const handleBridgeEvent = (event: MessageEvent) => {
    const data = parseStreamData(ObservabilityEventSchema, event);
    if (!data) return; // Ignore malformed bridge events; the event index remains visible.
    const previous = cursorRef.current;
    cursorRef.current = newestEventSequence([data], previous);
    const rows = eventToTimelineRows(data);
    // A replay that overlaps shown events merges by row identity and sequence.
    setLogContent((prev) => (
      previous != null && data.sequence <= previous ? mergeObservabilityTimelineRows(prev, rows) : prev.concat(rows)
    ));
    if (!STREAMED_FRAGMENT_EVENT_KINDS.has(data.kind ?? '')) {
      setLiveAnnouncement('New session activity is available.');
    }
  };

  useResumableEventStream({
    url: bridgeSessionRoute(apiBase, bridgeSessionId, 'stream'),
    enabled: streamEnabled,
    lastSequence: () => cursorRef.current,
    isFinished: () => isTerminal || terminalEventSeenRef.current,
    listeners: {
      message: handleBridgeEvent,
      bridge_event: handleBridgeEvent,
      // The server ends the response after a gap. Resume from the retained
      // window so the reconnect never asks for the expired position again.
      retention_gap: (event) => {
        const gap = parseStreamData(BridgeRetentionGapSchema, event);
        if (!gap) return;
        cursorRef.current = Math.max(cursorRef.current ?? 0, gap.earliestAvailable - 1);
        setLogContent((prev) => mergeObservabilityTimelineRows(prev, bridgeRetentionGapRows(bridgeSessionId, gap)));
      },
      // The stream sends the terminal envelope after the last event, so
      // nothing is left to read.
      terminal: (event) => {
        terminalEventSeenRef.current = true;
        const envelope = parseStreamData(BridgeTerminalEnvelopeSchema, event);
        if (envelope) setTerminalEnvelope(envelope);
        setStreamEnded(true);
      },
    },
    onOpen: () => setViewerState('live'),
    onReconnecting: () => setViewerState('reconnecting'),
    onEnded: () => setViewerState('ended'),
    onExhausted: () => setViewerState('error'),
  });

  const shownState: LogViewerState = finished || isTerminal ? 'ended' : viewerState;
  const statusLabel =
    shownState === 'live'
      ? 'Connected'
      : shownState === 'reconnecting'
        ? 'Reconnecting...'
        : shownState === 'ended'
          ? 'Stream ended'
          : shownState === 'error'
            ? 'Disconnected - showing bridge event index'
            : 'Loading...';

  const handleCopy = () => {
    if (shownRows.length === 0) return;
    copyTextToClipboard(shownRows.map((line) => getCopyableRowText(line)).join('\n'));
  };

  return (
    <div className="stack live-logs-panel">
      {historyError ? <div className="notice error">{historyError}</div> : null}
      <div className="button-group live-logs-toolbar">
        <label className="live-logs-wrap-toggle">
          <input type="checkbox" checked={wrapLines} onChange={(event) => setWrapLines(event.target.checked)} />
          <span className="small">Wrap lines</span>
        </label>
        <Button variant="ghost" size="sm" onClick={handleCopy}>Copy</Button>
      </div>
      <p className="small">
        Bridge session <code className="text-xs">{bridgeSessionId}</code> - {statusLabel}
      </p>
      {projection.initialRetrieval ? (
        <div className="small stack" data-testid="omnigent-initial-retrieval">
          <p>
            Initial context: {String(projection.initialRetrieval.state ?? 'unknown')}
            {' · '}{Number(projection.initialRetrieval.resultCount ?? 0)} sources
            {projection.initialRetrieval.truncated ? ' · truncated' : ''}
            {projection.initialRetrieval.reason ? ` · ${String(projection.initialRetrieval.reason)}` : ''}
          </p>
          {Array.isArray(projection.initialRetrieval.collections) && projection.initialRetrieval.collections.length
            ? <p>Collections: {projection.initialRetrieval.collections.map(String).join(', ')}</p> : null}
          {projection.initialRetrieval.scope && typeof projection.initialRetrieval.scope === 'object'
            ? <p>Scope: {Object.entries(projection.initialRetrieval.scope as Record<string, unknown>).map(([key, value]) => `${key}=${String(value)}`).join(', ')}</p> : null}
          {projection.initialRetrieval.budgets && typeof projection.initialRetrieval.budgets === 'object'
            ? <p>Budgets: {Object.entries(projection.initialRetrieval.budgets as Record<string, unknown>).map(([key, value]) => `${key}=${String(value)}`).join(', ')}</p> : null}
          <p>
            Context consumed: {projection.initialRetrieval.firstMessageConsumedContextRef ? 'yes' : 'no'}
            {projection.initialRetrieval.firstMessageDigest ? <> · first message <code className="text-xs">{String(projection.initialRetrieval.firstMessageDigest)}</code></> : null}
            {projection.initialRetrieval.contextPackDigest ? <> · pack <code className="text-xs">{String(projection.initialRetrieval.contextPackDigest)}</code></> : null}
          </p>
          {projection.initialRetrieval.contextPackRef ? (
            <p>ContextPack artifact: <code className="text-xs break-all">{String(projection.initialRetrieval.contextPackRef)}</code></p>
          ) : null}
        </div>
      ) : null}
      <section className="card stack" aria-label="Omnigent runtime identity">
        <h3>Omnigent</h3>
        <dl className="details-grid">
          {([
            ['Provider Profile', projection.providerProfileId],
            ['Execution profile', projection.executionProfileRef],
            ['Launch policy', projection.launchPolicyRef],
            ['Host mode', projection.hostMode],
            ['Launch snapshot', projection.effectiveLaunchSnapshotRef],
            ['Source mode', projection.compatibilityProfile],
            ['Workflow', projection.workflowId],
            ['Agent run', projection.agentRunId],
            ['Bridge session', bridgeSessionId],
            ['Provider session', projection.providerSessionRef],
            ['Omnigent host', projection.omnigentHostRef],
            ['Omnigent runner', projection.omnigentRunnerRef],
            ['Credential generation', projection.credentialGeneration],
            ['Provider lease', projection.providerLeaseRef],
            ['Host binding', projection.hostBindingRef],
            ['Host lease', projection.hostLeaseRef],
          ] as Array<[string, string | number | undefined]>).filter(([, value]) => value !== undefined && value !== '').map(([label, value]) => (
            <div key={label}><dt>{label}</dt><dd><code className="text-xs break-all">{value}</code></dd></div>
          ))}
        </dl>
      </section>
      {projection.compatibilityDiagnostics ? (
        <section className="card stack" aria-label="Omnigent compatibility diagnostics">
          <h3>Compatibility diagnostics</h3>
          <dl className="details-grid">
            {Object.entries(projection.compatibilityDiagnostics)
              .filter(([, value]) => value !== undefined && value !== null && value !== '')
              .map(([key, value]) => (
                <div key={key}>
                  <dt>{formatStatusLabel(key.replace(/([A-Z])/g, '_$1'))}</dt>
                  <dd><code className="text-xs break-all">{Array.isArray(value) ? value.join(', ') || 'none' : String(value)}</code></dd>
                </div>
              ))}
          </dl>
        </section>
      ) : null}
      {terminalEnvelope ? <BridgeTerminalEvidence apiBase={apiBase} envelope={terminalEnvelope} /> : null}
      <details className="card bridge-resource-evidence" open={isTerminal}>
        <summary>Resource evidence — {resourcesQuery.data?.completeness || 'harvesting'}</summary>
        {resourcesQuery.isError ? <div className="notice error">{(resourcesQuery.error as Error).message}</div> : null}
        {resourcesQuery.data?.groups.some((group) => group.resources.length > 0) ? (
          <div className="stack" style={{ marginTop: '0.75rem' }}>
            {resourcesQuery.data.groups.filter((group) => group.resources.length > 0).map((group) => (
              <section key={group.groupKey} aria-label={group.title}>
                <h4>{group.title}</h4>
                <ul className="stack gap-1">
                  {group.resources.slice(0, 25).map((resource, index) => {
                    const href = resource.artifactRef ? artifactRefHref(apiBase, resource.artifactRef) : null;
                    return (
                      <li key={`${group.groupKey}-${resource.label}-${index}`}>
                        <span>{resource.label}</span>
                        {resource.path ? <code className="text-xs break-all"> — {resource.path}</code> : null}
                        {resource.sourceEventSequence != null ? <span className="small"> (event {resource.sourceEventSequence})</span> : null}
                        {href && resource.previewAvailable ? (
                          <a className="mm-button mm-button--secondary mm-button--sm" href={href} target="_blank" rel="noreferrer" aria-label={`Open ${resource.label}`}>Open</a>
                        ) : null}
                        {href && resource.downloadAvailable ? (
                          <a className="mm-button mm-button--secondary mm-button--sm" href={href} download aria-label={`Download ${resource.label}`}>Download</a>
                        ) : null}
                        {resource.relatedArtifactRefs?.map((ref, relatedIndex) => {
                          const relatedHref = artifactRefHref(apiBase, ref);
                          return relatedHref ? <a key={ref} className="mm-button mm-button--secondary mm-button--sm" href={relatedHref} target="_blank" rel="noreferrer" aria-label={`Open related evidence ${relatedIndex + 1} for ${resource.label}`}>Related evidence</a> : null;
                        })}
                        {resource.unavailableReason ? <div className="small">Unavailable: {resource.unavailableReason}</div> : null}
                      </li>
                    );
                  })}
                  {group.resources.length > 25 ? <li className="small">Showing 25 of {group.resources.length} resources. Use the capture manifest for the complete bounded index.</li> : null}
                </ul>
              </section>
            ))}
          </div>
        ) : <p className="small">{isTerminal ? 'No harvested resource evidence is available.' : 'Harvesting resource evidence…'}</p>}
      </details>
      {earlierBefore != null && shownRows.length > 0 ? (
        <div className="notice warning live-logs-omitted-notice" role="status" aria-label="Earlier bridge events omitted">
          <span>Showing the newest bridge events.</span>
          <Button variant="secondary" size="sm" disabled={earlierPending} onClick={loadEarlier}>
            {earlierPending ? 'Loading earlier events…' : 'Load earlier events'}
          </Button>
          {earlierError ? <span className="small">{earlierError}</span> : null}
        </div>
      ) : null}
      <div className={`live-logs-viewer-shell ${wrapLines ? 'is-wrapped' : 'is-unwrapped'}`}>
        {shownRows.length === 0 ? (
          <div className="live-logs-empty">(waiting for bridge session events...)</div>
        ) : (
          <div data-testid="chat-session-viewer" className="chat-session-viewer">
            <ChatSessionView
              apiBase={apiBase}
              chatBlocks={chatBlocks}
              rows={shownRows}
              wrapLines={wrapLines}
              resources={resourcesQuery.data?.groups.flatMap((group) => group.resources) || []}
              liveAnnouncement={liveAnnouncement}
            />
            <details className="raw-timeline-escape-hatch">
              <summary>Raw Timeline</summary>
              <div data-testid="live-logs-timeline-viewer" className="live-logs-viewer">
                <Virtuoso
                  style={{ height: 400 }}
                  data={shownRows}
                  computeItemKey={(_, row) => row.id}
                  itemContent={(_, row) => renderTimelineRow(row, wrapLines, true, apiBase)}
                />
              </div>
            </details>
          </div>
        )}
      </div>
    </div>
  );
}

function InterventionPanel({
  audit,
}: {
  audit: Array<{
    action: string;
    transport: string;
    summary: string;
    detail?: string | null | undefined;
    createdAt: string;
  }>;
}) {
  if (audit.length === 0) return null;
  return (
    <section className="stack">
      <div>
        <h3>Intervention</h3>
        <p className="small">
          Intervention history is shown here. Current workflow operations are available from the workflow actions menu.
        </p>
      </div>

      <div className="stack">
        <h4>Intervention History</h4>
        {(
          <ul className="stack" style={{ listStyle: 'none', padding: 0, margin: 0 }}>
            {audit.map((entry, index) => (
              <li key={`${entry.createdAt}-${entry.action}-${index}`} className="card">
                <strong>{entry.summary}</strong>
                <div className="small">{formatWhen(entry.createdAt)}</div>
                <div className="small">
                  <code>{entry.transport}</code>
                </div>
                {entry.detail ? <p className="small">{entry.detail}</p> : null}
              </li>
            ))}
          </ul>
        )}
      </div>
    </section>
  );
}

function StaticLogPanel({
  apiBase,
  agentRunId,
  stream,
  routes,
}: {
  apiBase: string;
  agentRunId: string;
  stream: 'stdout' | 'stderr';
  routes: AgentRunRouteTemplates;
}) {
  const [expanded, setExpanded] = useState(false);

  const streamQuery = useQuery({
    queryKey: ['agent-run-stream', agentRunId, stream],
    queryFn: () =>
      fetchStream(
        apiBase,
        agentRunId,
        stream,
        stream === 'stdout' ? routes.logsStdout : routes.logsStderr,
      ),
    enabled: !!agentRunId && expanded,
    retry: false,
  });

  const title = stream === 'stdout' ? 'Stdout' : 'Stderr';

  const downloadUrl = agentRunRoute(
    apiBase,
    stream === 'stdout' ? routes.logsStdout : routes.logsStderr,
    `/agent-runs/${encodeURIComponent(agentRunId)}/logs/${stream}`,
    agentRunRouteParams(agentRunId),
  );

  return (
    <LogPanel
      title={title}
      text={streamQuery.data}
      isLoading={streamQuery.isLoading}
      isError={streamQuery.isError}
      errorMessage={`Error loading ${stream}`}
      emptyMessage={`(no ${stream} output)`}
      downloadUrl={downloadUrl}
      onExpandedChange={setExpanded}
      ariaLabel={`${title} output`}
    />
  );
}

function DiagnosticsPanel({
  apiBase,
  agentRunId,
  routes,
}: {
  apiBase: string;
  agentRunId: string;
  routes: AgentRunRouteTemplates;
}) {
  const [expanded, setExpanded] = useState(false);

  const diagQuery = useQuery({
    queryKey: ['agent-run-diagnostics', agentRunId],
    queryFn: () => fetchDiagnostics(apiBase, agentRunId, routes.diagnostics),
    enabled: !!agentRunId && expanded,
    retry: false,
  });

  const downloadUrl = agentRunRoute(
    apiBase,
    routes.diagnostics,
    `/agent-runs/${encodeURIComponent(agentRunId)}/diagnostics`,
    agentRunRouteParams(agentRunId),
  );

  return (
    <LogPanel
      title="Diagnostics"
      text={diagQuery.data}
      isLoading={diagQuery.isLoading}
      isError={diagQuery.isError}
      errorMessage="Error loading diagnostics"
      emptyMessage="(no diagnostics output)"
      downloadUrl={downloadUrl}
      onExpandedChange={setExpanded}
      ariaLabel="Diagnostics output"
    />
  );
}

function TargetDiagnosticsPanel({
  diagnostics,
}: {
  diagnostics: z.infer<typeof TargetDiagnosticsSchema> | null | undefined;
}) {
  if (!diagnostics) return null;
  const hasTargets = diagnostics.targets.length > 0;

  if (!hasTargets && !diagnostics.degradedReason) return null;

  return (
    <section className="stack td-evidence-region">
      <h3>Target Diagnostics</h3>
      {diagnostics.degradedReason ? (
        <p className="small">Degraded: {formatStatusLabel(diagnostics.degradedReason)}</p>
      ) : null}
      {hasTargets ? (
        <div className="grid-2">
          {diagnostics.targets.map((target, index) => (
            <div
              className="card"
              key={`${target.targetKind}-${target.stepId || index}`}
            >
              <h4>{target.label}</h4>
              <p className="small">
                {target.targetKind === 'objective' ? 'Workflow objective' : `Step ${formatOptionalValue(target.stepId)}`}
              </p>
              {target.attachments.length > 0 ? (
                <ul className="step-detail-list">
                  {target.attachments.map((attachment, attachmentIndex) => (
                    <li key={`${attachment.artifactRef || attachment.filename || attachmentIndex}`}>
                      <strong>{attachment.filename || 'Attachment'}</strong>
                      {attachment.contentType ? <span className="small"> {attachment.contentType}</span> : null}
                      {attachment.artifactRef ? (
                        <>
                          {' '}
                          <code className="text-xs break-all">{attachment.artifactRef}</code>
                        </>
                      ) : null}
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="small">No attachments recorded for this target.</p>
              )}
              {target.refs.length > 0 ? (
                <div>
                  <h5>Evidence</h5>
                  <ul className="step-detail-list">
                    {target.refs.map((ref, refIndex) => (
                      <li key={`${ref.refKind}-${ref.artifactRef || ref.path || refIndex}`}>
                        <span>{formatStatusLabel(ref.refKind)}</span>{' '}
                        <code className="text-xs break-all">{ref.artifactRef || ref.path}</code>
                      </li>
                    ))}
                  </ul>
                </div>
              ) : null}
              {target.failures.length > 0 ? (
                <div>
                  <h5>Failures</h5>
                  <ul className="step-detail-list">
                    {target.failures.map((failure, failureIndex) => (
                      <li key={`${failure.phase}-${failureIndex}`}>
                        <strong>{formatStatusLabel(failure.phase)}:</strong> {failure.message}
                        {failure.evidenceRef ? (
                          <>
                            {' '}
                            <code className="text-xs break-all">{failure.evidenceRef}</code>
                          </>
                        ) : null}
                      </li>
                    ))}
                  </ul>
                </div>
              ) : null}
            </div>
          ))}
        </div>
      ) : (
        <p className="small">No target diagnostics were recorded.</p>
      )}
    </section>
  );
}

type RetryStepOption = {
  logicalStepId: string;
  title: string;
  isDefault: boolean;
};

/**
 * Steps a failed run can restart from: every step it started, up to the
 * earliest failed step, matching the server's default. The server makes the
 * final decision from Temporal history, which records a step's start before
 * the ledger sets startedAt, so a failed step counts as started without it.
 */
function retryStepOptions(
  rows: z.infer<typeof StepLedgerRowSchema>[],
  failedStepId: string | null | undefined,
): RetryStepOption[] {
  const isFailed = (row: z.infer<typeof StepLedgerRowSchema>) =>
    row.status === 'failed' || row.logicalStepId === failedStepId;
  const started = rows.filter((row) => Boolean(row.startedAt) || isFailed(row));
  const defaultRow = started.find(isFailed) || started[started.length - 1];
  if (!defaultRow) return [];
  return started
    .filter((row) => row.order <= defaultRow.order)
    .map((row) => ({
      logicalStepId: row.logicalStepId,
      title: row.title || row.logicalStepId,
      isDefault: row.logicalStepId === defaultRow.logicalStepId,
    }));
}

function RetryFromStepPanel({
  retry,
  options,
  selectedStepId,
  onSelectStep,
  onRetry,
  onRerun,
  canRerun,
  busy,
  taskEditingOn,
}: {
  retry: ExecutionDetail['retryFromStep'];
  options: RetryStepOption[];
  selectedStepId: string;
  onSelectStep: (stepId: string) => void;
  onRetry: (stepId: string | null) => void;
  onRerun: () => void;
  canRerun: boolean;
  busy: boolean;
  taskEditingOn: boolean;
}) {
  if (!retry) return null;
  const reason = retry.disabledReason || null;
  // Active and completed runs have nothing to retry; keep the panel quiet.
  if (!retry.available && (!reason || reason === 'state_not_eligible')) return null;
  const selected =
    options.find((option) => option.logicalStepId === selectedStepId) ||
    options.find((option) => option.isDefault) ||
    null;
  return (
    <section className="detail-section">
      <h3>Retry</h3>
      {retry.available ? (
        <>
          <p className="small">
            Retry continues this workflow from a step it already reached. Earlier steps keep
            their results; the chosen step and every step after it run again on the installed
            MoonMind version.
          </p>
          {options.length > 0 ? (
            <div className="stack">
              <label className="field-label" htmlFor="retry-from-step">
                Restart from
              </label>
              <select
                id="retry-from-step"
                value={selected?.logicalStepId || ''}
                disabled={busy}
                onChange={(event) => onSelectStep(event.target.value)}
              >
                {options.map((option) => (
                  <option key={option.logicalStepId} value={option.logicalStepId}>
                    {option.title}
                    {option.isDefault ? ' (failed step)' : ''}
                  </option>
                ))}
              </select>
            </div>
          ) : null}
          <div className="action-row">
            <Button variant="primary"
              type="button"
              disabled={busy}
              onClick={() => onRetry(selected?.logicalStepId || null)}
            >
              Retry from {selected && !selected.isDefault ? 'selected step' : 'failed step'}
            </Button>
            {taskEditingOn && canRerun ? (
              <Button variant="secondary" type="button" disabled={busy} onClick={onRerun}>
                Rerun from the start
              </Button>
            ) : null}
          </div>
        </>
      ) : (
        <p className="small">
          Retry from a step is unavailable: {describeWorkflowActionDisabledReason(reason)}
        </p>
      )}
    </section>
  );
}

function SessionContinuityPanel({
  apiBase,
  agentRunId,
  targetRuntime,
  isTerminal,
  invalidateWorkflowDetail,
  routes,
  optimisticMessages,
  setOptimisticMessages,
  compact = false,
}: {
  apiBase: string;
  agentRunId: string;
  targetRuntime: string | null | undefined;
  isTerminal: boolean;
  invalidateWorkflowDetail: () => void;
  routes: AgentRunRouteTemplates;
  optimisticMessages: OptimisticChatSessionMessage[];
  setOptimisticMessages: Dispatch<SetStateAction<OptimisticChatSessionMessage[]>>;
  compact?: boolean;
}) {
  const queryClient = useQueryClient();
  const canPollSessionCapabilities = isCodexManagedRuntime(targetRuntime);
  const summaryQuery = useQuery({
    queryKey: ['observability-summary', agentRunId],
    queryFn: () => fetchObservabilitySummary(apiBase, agentRunId, routes.observabilitySummary),
    enabled: !!agentRunId,
    staleTime: 1000 * 10,
    refetchInterval: (query) => {
      if (!canPollSessionCapabilities || query.state.error) {
        return false;
      }
      if (!query.state.data?.sessionSnapshot) {
        return getSessionCapabilityRefetchInterval(isTerminal, false, false);
      }
      if (isTerminal) {
        return false;
      }
      return SESSION_PROJECTION_POLL_MS;
    },
    retry: false,
  });
  const summary = summaryQuery.data;
  const sessionSnapshot = summary?.sessionSnapshot ?? null;
  const interventionCapabilities = summary?.interventionCapabilities ?? InterventionCapabilitiesSchema.parse({});
  const sessionId = sessionSnapshot?.sessionId ?? null;
  const [followUpMessage, setFollowUpMessage] = useState('');
  const [panelError, setPanelError] = useState<string | null>(null);
  const { requestConfirmation, confirmationDialog } = useActionConfirmation();
  const optimisticMessageSequenceRef = useRef(0);

  const projectionQuery = useQuery({
    queryKey: ['agent-run-session-projection', agentRunId, sessionId],
    queryFn: () => {
      if (!sessionId) return Promise.resolve(null);
      return fetchArtifactSessionProjection(apiBase, agentRunId, sessionId, routes.artifactSession);
    },
    enabled: Boolean(agentRunId && sessionId && summaryQuery.isSuccess),
    refetchInterval: (query) => {
      return getSessionProjectionRefetchInterval(
        isTerminal,
        Boolean(query.state.data),
        Boolean(query.state.error),
      );
    },
    retry: false,
  });

  const resourcesQuery = useQuery({
    queryKey: ['session-resources', sessionId],
    queryFn: () => {
      if (!sessionId) return Promise.resolve(null);
      return fetchSessionResources(apiBase, agentRunId, sessionId, routes.sessionResources);
    },
    enabled: Boolean(agentRunId && sessionId && summaryQuery.isSuccess),
    refetchInterval: (query) => {
      return getSessionProjectionRefetchInterval(
        isTerminal,
        Boolean(query.state.data),
        Boolean(query.state.error),
      );
    },
    retry: false,
  });

  const controlMutation = useMutation({
    mutationFn: async (body: ArtifactSessionControlRequest) => {
      if (!sessionId) throw new Error('Managed session is unavailable.');
      return controlArtifactSession(apiBase, agentRunId, sessionId, body, routes.artifactSessionControl);
    },
    onSuccess: (result) => {
      setPanelError(null);
      void queryClient.setQueryData(
        ['agent-run-session-projection', agentRunId, sessionId],
        result.projection,
      );
      void queryClient.invalidateQueries({ queryKey: ['observability-summary', agentRunId] });
      invalidateWorkflowDetail();
      if (result.action === 'continue_same_session') {
        setFollowUpMessage('');
      }
    },
    onError: (error: Error) => setPanelError(error.message),
  });

  const followUpMutation = useMutation({
    mutationFn: async (event: ChatSessionMessageEvent) => {
      if (!sessionId) throw new Error('Managed session is unavailable.');
      return controlArtifactSession(
        apiBase,
        agentRunId,
        sessionId,
        chatSessionMessageEventToControlRequest(event),
        routes.artifactSessionControl,
      );
    },
    onSuccess: (result, event) => {
      setPanelError(null);
      setOptimisticMessages((messages) =>
        messages.filter((message) => message.clientEventKey !== event.clientEventKey),
      );
      void queryClient.setQueryData(
        ['agent-run-session-projection', agentRunId, sessionId],
        result.projection,
      );
      void queryClient.invalidateQueries({ queryKey: ['observability-summary', agentRunId] });
      invalidateWorkflowDetail();
      setFollowUpMessage('');
    },
    onError: (error: Error, event) => {
      setPanelError(error.message);
      setOptimisticMessages((messages) =>
        messages.map((message) =>
          message.clientEventKey === event.clientEventKey
            ? { ...message, status: 'failed', error: error.message }
            : message,
        ),
      );
    },
  });

  if (summaryQuery.isLoading) {
    return (
      <section className="stack">
        <h3>Session Continuity</h3>
        <p className="small">Loading session capabilities...</p>
      </section>
    );
  }
  if (summaryQuery.isLoadingError) {
    return null;
  }
  if (!sessionId) {
    return null;
  }
  if (projectionQuery.isLoading) {
    return (
      <section className="stack">
        <h3>Session Continuity</h3>
        <p className="small">Loading session continuity...</p>
      </section>
    );
  }
  if (projectionQuery.isLoadingError) {
    return (
      <section className="stack">
        <h3>Session Continuity</h3>
        <div className="notice error">{(projectionQuery.error as Error).message}</div>
      </section>
    );
  }
  if (!projectionQuery.data) {
    if (isTerminal) {
      return null;
    }
    return (
      <section className="stack">
        <h3>Session Continuity</h3>
        <p className="small">Waiting for session continuity artifacts...</p>
      </section>
    );
  }

  const projection = projectionQuery.data;
  const sessionResources = resourcesQuery.data?.resources ?? [];
  const sessionResourceGroups = Array.from(
    sessionResources.reduce((groups, resource) => {
      const key = resource.groupKey || 'resources';
      const existing = groups.get(key) ?? { title: resource.groupTitle, resources: [] as typeof sessionResources };
      existing.resources.push(resource);
      groups.set(key, existing);
      return groups;
    }, new Map<string, { title: string; resources: typeof sessionResources }>()),
  );
  const latestBadges = [
    ['Latest Summary', projection.latest_summary_ref?.artifact_id ?? null],
    ['Latest Checkpoint', projection.latest_checkpoint_ref?.artifact_id ?? null],
    ['Latest Control', projection.latest_control_event_ref?.artifact_id ?? null],
    ['Latest Reset', projection.latest_reset_boundary_ref?.artifact_id ?? null],
  ].filter(([, artifactId]) => artifactId !== null) as Array<[string, string]>;
  const busy = controlMutation.isPending || followUpMutation.isPending;
  const canSendFollowUp = Boolean(sessionId && interventionCapabilities.sendFollowUp && !isTerminal);
  const canClearSession = Boolean(sessionId && interventionCapabilities.clearSession && !isTerminal);
  const canInterruptTurn = Boolean(sessionId && interventionCapabilities.interruptTurn && !isTerminal);
  const canCancelSession = Boolean(sessionId && interventionCapabilities.cancelSession && !isTerminal);
  const unavailableReason = (capabilityAvailable: boolean, actionLabel: string) => {
    if (busy) return 'Session control request in progress.';
    if (isTerminal) return `${actionLabel} unavailable because this workflow is terminal.`;
    if (!sessionId) return `${actionLabel} unavailable because the managed session is unavailable.`;
    if (!capabilityAvailable) return `${actionLabel} is not supported for this session.`;
    return null;
  };
  const sendDisabledReason = followUpMessage.trim()
    ? unavailableReason(canSendFollowUp, 'Follow-up')
    : (canSendFollowUp ? 'Enter a message to send a follow-up.' : unavailableReason(canSendFollowUp, 'Follow-up'));
  const clearDisabledReason = unavailableReason(canClearSession, 'Clear / Reset');
  const interruptDisabledReason =
    unavailableReason(canInterruptTurn, 'Interrupt turn')
    ?? (sessionSnapshot?.activeTurnId ? null : 'No turn is running.');
  const cancelDisabledReason = unavailableReason(canCancelSession, 'Cancel session');

  const submitFollowUp = () => {
    const message = followUpMessage.trim();
    if (!message || !sessionId) return;
    const event: ChatSessionMessageEvent = {
      type: 'chat_session.message_submitted',
      clientEventKey: `MM-1015:MM-977:${sessionId}:${sessionSnapshot?.sessionEpoch ?? projection.session_epoch}:${optimisticMessageSequenceRef.current++}`,
      sessionId,
      sessionEpoch: sessionSnapshot?.sessionEpoch ?? projection.session_epoch,
      message,
    };
    setPanelError(null);
    setOptimisticMessages((messages) => [
      ...messages.filter((pending) => pending.clientEventKey !== event.clientEventKey),
      { ...event, status: 'pending' },
    ]);
    followUpMutation.mutate(event);
  };

  const clearSession = () => {
    requestConfirmation({
      title: 'Clear session?',
      subject: 'Managed session',
      compactId: projection.session_id,
      consequence:
        'Starts a new context boundary: the agent continues without the earlier conversation. This cannot be undone.',
      confirmLabel: 'Clear session',
      danger: true,
      onConfirm: () => {
        const requestId = crypto.randomUUID();
        setPanelError(null);
        controlMutation.mutate({
          schemaVersion: 1,
          controlRequestId: requestId,
          idempotencyKey: requestId,
          action: 'clear_session',
          expectedSessionEpoch: sessionSnapshot?.sessionEpoch ?? projection.session_epoch,
          reason: 'Operator confirmed clear session',
        });
      },
    });
  };

  const interruptTurn = () => {
    const activeTurnId = sessionSnapshot?.activeTurnId;
    if (!activeTurnId) return;
    const requestId = crypto.randomUUID();
    setPanelError(null);
    controlMutation.mutate({
      schemaVersion: 1,
      controlRequestId: requestId,
      idempotencyKey: requestId,
      action: 'interrupt_turn',
      expectedSessionEpoch: sessionSnapshot?.sessionEpoch ?? projection.session_epoch,
      expectedTurnId: activeTurnId,
    });
  };

  const cancelSession = () => {
    requestConfirmation({
      title: 'Cancel session?',
      subject: 'Managed session',
      compactId: projection.session_id,
      consequence: 'Stops the managed session; it takes no further turns. This cannot be undone.',
      confirmLabel: 'Cancel session',
      danger: true,
      onConfirm: () => {
        const requestId = crypto.randomUUID();
        setPanelError(null);
        controlMutation.mutate({
          schemaVersion: 1,
          controlRequestId: requestId,
          idempotencyKey: requestId,
          action: 'cancel_session',
          expectedSessionEpoch: sessionSnapshot?.sessionEpoch ?? projection.session_epoch,
          reason: 'Operator confirmed stop session',
        });
      },
    });
  };

  const renderControlButton = ({
    label,
    variant,
    disabledReason,
    onClick,
    hiddenWhenUnavailable = false,
  }: {
    label: string;
    variant: 'primary' | 'secondary' | 'danger';
    disabledReason: string | null;
    onClick: () => void;
    hiddenWhenUnavailable?: boolean;
  }) => {
    const disabled = Boolean(disabledReason);
    if (!compact && hiddenWhenUnavailable && disabled) return null;
    return (
      <span className="chat-session-control-action">
        <Button
          type="button"
          variant={variant}
          disabled={disabled}
          onClick={onClick}
          aria-describedby={disabled ? `session-control-${label.toLowerCase().replace(/[^a-z0-9]+/g, '-')}-reason` : undefined}
        >
          {label}
        </Button>
        {disabled && compact ? (
          <span
            id={`session-control-${label.toLowerCase().replace(/[^a-z0-9]+/g, '-')}-reason`}
            className="chat-session-disabled-reason"
          >
            {disabledReason}
          </span>
        ) : null}
      </span>
    );
  };

  return (
    <section className={`stack ${compact ? 'chat-session-controls' : ''}`}>
      <div>
        <h3>{compact ? 'Session Controls' : 'Session Continuity'}</h3>
        {!compact ? (
          <p className="small">
            Continuity artifacts are durable evidence and drill-down for this session.
          </p>
        ) : null}
        <p className="small">
          Session <code>{projection.session_id}</code> — Epoch {projection.session_epoch}
        </p>
      </div>

      {panelError ? <div className="notice error">{panelError}</div> : null}
      <QueryStaleNotice query={summaryQuery} />
      <QueryStaleNotice query={projectionQuery} />

      {!compact ? <div className="grid-2">
        <Card label="Session ID">
          <code className="text-xs break-all">{projection.session_id}</code>
        </Card>
        <Card label="Current Epoch">{projection.session_epoch}</Card>
      </div> : null}

      {!compact && latestBadges.length > 0 ? (
        <div className="actions">
          {latestBadges.map(([label, artifactId]) => (
            <span key={`${label}-${artifactId}`} className="card">
              <strong>{label}:</strong> <code className="text-xs">{artifactId}</code>
            </span>
          ))}
        </div>
      ) : null}

      {!compact && sessionResources.length > 0 ? (
        <div className="stack">
          <h4>Resource Evidence</h4>
          {sessionResourceGroups.map(([groupKey, group]) => (
          <details key={groupKey} className="card" open={group.resources.length <= 8}>
            <summary>{group.title} ({group.resources.length})</summary>
            <div className="grid-2" style={{ marginTop: '0.5rem' }}>
            {group.resources.map((resource) => {
              const label = resource.label || resource.artifactId;
              const contentHref = resource.contentUrl
                ? resolveApiBaseTemplate(apiBase, resource.contentUrl)
                : buildArtifactDownloadHref(apiBase, resource.artifactId);
              const downloadHref = resource.downloadUrl
                ? resolveApiBaseTemplate(apiBase, resource.downloadUrl)
                : buildArtifactDownloadHref(apiBase, resource.artifactId);
              return (
                <div key={resource.resourceId || resource.artifactId} className="card">
                  <strong>{label}</strong>
                  <div className="small">{resource.completenessStatus === 'pending' ? 'Harvesting…' : resource.completenessStatus}</div>
                  <code className="text-xs break-all">{resource.artifactId}</code>
                  {resource.unavailableReason ? <p className="small notice warning">{resource.unavailableReason}</p> : null}
                  <div className="actions" style={{ marginTop: '0.5rem' }}>
                    {resource.previewAvailable ? <a aria-label={`Open ${label}`} className="mm-button mm-button--secondary mm-button--sm" href={contentHref} target="_blank" rel="noreferrer">
                      Open
                    </a> : null}
                    {resource.downloadAvailable ? <a aria-label={`Download ${label}`} className="mm-button mm-button--secondary mm-button--sm" href={downloadHref} target="_blank" rel="noreferrer">
                      Download
                    </a> : null}
                  </div>
                </div>
              );
            })}
            </div>
          </details>
          ))}
        </div>
      ) : null}

      {!compact ? <div className="stack">
        {projection.grouped_artifacts.map((group) => (
          <div key={group.group_key} className="card">
            <strong>{group.title}</strong>
            <div className="stack gap-1" style={{ marginTop: '0.5rem' }}>
              {group.artifacts.length === 0 ? (
                <span className="small">No artifacts.</span>
              ) : (
                group.artifacts.map((artifact) => (
                  <code key={artifact.artifactId} className="text-xs break-all">
                    {artifact.artifactId}
                  </code>
                ))
              )}
            </div>
          </div>
        ))}
      </div> : null}

      <div className="stack">
        {optimisticMessages.length > 0 ? (
          <div className="chat-session-message-list" aria-label="Pending session messages">
            {optimisticMessages.map((message) => (
              <div
                key={message.clientEventKey}
                className={`chat-session-message chat-session-message-${message.status}`}
                data-client-event-key={message.clientEventKey}
              >
                <div className="chat-session-message-meta">
                  Operator message · {message.status === 'pending' ? 'Sending' : 'Failed'}
                </div>
                <div className="chat-session-message-text">{message.message}</div>
                {message.error ? (
                  <div className="chat-session-message-error">{message.error}</div>
                ) : null}
              </div>
            ))}
          </div>
        ) : null}
        <label htmlFor="session-follow-up">Follow-up message</label>
        <textarea
          id="session-follow-up"
          value={followUpMessage}
          onChange={(event) => setFollowUpMessage(event.target.value)}
          rows={3}
          placeholder="Send a follow-up turn to the managed Codex session."
          disabled={busy || !canSendFollowUp}
          aria-describedby={sendDisabledReason && (busy || !canSendFollowUp) ? 'session-follow-up-disabled-reason' : undefined}
        />
        {sendDisabledReason && (busy || !canSendFollowUp) ? (
          <p id="session-follow-up-disabled-reason" className="chat-session-disabled-reason">
            {sendDisabledReason}
          </p>
        ) : null}
        <div className="actions chat-session-control-actions">
          {renderControlButton({
            label: 'Continue session',
            variant: 'secondary',
            disabledReason: busy || !followUpMessage.trim() || !canSendFollowUp ? sendDisabledReason : null,
            onClick: submitFollowUp,
            hiddenWhenUnavailable: true,
          })}
          {renderControlButton({
            label: 'Clear / Reset',
            variant: 'secondary',
            disabledReason: clearDisabledReason,
            onClick: clearSession,
            hiddenWhenUnavailable: true,
          })}
          {renderControlButton({
            label: 'Interrupt turn',
            variant: 'secondary',
            disabledReason: interruptDisabledReason,
            onClick: interruptTurn,
            hiddenWhenUnavailable: true,
          })}
          {renderControlButton({
            label: 'Cancel session',
            variant: 'danger',
            disabledReason: cancelDisabledReason,
            onClick: cancelSession,
            hiddenWhenUnavailable: true,
          })}
        </div>
      </div>
      {confirmationDialog}
    </section>
  );
}

type MissingAgentRunState = 'waiting_for_launch' | 'binding_missing' | 'launch_failed';

function inferMissingAgentRunState(execution: z.infer<typeof ExecutionDetailSchema>): MissingAgentRunState {
  const lifecycleState = (execution.rawState || execution.state || execution.status || '').toLowerCase();
  const temporalStatus = (execution.temporalStatus || execution.closeStatus || '').toLowerCase();
  const hasProgress = Boolean(
    execution.startedAt ||
      (execution.updatedAt && execution.createdAt && execution.updatedAt !== execution.createdAt),
  );

  if (
    execution.closedAt ||
    TERMINAL_STATES.has(lifecycleState) ||
    TERMINAL_RUN_STATUSES.has(lifecycleState) ||
    TERMINAL_RUN_STATUSES.has(temporalStatus)
  ) {
    return 'launch_failed';
  }

  if (lifecycleState === 'executing' || lifecycleState === 'running') {
    return hasProgress ? 'binding_missing' : 'waiting_for_launch';
  }

  return 'waiting_for_launch';
}

function renderMissingAgentRunCopy(state: MissingAgentRunState): string {
  if (state === 'launch_failed') {
    return 'This execution ended before a managed runtime observability record was created.';
  }
  if (state === 'binding_missing') {
    return 'This execution is running but has not received its managed runtime binding yet.';
  }
  return 'Waiting for managed runtime launch to create live logs.';
}

function remediationArtifactType(artifact: z.infer<typeof ArtifactSummarySchema>): string | null {
  const metadataType = metadataString(artifact.metadata, 'artifact_type', 'artifactType');
  if (metadataType.startsWith('remediation.')) return metadataType;
  return artifact.links.find((link) => link.linkType.startsWith('remediation.'))?.linkType ?? null;
}

function remediationArtifactLabel(type: string): string {
  const labels: Record<string, string> = {
    'remediation.context': 'Context',
    'remediation.plan': 'Plan',
    'remediation.attempt': 'Attempt',
    'remediation.decision_log': 'Decision Log',
    'remediation.action_request': 'Action Request',
    'remediation.action_result': 'Action Result',
    'remediation.verification': 'Verification',
    'remediation.summary': 'Summary',
  };
  return labels[type] ?? type.replace(/^remediation\./, '').replaceAll('_', ' ');
}

function remediationListValue(items: string[] | null | undefined): string {
  return items && items.length > 0 ? items.join(', ') : '—';
}

function remediationActionLabel(kind: string): string {
  const labels: Record<string, string> = {
    'execution.pause': 'Pause workflow',
    'execution.resume': 'Resume workflow',
    'execution.cancel': 'Cancel workflow',
    'execution.force_terminate': 'Force terminate workflow',
    'execution.request_rerun_same_workflow': 'Rerun workflow',
    'execution.start_fresh_rerun': 'Start fresh rerun',
    'checkpoint_branch.create_from_remediation_context': 'Create corrective branch',
    'session.interrupt_turn': 'Interrupt turn',
    'session.cancel': 'Cancel session',
  };
  return labels[kind] ?? kind;
}

function RemediationCapabilityMatrix({
  rows,
}: {
  rows: z.infer<typeof RemediationActionCapabilitySchema>[];
}) {
  if (rows.length === 0) return null;
  return (
    <details>
      <summary>
        Operator API action diagnostics ({rows.filter((row) => row.requestable).length} available / {rows.length} catalog)
      </summary>
      <ul className="td-remediation-list">
        {rows.map((row) => (
          <li key={row.actionKind}>
            <code>{row.actionKind}</code>:{' '}
            {row.requestable
              ? 'requestable'
              : `disabled — ${remediationListValue(row.blockedReasons)}`}
          </li>
        ))}
      </ul>
    </details>
  );
}

// Post-action verification (issue #3622) publishes a compact classification into
// the verification artifact metadata so the dashboard can render the trusted
// repair-verification outcome separately from action delivery without fetching
// the artifact body.
function remediationVerificationSummary(
  artifact: z.infer<typeof ArtifactSummarySchema>,
): { outcome: string; delivery: string; verifierKind: string } | null {
  const outcome = metadataString(artifact.metadata, 'verificationOutcome');
  if (!outcome) return null;
  return {
    outcome,
    delivery: metadataString(artifact.metadata, 'verificationDeliveryStatus'),
    verifierKind: metadataString(artifact.metadata, 'verificationVerifierKind'),
  };
}

function RemediationArtifactRefs({
  apiBase,
  refs,
}: {
  apiBase: string;
  refs: Record<string, string> | null | undefined;
}) {
  const entries = Object.entries(refs || {}).filter(([, ref]) => Boolean(ref));
  if (entries.length === 0) return <>—</>;
  return (
    <span className="live-logs-artifact-links">
      {entries.map(([kind, ref]) => {
        const href = artifactRefHref(apiBase, ref);
        return href ? (
          <a key={`${kind}:${ref}`} href={href} target="_blank" rel="noreferrer">
            <code className="text-xs break-all">{ref}</code>
          </a>
        ) : (
          <code key={`${kind}:${ref}`} className="text-xs break-all">{ref}</code>
        );
      })}
    </span>
  );
}

function RemediationCheckpointBranches({
  branches,
  apiBase,
}: {
  branches: z.infer<typeof RemediationLinkSchema>['checkpointBranches'];
  apiBase: string;
}) {
  if (!branches || branches.length === 0) return null;
  return (
    <div className="td-remediation-live">
      <strong>Checkpoint branches</strong>
      <ul className="td-remediation-list">
        {branches.map((branch) => (
          <li key={`${branch.workflowId}:${branch.branchId}`} className="card">
            <a href={dependencyHref(branch.workflowId)}>
              <code className="text-xs break-all">{branch.branchId}</code>
            </a>
            <div className="grid-2">
              <Card label="Target Workflow"><code className="text-xs break-all">{branch.workflowId}</code></Card>
              <Card label="Turn">{branch.branchTurnId || '—'}</Card>
              <Card label="Checkpoint"><RemediationArtifactRefs apiBase={apiBase} refs={branch.checkpointRef ? { checkpoint: branch.checkpointRef } : null} /></Card>
              <Card label="Context"><RemediationArtifactRefs apiBase={apiBase} refs={branch.contextArtifactRef ? { context: branch.contextArtifactRef } : null} /></Card>
              <Card label="Head status">{branch.headStatus ? formatStatusLabel(branch.headStatus) : '—'}</Card>
              <Card label="Attempt / version">{branch.headAttemptOrdinal != null && branch.headVersion != null ? `${branch.headAttemptOrdinal} / ${branch.headVersion}` : '—'}</Card>
              <Card label="Branch lifecycle">{branch.branchState ? formatStatusLabel(branch.branchState) : '—'}</Card>
              <Card label="Selected step">{branch.logicalStepId || '—'}</Card>
              <Card label="Workspace policy">{branch.workspacePolicy || '—'}</Card>
              <Card label="Runtime context">{branch.runtimeContextPolicy || '—'}</Card>
              <Card label="Base branch"><code className="text-xs break-all">{branch.gitBaseBranch || '—'}</code></Card>
              <Card label="Isolated work branch"><code className="text-xs break-all">{branch.gitWorkBranch || '—'}</code></Card>
              <Card label="Workspace head"><code className="text-xs break-all">{branch.currentHeadCommit || branch.headWorkspaceDigest || '—'}</code></Card>
              <Card label="Publication">{branch.publishStatus || 'not published'}</Card>
              <Card label="Resulting PR">{branch.pullRequestUrl ? <a href={branch.pullRequestUrl}>Open pull request</a> : '—'}</Card>
              <Card label="Promotion">{branch.promotedAt ? `promoted ${formatWhen(branch.promotedAt)}` : 'not promoted'}</Card>
              <Card label="Archive / cleanup">{branch.archivedAt ? `archived ${formatWhen(branch.archivedAt)}` : branch.archiveReason || 'active'}</Card>
              <Card label="Turn execution">{branch.turnState ? formatStatusLabel(branch.turnState) : 'not started'}</Card>
              <Card label="Resulting Agent Run"><code className="text-xs break-all">{branch.runtimeAgentRunId || '—'}</code></Card>
              <Card label="Provider session"><code className="text-xs break-all">{branch.providerSessionId || '—'}</code></Card>
              <Card label="Turn instructions"><RemediationArtifactRefs apiBase={apiBase} refs={branch.instructionRef ? { instructions: branch.instructionRef } : null} /></Card>
              <Card label="Turn timing">{branch.turnStartedAt ? `${formatWhen(branch.turnStartedAt)}${branch.turnCompletedAt ? ` → ${formatWhen(branch.turnCompletedAt)}` : ' → running'}` : 'pending'}</Card>
              <Card label="Output artifacts"><RemediationArtifactRefs apiBase={apiBase} refs={branch.outputArtifacts} /></Card>
              <Card label="Comparison artifacts"><RemediationArtifactRefs apiBase={apiBase} refs={branch.comparisonArtifacts} /></Card>
              <Card label="Root candidate"><code className="text-xs break-all">{branch.rootCheckpointRef || '—'}</code></Card>
              <Card label="Current candidate"><code className="text-xs break-all">{branch.headCheckpointRef || '—'}</code></Card>
              <Card label="Candidate digest"><code className="text-xs break-all">{branch.headWorkspaceDigest || '—'}</code></Card>
              <Card label="Latest verification">
                {branch.latestVerificationVerdict || '—'}{' '}
                <RemediationArtifactRefs apiBase={apiBase} refs={branch.latestVerificationRef ? { verification: branch.latestVerificationRef } : null} />
              </Card>
              <Card label="Next attempt baseline"><code className="text-xs break-all">{branch.nextActionBaseline ? `${branch.nextActionBaseline.checkpointRef} @ v${branch.nextActionBaseline.headVersion}` : '—'}</code></Card>
              <Card label="Remaining work"><RemediationArtifactRefs apiBase={apiBase} refs={branch.remainingWorkRef ? { remainingWork: branch.remainingWorkRef } : null} /></Card>
            </div>
            {branch.turns.length > 0 ? (
              <div className="td-remediation-live">
                <strong>{`Checkpoint Branch turns (${branch.turns.length})`}</strong>
                <ol
                  className="td-remediation-list"
                  aria-label={`Checkpoint Branch turns for ${branch.branchId}`}
                >
                  {branch.turns.map((turn) => (
                    <li key={turn.branchTurnId} className="card">
                      <div className="grid-2">
                        <Card label="Turn ID"><code className="text-xs break-all">{turn.branchTurnId}</code></Card>
                        <Card label="Parent turn"><code className="text-xs break-all">{turn.parentTurnId || 'root'}</code></Card>
                        <Card label="Turn state">{formatStatusLabel(turn.status)}</Card>
                        <Card label="Step Execution"><code className="text-xs break-all">{turn.createdStepExecutionId || '—'}</code></Card>
                        <Card label="Agent Run"><code className="text-xs break-all">{turn.runtimeAgentRunId || '—'}</code></Card>
                        <Card label="Provider session"><code className="text-xs break-all">{turn.providerSessionId || '—'}</code></Card>
                        <Card label="Instructions"><RemediationArtifactRefs apiBase={apiBase} refs={{ instructions: turn.instructionRef }} /></Card>
                        <Card label="Source checkpoint"><RemediationArtifactRefs apiBase={apiBase} refs={{ checkpoint: turn.sourceCheckpointRef }} /></Card>
                        <Card label="Context bundle"><RemediationArtifactRefs apiBase={apiBase} refs={turn.contextBundleRef ? { context: turn.contextBundleRef } : null} /></Card>
                        <Card label="Step manifest"><RemediationArtifactRefs apiBase={apiBase} refs={turn.stepExecutionManifestRef ? { manifest: turn.stepExecutionManifestRef } : null} /></Card>
                        <Card label="Work branch"><code className="text-xs break-all">{turn.gitWorkBranch || branch.gitWorkBranch || '—'}</code></Card>
                        <Card label="Timing">
                          {turn.startedAt
                            ? `${formatWhen(turn.startedAt)}${turn.completedAt ? ` → ${formatWhen(turn.completedAt)}` : ' → running'}`
                            : `created ${formatWhen(turn.createdAt)}`}
                        </Card>
                        <Card label="Output"><RemediationArtifactRefs apiBase={apiBase} refs={turn.outputArtifacts} /></Card>
                        <Card label="Comparison"><RemediationArtifactRefs apiBase={apiBase} refs={turn.comparisonArtifacts} /></Card>
                      </div>
                    </li>
                  ))}
                </ol>
              </div>
            ) : null}
          </li>
        ))}
      </ul>
    </div>
  );
}

function branchVerificationPhase(
  branch: z.infer<typeof RemediationLinkSchema>['checkpointBranches'][number],
): { phase: 'pending' | 'running' | 'terminal'; label: string } {
  const verdict = String(branch.latestVerificationVerdict || '').trim();
  if (verdict) return { phase: 'terminal', label: verdict };
  if (branch.latestVerificationRef) {
    return { phase: 'running', label: 'Verification running' };
  }
  return { phase: 'pending', label: 'Verification pending' };
}

function RemediationVerificationSummary({
  branches,
  outcome,
}: {
  branches: z.infer<typeof RemediationLinkSchema>['checkpointBranches'];
  outcome?: string | null | undefined;
}) {
  if ((!branches || branches.length === 0) && !outcome) return null;
  return (
    <div className="td-remediation-live" aria-label="Repair verification">
      <strong>Repair verification</strong>
      {outcome ? <p className="small">Target-level outcome: {outcome}</p> : null}
      <ul className="td-remediation-list">
        {branches.map((branch) => {
          const { phase, label } = branchVerificationPhase(branch);
          return (
            <li key={`verify:${branch.workflowId}:${branch.branchId}`} className="card">
              <div className="grid-2">
                <Card label="Branch"><code className="text-xs break-all">{`Verification for ${branch.branchId}`}</code></Card>
                <Card label="Verification state">{formatStatusLabel(phase)}</Card>
                <Card label="Verdict">{label}</Card>
                <Card label="Evidence"><code className="text-xs break-all">{branch.latestVerificationRef || '—'}</code></Card>
              </div>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

function RemediationCanonicalProjection({
  title,
  value,
}: {
  title: string;
  value: Record<string, unknown> | null | undefined;
}) {
  if (!value || Object.keys(value).length === 0) return null;
  return (
    <details className="td-remediation-canonical">
      <summary>{title}</summary>
      <pre className="text-xs break-all">{JSON.stringify(value, null, 2)}</pre>
    </details>
  );
}

function RemediationLifecycleProjection({
  item,
  apiBase,
}: {
  item: z.infer<typeof RemediationLinkSchema>;
  apiBase: string;
}) {
  const availability = item.contextEvidenceAvailability || [];
  const artifacts = item.lifecycleArtifacts || [];
  return (
    <div className="stack td-remediation-lifecycle" aria-label="Authoritative remediation lifecycle">
      <RemediationCanonicalProjection title="Authored remediation contract" value={item.authoredContract} />
      {item.selectedStepEvidence?.length ? (
        <RemediationCanonicalProjection
          title="Pinned step and checkpoint evidence"
          value={{ selectedSteps: item.selectedStepEvidence }}
        />
      ) : null}
      {item.diagnosisHints?.length ? (
        <p className="small"><strong>Latest diagnosis:</strong> {item.diagnosisHints.join('; ')}</p>
      ) : null}
      {item.contextGeneratedAt ? (
        <p className="small"><strong>Context snapshot:</strong> {formatWhen(item.contextGeneratedAt)}</p>
      ) : null}
      {availability.length > 0 ? (
        <div>
          <strong>Context evidence availability</strong>
          <div className="grid-2">
            {availability.map((entry, index) => (
              <Card key={`${String(entry.class || 'evidence')}:${index}`} label={String(entry.class || 'evidence')}>
                {String(entry.status || 'unknown')}
                {entry.freshness ? ` · ${String(entry.freshness)}` : ''}
                {entry.bounded === true ? ' · bounded' : entry.bounded === false ? ' · unbounded' : ''}
                {entry.degradedReason ? ` · ${String(entry.degradedReason)}` : ''}
              </Card>
            ))}
          </div>
        </div>
      ) : null}
      {item.contextBoundedness ? (
        <RemediationCanonicalProjection title="Context boundedness" value={item.contextBoundedness} />
      ) : null}
      <RemediationCanonicalProjection title="Latest action request and authority decision" value={item.latestActionRequest} />
      <RemediationCanonicalProjection title="Latest action delivery result" value={item.latestActionResult} />
      <RemediationCanonicalProjection title="Repair, prevention, cleanup, and unresolved work" value={item.lifecycleSummary} />
      {artifacts.length > 0 ? (
        <details>
          <summary>Durable lifecycle artifacts ({artifacts.length})</summary>
          <ul className="td-remediation-list">
            {artifacts.map((artifact) => (
              <li key={`${artifact.artifactType}:${artifact.artifactRef}`}>
                <code>{artifact.artifactType}</code>{' '}
                {artifactRefHref(apiBase, artifact.artifactRef) ? (
                  <a
                    href={artifactRefHref(apiBase, artifact.artifactRef) || undefined}
                    target="_blank"
                    rel="noreferrer"
                  >
                    <code className="text-xs break-all">{artifact.artifactRef}</code>
                  </a>
                ) : (
                  <code className="text-xs break-all">{artifact.artifactRef}</code>
                )}{' '}
                — {artifact.status}, {artifact.freshness}, {artifact.bounded ? 'bounded' : 'unbounded'}
              </li>
            ))}
          </ul>
        </details>
      ) : null}
    </div>
  );
}

function RemediationApprovalSummary({
  approval,
}: {
  approval: z.infer<typeof RemediationApprovalStateSchema>;
}) {
  const hasDetails = Boolean(
    approval.requestId ||
      approval.actionKind ||
      approval.riskTier ||
      approval.preconditions ||
      approval.blastRadius ||
      approval.auditRef ||
      approval.decision,
  );

  if (!hasDetails) return null;
  const expired = approval.status === 'expired' || approval.decision === 'expired' || (
    approval.expiresAt ? Date.parse(approval.expiresAt) <= Date.now() : false
  );
  const decisionRecorded =
    approval.decision === 'approved' || approval.decision === 'rejected' || approval.decision === 'denied';
  const staleDecision = approval.status === 'stale' || approval.decision === 'stale' || Boolean(
    decisionRecorded && approval.canDecide && approval.requestId,
  );

  return (
    <div className="td-remediation-approval">
      <div className="grid-2">
        <Card label="Action">{approval.actionKind || '—'}</Card>
        <Card label="Risk">{approval.riskTier || '—'}</Card>
        <Card label="Decision">{approval.decision || 'not_required'}</Card>
        <Card label="Audit">{approval.auditRef || '—'}</Card>
        <Card label="Requester">{approval.requestingActor || '—'}</Card>
        <Card label="Requested">{approval.requestedAt ? formatWhen(approval.requestedAt) : '—'}</Card>
        <Card label="Expires">{approval.expiresAt ? formatWhen(approval.expiresAt) : '—'}</Card>
        <Card label="Expected target state">{approval.expectedTargetState || '—'}</Card>
        <Card label="Checkpoint"><code className="text-xs break-all">{approval.checkpointRef || '—'}</code></Card>
        <Card label="Policy"><code className="text-xs break-all">{approval.policyRef || '—'}</code></Card>
        <Card label="Policy digest"><code className="text-xs break-all">{approval.policyDigest || '—'}</code></Card>
        <Card label="Policy snapshot"><code className="text-xs break-all">{approval.policySnapshotRef || '—'}</code></Card>
        <Card label="Security profile"><code className="text-xs break-all">{approval.securityProfileRef || '—'}</code></Card>
        <Card label="Preconditions">{approval.preconditions || '—'}</Card>
        <Card label="Blast Radius">{approval.blastRadius || '—'}</Card>
        <Card label="Decision rationale">{approval.rationale || '—'}</Card>
        <Card label="Decision status">{approval.status || approval.decision || '—'}</Card>
        <Card label="Decided by">{approval.decisionActor || '—'}</Card>
        <Card label="Decided at">{approval.decidedAt || approval.decisionAt ? formatWhen(approval.decidedAt || approval.decisionAt) : '—'}</Card>
        <Card label="Consumed by action">{approval.consumedByActionId || '—'}</Card>
      </div>
      {approval.artifactRefs ? (
        <div className="small">Evidence: {Object.entries(approval.artifactRefs).map(([kind, ref]) => `${kind}: ${ref}`).join(', ')}</div>
      ) : null}
      {expired ? (
        <p className="notice warning" role="status">
          This approval request expired. Refresh the target state and create a new request before acting.
        </p>
      ) : staleDecision ? (
        <p className="notice warning" role="status">
          This decision is stale because the action or pinned target evidence changed. A new approval request is required.
        </p>
      ) : approval.requestId && !approval.canDecide && approval.decision === 'pending' ? (
        <p className="notice subtle">Approval is read-only for this operator.</p>
      ) : null}
    </div>
  );
}

function RemediationApprovalControls({
  remediationWorkflowId,
  requestId,
  busy,
  onApprovalDecision,
}: {
  remediationWorkflowId: string;
  requestId: string;
  busy: boolean;
  onApprovalDecision: (
    workflowId: string,
    requestId: string,
    decision: 'approved' | 'rejected',
    comment?: string,
  ) => void;
}) {
  const [rationale, setRationale] = useState('');
  return (
    <div className="stack td-remediation-approval-controls">
      <label>
        Decision rationale (recorded in the approval audit trail)
        <textarea
          value={rationale}
          onChange={(event) => setRationale(event.target.value)}
          rows={2}
          placeholder="Explain the bounded operator decision"
        />
      </label>
      <div className="actions">
        <Button variant="secondary"
          type="button"
          disabled={busy}
          onClick={() => onApprovalDecision(remediationWorkflowId, requestId, 'approved', rationale)}
        >
          Approve remediation action
        </Button>
        <Button variant="secondary"
          type="button"
          disabled={busy}
          onClick={() => onApprovalDecision(remediationWorkflowId, requestId, 'rejected', rationale)}
        >
          Deny remediation action
        </Button>
      </div>
    </div>
  );
}

function RemediationOperatorControls({
  item,
  busy,
  onOperatorControl,
}: {
  item: z.infer<typeof RemediationLinkSchema>;
  busy: boolean;
  onOperatorControl: (
    workflowId: string,
    action: 'cancel' | 'takeover' | 'resume',
  ) => void;
}) {
  const controls = item.operatorControls;
  if (!controls) return null;
  const hasControl = controls.canCancel || controls.canTakeOver || controls.canResume;
  return (
    <div className="stack td-remediation-operator-controls">
      <strong>Operator controls</strong>
      <p className="small">
        Takeover pauses autonomous remediation through the durable Workflow signal; it does not expose runtime credentials or raw session authority.
      </p>
      {hasControl ? (
        <div className="actions" role="group" aria-label="Remediation operator controls">
          {controls.canTakeOver ? (
            <Button variant="secondary" type="button" disabled={busy} onClick={() => onOperatorControl(item.remediationWorkflowId, 'takeover')}>
              Take over and pause
            </Button>
          ) : null}
          {controls.canResume ? (
            <Button variant="secondary" type="button" disabled={busy} onClick={() => onOperatorControl(item.remediationWorkflowId, 'resume')}>
              Resume remediation
            </Button>
          ) : null}
          {controls.canCancel ? (
            <Button variant="danger" type="button" disabled={busy} onClick={() => onOperatorControl(item.remediationWorkflowId, 'cancel')}>
              Cancel remediation
            </Button>
          ) : null}
        </div>
      ) : (
        <p className="notice subtle">
          Operator controls are unavailable: {Object.values(controls.disabledReasons).join(', ') || 'workflow state is terminal'}.
        </p>
      )}
    </div>
  );
}

function RemediationRelationshipsPanel({
  apiBase,
  inbound,
  outbound,
  inboundError,
  outboundError,
  onApprovalDecision,
  approvalBusy,
  onOperatorControl,
  operatorBusy,
  showEmpty,
}: {
  apiBase: string;
  inbound: z.infer<typeof RemediationLinksSchema> | undefined;
  outbound: z.infer<typeof RemediationLinksSchema> | undefined;
  inboundError: Error | null;
  outboundError: Error | null;
  onApprovalDecision: (
    workflowId: string,
    requestId: string,
    decision: 'approved' | 'rejected',
    comment?: string,
  ) => void;
  approvalBusy: boolean;
  onOperatorControl: (
    workflowId: string,
    action: 'cancel' | 'takeover' | 'resume',
  ) => void;
  operatorBusy: boolean;
  showEmpty: boolean;
}) {
  const inboundItems = inbound?.items ?? [];
  const outboundItems = outbound?.items ?? [];
  const hasData = inboundItems.length > 0 || outboundItems.length > 0;

  if (!hasData && !inboundError && !outboundError && !showEmpty) return null;

  return (
    <section className="stack td-remediation-region td-evidence-region">
      <div>
        <h3>Remediation</h3>
        <p className="small">
          Target and remediator relationships are shown from canonical links and bounded artifacts. The original target outcome shown above is unchanged; later repair, verification, and prevention records are annotations in this separate lifecycle.
        </p>
      </div>
      {inboundError || outboundError ? (
        <div className="notice error">
          Remediation relationship data is degraded. Existing workflow detail remains available.
        </div>
      ) : null}
      {inboundItems.length > 0 ? (
        <div className="stack">
          <h4>Remediation Workflows</h4>
          <ul className="td-remediation-list">
            {inboundItems.map((item) => (
              <li key={item.remediationWorkflowId} className="card">
                <a href={dependencyHref(item.remediationWorkflowId)}>
                  <code className="text-xs break-all">{item.remediationWorkflowId}</code>
                </a>
                <div className="grid-2">
                  <Card label="Remediation Run"><code className="text-xs break-all">{item.remediationRunId || '—'}</code></Card>
                  <Card label="Pinned Target Run"><code className="text-xs break-all">{item.targetRunId || '—'}</code></Card>
                  <Card label="Status">{formatStatusLabel(item.status)}</Card>
                  <Card label="Mode">{item.mode || '—'}</Card>
                  <Card label="Authority">{item.authorityMode || '—'}</Card>
                  <Card label="Selected Steps">{remediationListValue(item.selectedSteps)}</Card>
                  <Card label="Current Target">{item.currentTargetState || '—'}</Card>
                  <Card label="Latest Action">{item.latestActionSummary || '—'}</Card>
                  <Card label="Delivery">{item.deliveryStatus || '—'}</Card>
                  <Card label="Repair verification">{item.verificationOutcome || 'pending'}</Card>
                  <Card label="Resolution">{item.resolution || '—'}</Card>
                  <Card label="Lock">{item.activeLockScope || 'None'}</Card>
                  {item.activeLockHolder && item.activeLockHolder !== item.remediationWorkflowId ? (
                    <Card label="Lock Holder">{item.activeLockHolder}</Card>
                  ) : null}
                  {item.lockOutcome?.releasedAt ? (
                    <Card label="Lock Released">{formatWhen(item.lockOutcome.releasedAt)}</Card>
                  ) : null}
                  <Card label="Updated">{formatWhen(item.updatedAt)}</Card>
                </div>
                {item.securityEvidence ? <section className="stack"><h4>Pinned security finding at admission</h4><SecurityEvidenceSummary evidence={item.securityEvidence} /><p>New retests appear in this workflow’s security comparisons. This original snapshot does not change when a candidate is published or CI passes.</p></section> : null}
                <RemediationLifecycleProjection item={item} apiBase={apiBase} />
                <RemediationVerificationSummary branches={item.checkpointBranches} outcome={item.verificationOutcome} />
                <RemediationCheckpointBranches branches={item.checkpointBranches} apiBase={apiBase} />
                {item.approvalState ? <RemediationApprovalSummary approval={item.approvalState} /> : null}
                {item.approvalState?.canDecide && item.approvalState.requestId ? (
                  <RemediationApprovalControls
                    remediationWorkflowId={item.remediationWorkflowId}
                    requestId={item.approvalState.requestId}
                    busy={approvalBusy}
                    onApprovalDecision={onApprovalDecision}
                  />
                ) : null}
                <RemediationOperatorControls item={item} busy={operatorBusy} onOperatorControl={onOperatorControl} />
              </li>
            ))}
          </ul>
        </div>
      ) : showEmpty && !inboundError ? (
        <p className="notice subtle">No inbound remediation workflows linked yet.</p>
      ) : null}
      {outboundItems.length > 0 ? (
        <div className="stack">
          <h4>Remediation Target</h4>
          <ul className="td-remediation-list">
            {outboundItems.map((item) => (
              <li key={item.targetWorkflowId} className="card">
                <a href={dependencyHref(item.targetWorkflowId)}>
                  <code className="text-xs break-all">{item.targetWorkflowId}</code>
                </a>
                <div className="grid-2">
                  <Card label="Pinned Run"><code className="text-xs break-all">{item.targetRunId || '—'}</code></Card>
                  <Card label="Mode">{item.mode || '—'}</Card>
                  <Card label="Authority">{item.authorityMode || '—'}</Card>
                  <Card label="Status">{formatStatusLabel(item.status)}</Card>
                  <Card label="Action delivery">{item.deliveryStatus || '—'}</Card>
                  <Card label="Repair verification">{item.verificationOutcome || 'pending'}</Card>
                  <Card label="Evidence Bundle">
                    {item.contextArtifactRef && artifactRefHref(apiBase, item.contextArtifactRef) ? (
                      <a
                        href={artifactRefHref(apiBase, item.contextArtifactRef) || undefined}
                        target="_blank"
                        rel="noreferrer"
                      >
                        <code className="text-xs break-all">{item.contextArtifactRef}</code>
                      </a>
                    ) : item.contextArtifactRef || 'Missing'}
                  </Card>
                  <Card label="Approval">{item.approvalState?.decision || 'not_required'}</Card>
                  <Card label="Selected Steps">{remediationListValue(item.selectedSteps)}</Card>
                  <Card label="Current Target">{item.currentTargetState || '—'}</Card>
                  <Card label="Operator API actions">{remediationListValue(
                    item.actionCapabilities.filter((row) => row.requestable).map((row) =>
                      `${remediationActionLabel(row.actionKind)}${row.targetSelectorRequired ? ' (select a session)' : ''}`,
                    ),
                  )}</Card>
                  <Card label="Lock">{item.activeLockScope || 'None'}</Card>
                  <Card label="Lock Holder">{item.activeLockHolder || item.lockOutcome?.holder || '—'}</Card>
                  <Card label="Lock Outcome">{item.lockOutcome?.state || '—'}</Card>
                  {item.lockOutcome?.releasedAt ? (
                    <Card label="Lock Released">{formatWhen(item.lockOutcome.releasedAt)}</Card>
                  ) : null}
                </div>
                {item.actionCapabilities.some((row) => row.requestable) ? (
                  <p className="small">
                    Operator API actions are requested through the remediation
                    operator API, not by the remediation run, which receives no
                    action tools. Each request still checks its capability,
                    policy, and approval.
                  </p>
                ) : (
                  <p className="notice subtle">
                    {item.authorityMode === 'observe_only'
                      ? 'Observe-only remediation: no operator API actions are offered for this target, and the remediation run receives no action tools.'
                      : 'No operator API actions are currently offered; policy or backend readiness has bounded them.'}
                  </p>
                )}
                <RemediationCapabilityMatrix rows={item.actionCapabilities} />
                {item.evidenceDegraded ? (
                  <p className="notice subtle">
                    Evidence is degraded. Unavailable: {remediationListValue(item.unavailableEvidenceClasses)}.
                  </p>
                ) : null}
                {item.liveObservation ? (
                  <div className="td-remediation-live">
                    <strong>{item.liveObservation.label || 'Live observation'}</strong>
                    <div className="grid-2">
                      <Card label="Cursor">{item.liveObservation.sequenceCursor || '—'}</Card>
                      <Card label="Reconnect">{item.liveObservation.reconnectState || '—'}</Card>
                      <Card label="Epoch">{item.liveObservation.epoch || '—'}</Card>
                      <Card label="Live Status">{item.liveObservation.status || '—'}</Card>
                    </div>
                    {item.liveObservation.fallbackReason ? (
                      <p className="small">{item.liveObservation.fallbackReason}</p>
                    ) : null}
                  </div>
                ) : null}
                {!item.contextArtifactRef ? (
                  <p className="notice subtle">Evidence bundle is missing.</p>
                ) : null}
                {item.securityEvidence ? <section className="stack"><h4>Pinned security finding at admission</h4><SecurityEvidenceSummary evidence={item.securityEvidence} /><p>New retests appear in this workflow’s security comparisons. This original snapshot does not change when a candidate is published or CI passes.</p></section> : null}
                <RemediationLifecycleProjection item={item} apiBase={apiBase} />
                <RemediationVerificationSummary branches={item.checkpointBranches} outcome={item.verificationOutcome} />
                <RemediationCheckpointBranches branches={item.checkpointBranches} apiBase={apiBase} />
                {item.mode?.includes('follow') && !item.contextArtifactRef ? (
                  <p className="notice subtle">
                    Live follow is unavailable; durable remediation artifacts remain authoritative.
                  </p>
                ) : null}
                {item.approvalState ? <RemediationApprovalSummary approval={item.approvalState} /> : null}
                {item.approvalState?.canDecide && item.approvalState.requestId ? (
                  <RemediationApprovalControls
                    remediationWorkflowId={item.remediationWorkflowId}
                    requestId={item.approvalState.requestId}
                    busy={approvalBusy}
                    onApprovalDecision={onApprovalDecision}
                  />
                ) : null}
                <RemediationOperatorControls item={item} busy={operatorBusy} onOperatorControl={onOperatorControl} />
              </li>
            ))}
          </ul>
        </div>
      ) : showEmpty && !outboundError ? (
        <p className="notice subtle">No outbound remediation target linked yet.</p>
      ) : null}
    </section>
  );
}

function RemediationEvidencePanel({
  artifacts,
  apiBase,
}: {
  artifacts: z.infer<typeof ArtifactSummarySchema>[];
  apiBase: string;
}) {
  const remediationArtifacts = artifacts
    .map((artifact) => ({ artifact, type: remediationArtifactType(artifact) }))
    .filter((item): item is { artifact: z.infer<typeof ArtifactSummarySchema>; type: string } => Boolean(item.type));

  if (remediationArtifacts.length === 0) return null;

  return (
    <section className="stack td-remediation-region td-evidence-region">
      <h3>Remediation Evidence</h3>
      <div className="queue-table-wrapper td-evidence-slab" data-layout="table">
        <table>
          <thead>
            <tr>
              <th>Evidence</th>
              <th>Artifact</th>
              <th>Verification</th>
              <th>Action</th>
            </tr>
          </thead>
          <tbody>
            {remediationArtifacts.map(({ artifact, type }) => {
              const verification = remediationVerificationSummary(artifact);
              return (
                <tr key={artifact.artifactId}>
                  <td>{remediationArtifactLabel(type)}</td>
                  <td><code>{artifact.artifactId}</code></td>
                  <td>
                    {verification ? (
                      <span className="td-verification-cell">
                        <span title="Repair verification outcome">
                          {formatStatusLabel(verification.outcome)}
                        </span>
                        {verification.delivery ? (
                          <span className="small subtle" title="Action delivery status">
                            {' '}
                            (delivery: {formatStatusLabel(verification.delivery)})
                          </span>
                        ) : null}
                      </span>
                    ) : (
                      '—'
                    )}
                  </td>
                  <td>
                    <a className="mm-button mm-button--secondary" href={artifactDownloadHref(apiBase, artifact)}>
                      Open Evidence
                    </a>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}

type ArtifactCategory = 'files' | 'logs' | 'patches' | 'reports' | 'other';

function artifactBrowserCategory(artifact: z.infer<typeof ArtifactSummarySchema>): ArtifactCategory {
  const metadata = artifact.metadata || {};
  const searchText = [
    artifact.artifactId,
    artifact.contentType,
    metadataStrings(metadata, 'filename', 'name', 'label', 'artifact_type', 'artifactType', 'render_hint', 'renderHint'),
    artifact.links.map((link) => `${link.linkType} ${link.label || ''}`).join(' '),
  ]
    .join(' ')
    .toLowerCase();
  if (searchText.includes('report')) return 'reports';
  if (/\b(log|stdout|stderr|diagnostic|trace)\b/.test(searchText)) return 'logs';
  if (/\b(patch|diff|apply_output)\b/.test(searchText)) return 'patches';
  if (/\b(file|attachment|input|context|summary|checkpoint)\b/.test(searchText)) return 'files';
  return 'other';
}

const ARTIFACT_BROWSER_PAGE_SIZE = 50;
/** Artifacts per request on the Evidence tab, which polls while a run is active. */
const EVIDENCE_ARTIFACT_PAGE_SIZE = 200;

/** Pages can overlap when newer artifacts arrive between requests. */
function uniqueArtifacts(artifacts: ArtifactSummary[]): ArtifactSummary[] {
  const seen = new Set<string>();
  return artifacts.filter((artifact) => {
    if (seen.has(artifact.artifactId)) return false;
    seen.add(artifact.artifactId);
    return true;
  });
}

// Content types the download endpoint will render inline (`?inline=true`);
// anything else is served as an attachment even when previewing.
const INLINE_PREVIEW_CONTENT_TYPES = new Set([
  'application/json',
  'text/plain',
  'image/png',
  'image/jpeg',
  'image/gif',
  'image/webp',
  'image/avif',
  'image/bmp',
]);

type ArtifactSummary = z.infer<typeof ArtifactSummarySchema>;

type ArtifactBrowserRow =
  | { kind: 'artifact'; key: string; category: ArtifactCategory; artifact: ArtifactSummary; nested?: boolean }
  | { kind: 'chunks'; key: string; category: ArtifactCategory; artifacts: ArtifactSummary[] };

function isDeletedArtifact(artifact: ArtifactSummary): boolean {
  return String(artifact.status || '').trim().toLowerCase() === 'deleted';
}

function artifactDisplayName(artifact: ArtifactSummary): string {
  return (
    metadataString(artifact.metadata, 'filename', 'name', 'label')
    || artifact.links.find((link) => link.label?.trim())?.label?.trim()
    || artifact.artifactId
  );
}

// Omnigent journals its event stream as many rolling chunk files; they are
// one logical record, so the browser shows them as one expandable entry.
function isOmnigentSseChunk(artifact: ArtifactSummary): boolean {
  return (
    artifact.links.some((link) => link.linkType.startsWith('runtime.omnigent.sse.'))
    || artifactDisplayName(artifact).startsWith('runtime.omnigent.sse.')
  );
}

/** Inline preview through the artifact's default read (preview/redacted)
 * artifact, or the raw artifact when raw access is allowed and its content
 * type is inert. Null when there is nothing safe to open. */
function artifactPreviewHref(apiBase: string, artifact: ArtifactSummary): string | null {
  const readArtifactId = artifact.defaultReadRef?.artifactId;
  if (readArtifactId && readArtifactId !== artifact.artifactId) {
    return `${buildArtifactDownloadHref(apiBase, readArtifactId)}?inline=true`;
  }
  if (artifact.rawAccessAllowed === false) {
    return null;
  }
  const contentType = String(artifact.contentType || '').split(';', 1)[0]!.trim().toLowerCase();
  if (!INLINE_PREVIEW_CONTENT_TYPES.has(contentType)) {
    return null;
  }
  return `${buildArtifactDownloadHref(apiBase, artifact.artifactId)}?inline=true`;
}

function ArtifactBrowserActions({ apiBase, artifact }: { apiBase: string; artifact: ArtifactSummary }) {
  if (isDeletedArtifact(artifact)) {
    return <span className="small">Not readable</span>;
  }
  const name = artifactDisplayName(artifact);
  const previewHref = artifactPreviewHref(apiBase, artifact);
  return (
    <div className="actions">
      <a
        className="mm-button mm-button--secondary"
        href={artifactDownloadHref(apiBase, artifact)}
        download={name}
        title="Download artifact"
      >
        Download
      </a>
      {previewHref ? (
        <a
          className="mm-button mm-button--secondary"
          href={previewHref}
          target="_blank"
          rel="noreferrer"
          title="Preview artifact content"
        >
          Open
        </a>
      ) : null}
    </div>
  );
}

function ArtifactBrowserPanel({
  artifacts,
  apiBase,
  isLoading,
  error,
  older,
}: {
  artifacts: ArtifactSummary[];
  apiBase: string;
  isLoading: boolean;
  error: Error | null;
  older?: { available: boolean; loading: boolean; error: Error | null; load: () => void };
}) {
  const [showDeleted, setShowDeleted] = useState(false);
  const [chunksExpanded, setChunksExpanded] = useState(false);
  const [page, setPage] = useState(0);
  const deletedCount = useMemo(() => artifacts.filter(isDeletedArtifact).length, [artifacts]);
  const rows = useMemo(() => {
    const shown = showDeleted ? artifacts : artifacts.filter((artifact) => !isDeletedArtifact(artifact));
    const grouped: Record<ArtifactCategory, ArtifactSummary[]> = {
      files: [], logs: [], patches: [], reports: [], other: [],
    };
    const chunks: ArtifactSummary[] = [];
    for (const artifact of shown) {
      if (isOmnigentSseChunk(artifact)) {
        chunks.push(artifact);
      } else {
        grouped[artifactBrowserCategory(artifact)].push(artifact);
      }
    }
    const result: ArtifactBrowserRow[] = [];
    for (const category of Object.keys(grouped) as ArtifactCategory[]) {
      if (category === 'logs' && chunks.length > 0) {
        result.push({ kind: 'chunks', key: 'omnigent-sse-chunks', category, artifacts: chunks });
        if (chunksExpanded) {
          result.push(...chunks.map((artifact) => ({
            kind: 'artifact' as const, key: `chunk-${artifact.artifactId}`, category, artifact, nested: true,
          })));
        }
      }
      result.push(...grouped[category].map((artifact) => ({
        kind: 'artifact' as const, key: `${category}-${artifact.artifactId}`, category, artifact,
      })));
    }
    return result;
  }, [artifacts, chunksExpanded, showDeleted]);
  const pageCount = Math.max(1, Math.ceil(rows.length / ARTIFACT_BROWSER_PAGE_SIZE));
  const currentPage = Math.min(page, pageCount - 1);
  const pageRows = rows.slice(
    currentPage * ARTIFACT_BROWSER_PAGE_SIZE,
    (currentPage + 1) * ARTIFACT_BROWSER_PAGE_SIZE,
  );
  const shownCount = artifacts.length - (showDeleted ? 0 : deletedCount);

  return (
    <section className="stack td-artifacts-region td-evidence-region">
      <div className="step-tl-section-header">
        <h3>Workflow Artifacts</h3>
        <span className="step-tl-count">
          Artifact Browser | {shownCount} artifact{shownCount === 1 ? '' : 's'}
        </span>
        {deletedCount > 0 ? (
          <Button variant="secondary"
            type="button"
            aria-pressed={showDeleted}
            onClick={() => {
              setShowDeleted((current) => !current);
              setPage(0);
            }}
          >
            {showDeleted ? 'Hide' : 'Show'} deleted ({deletedCount})
          </Button>
        ) : null}
      </div>
      {isLoading ? (
        <p className="loading">Loading artifacts...</p>
      ) : error ? (
        <div className="notice error">{error.message}</div>
      ) : rows.length === 0 ? (
        <p className="small">No artifacts.</p>
      ) : (
        <div className="queue-table-wrapper td-evidence-slab" data-layout="table">
          <table>
            <thead>
              <tr>
                <th>Group</th>
                <th>Artifact</th>
                <th>Size</th>
                <th>Status</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              {pageRows.map((row) => row.kind === 'chunks' ? (
                <tr key={row.key} data-artifact-group="omnigent-sse">
                  <td>{formatStatusLabel(row.category)}</td>
                  <td>
                    <Button variant="secondary"
                      type="button"
                      aria-expanded={chunksExpanded}
                      onClick={() => setChunksExpanded((current) => !current)}
                    >
                      Omnigent event stream chunks ({row.artifacts.length})
                    </Button>
                  </td>
                  <td>
                    {formatBytes(row.artifacts.reduce((total, artifact) => total + (artifact.sizeBytes ?? 0), 0))}
                  </td>
                  <td>—</td>
                  <td>—</td>
                </tr>
              ) : (
                <tr key={row.key} data-artifact-deleted={isDeletedArtifact(row.artifact) || undefined}>
                  <td>{row.nested ? '' : formatStatusLabel(row.category)}</td>
                  <td>
                    <code>{artifactDisplayName(row.artifact)}</code>
                    {row.artifact.contentType ? <div className="small">{row.artifact.contentType}</div> : null}
                  </td>
                  <td>{row.artifact.sizeBytes == null ? '—' : formatBytes(row.artifact.sizeBytes)}</td>
                  <td>{formatStatusLabel(row.artifact.status)}</td>
                  <td>
                    <ArtifactBrowserActions apiBase={apiBase} artifact={row.artifact} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {pageCount > 1 ? (
            <div className="actions td-artifacts-pagination">
              <span className="small">
                {currentPage * ARTIFACT_BROWSER_PAGE_SIZE + 1}–
                {Math.min(rows.length, (currentPage + 1) * ARTIFACT_BROWSER_PAGE_SIZE)} of {rows.length}
              </span>
              <Button variant="secondary"
                type="button"
                disabled={currentPage === 0}
                onClick={() => setPage(currentPage - 1)}
              >
                Previous
              </Button>
              <Button variant="secondary"
                type="button"
                disabled={currentPage >= pageCount - 1}
                onClick={() => setPage(currentPage + 1)}
              >
                Next
              </Button>
            </div>
          ) : null}
        </div>
      )}
      {older?.available || older?.error ? (
        <div className="actions td-artifacts-older">
          <span className="small">
            {older.error
              ? `Older artifacts could not be loaded: ${older.error.message}`
              : `Showing the newest ${artifacts.length} artifacts of this run.`}
          </span>
          <Button variant="secondary" type="button" disabled={older.loading} onClick={older.load}>
            {older.loading ? 'Loading older artifacts...' : 'Load older artifacts'}
          </Button>
        </div>
      ) : null}
    </section>
  );
}

function InterventionMonitorPanel({
  execution,
}: {
  execution: z.infer<typeof ExecutionDetailSchema>;
}) {
  const state = execution.rawState || execution.state || execution.status;
  const requested = execution.attentionRequired || state === 'intervention_requested';
  const auditCount = execution.interventionAudit?.length ?? 0;
  if (!requested && auditCount === 0 && !execution.waitingReason) {
    return null;
  }
  return (
    <section className="stack td-intervention-monitor-region td-evidence-region">
      <h3>Intervention Monitor</h3>
      <div className="grid-2">
        <Card label="Request State">{requested ? 'Intervention requested' : 'No active request'}</Card>
        <Card label="Workflow State">{formatStatusLabel(state)}</Card>
        <Card label="Audit Entries">{String(auditCount)}</Card>
        <Card label="Waiting Reason">{execution.waitingReason || '—'}</Card>
      </div>
      {execution.waitingReason ? (
        <p className="small">Wait times are observations, not an ETA. Positions appear only from an ordered snapshot.</p>
      ) : null}
    </section>
  );
}

function AuditTrailPanel({
  execution,
  steps,
}: {
  execution: z.infer<typeof ExecutionDetailSchema>;
  steps: z.infer<typeof StepLedgerSnapshotSchema> | null | undefined;
}) {
  const rows: Array<{ stage: string; timestamp: string | null | undefined; detail: ReactNode }> = [
    { stage: 'Started', timestamp: execution.startedAt, detail: 'Execution created.' },
    {
      stage: 'Last update',
      timestamp: execution.updatedAt,
      detail: <>State: {formatStatusLabel(execution.state, '')}</>,
    },
  ];
  if (execution.waitingReason || execution.attentionRequired) {
    rows.push({
      stage: 'Waiting',
      timestamp: execution.updatedAt,
      detail: `${execution.waitingReason || 'Awaiting external input.'}${execution.attentionRequired ? ' Attention required.' : ''}`,
    });
  }
  for (const step of steps?.steps ?? []) {
    rows.push({
      stage: `Step ${step.order}`,
      timestamp: step.updatedAt || step.startedAt,
      detail: (
        <>
          {step.title}: {formatStatusLabel(step.status)}
        </>
      ),
    });
  }
  for (const entry of execution.interventionAudit || []) {
    rows.push({
      stage: 'Intervention',
      timestamp: entry.createdAt,
      detail: (
        <>
          {entry.summary} <code className="text-xs">{entry.transport}</code>
        </>
      ),
    });
  }
  if (execution.closedAt) {
    rows.push({
      stage: 'Closed',
      timestamp: execution.closedAt,
      detail: <>Close status: {formatStatusLabel(execution.closeStatus || execution.temporalStatus)}</>,
    });
  }

  return (
    <section className="stack td-timeline-region td-evidence-region">
      <h3>Timeline</h3>
      <div className="queue-table-wrapper td-evidence-slab" data-layout="table">
        <table>
          <thead>
            <tr>
              <th>Stage</th>
              <th>Timestamp</th>
              <th>Detail</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row, index) => (
              <tr key={`${row.stage}-${row.timestamp || ''}-${index}`}>
                <td>{row.stage}</td>
                <td>{formatWhen(row.timestamp)}</td>
                <td>{row.detail}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function WorkflowDetailSubrouteNav({
  workflowId,
  current,
  search,
  onNavigate,
  stepCount,
  artifactCount,
  runCount,
}: {
  workflowId: string;
  current: WorkflowDetailSubroute;
  search: URLSearchParams;
  onNavigate: (next: WorkflowDetailSubroute, href: string) => void;
  stepCount?: number | null;
  artifactCount?: number | string | null;
  runCount?: number | null;
}) {
  // Details (summary, configuration, and identifiers) is the reference tab, so
  // it follows the live session, its execution, and what the run produced.
  const items: Array<SegmentedNavItem<WorkflowDetailSubroute>> = [
    { value: 'chat', label: 'Chat', href: workflowDetailSubrouteHref(workflowId, 'chat', search) },
    {
      value: 'execution',
      label: 'Execution',
      href: workflowDetailSubrouteHref(workflowId, 'execution', search),
      badge: stepCount ?? runCount ?? null,
    },
    {
      value: 'evidence',
      label: 'Evidence',
      href: workflowDetailSubrouteHref(workflowId, 'evidence', search),
      badge: artifactCount ?? null,
    },
    { value: 'details', label: 'Details', href: workflowDetailSubrouteHref(workflowId, 'details', search) },
  ];
  return (
    <SegmentedNav
      items={items}
      active={current}
      ariaLabel="Workflow detail sections"
      onNavigate={onNavigate}
    />
  );
}

function ExecutionHistoryPanel({
  execution,
}: {
  execution: z.infer<typeof ExecutionDetailSchema>;
}) {
  const currentStatus = execution.rawState || execution.state || execution.status;
  const currentRunId = execution.runId || execution.temporalRunId || '—';
  const rows = [
    {
      relationship: 'current',
      workflowId: '',
      runId: currentRunId,
      status: currentStatus,
      href: '',
    },
    ...(execution.relatedRuns || []).map((run) => ({
      relationship: run.relationship,
      workflowId: run.workflowId,
      runId: run.runId || '—',
      status: run.status || 'unknown',
      href: run.href,
    })),
  ];
  return (
    <section className="stack td-runs-region td-evidence-region">
      <h3>Execution History</h3>
      <div className="grid-2">
        <Card label="Current Run ID">
          <code className="text-xs break-all">{currentRunId}</code>
        </Card>
        <Card label="Workflow State">{formatStatusLabel(currentStatus)}</Card>
        <Card label="Related Runs">{String(execution.relatedRuns?.length ?? 0)}</Card>
      </div>
      <div className="queue-table-wrapper td-evidence-slab" data-layout="table">
        <table>
          <thead>
            <tr>
              <th>Relation</th>
              <th>Workflow</th>
              <th>Run</th>
              <th>Status</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row, index) => (
              <tr key={`${row.relationship}-${row.workflowId}-${row.runId}-${index}`}>
                <td>{formatStatusLabel(row.relationship)}</td>
                <td>
                  {row.relationship === 'current' ? (
                    'This workflow'
                  ) : row.href ? (
                    <a href={row.href}><code>{row.workflowId}</code></a>
                  ) : (
                    <code>{row.workflowId}</code>
                  )}
                </td>
                <td><code>{row.runId}</code></td>
                <td>{formatStatusLabel(row.status)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function RunComparisonPanel({
  execution,
}: {
  execution: z.infer<typeof ExecutionDetailSchema>;
}) {
  if (!execution.relatedRuns || execution.relatedRuns.length === 0) {
    return null;
  }
  const currentStatus = execution.rawState || execution.state || execution.status;
  return (
    <section className="stack td-comparison-region td-evidence-region">
      <h3>Run Comparison</h3>
      <div className="queue-table-wrapper td-evidence-slab" data-layout="table">
        <table>
          <thead>
            <tr>
              <th>Relation</th>
              <th>Workflow</th>
              <th>Run</th>
              <th>Status</th>
              <th>Harness</th>
              <th>Backend</th>
              <th>Model</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td>current</td>
              <td><code>{execution.workflowId || execution.taskId}</code></td>
              <td><code>{execution.runId || execution.temporalRunId || '—'}</code></td>
              <td>{formatStatusLabel(currentStatus)}</td>
              <td>{recordedHarnessLabel(execution.targetRuntime) ?? '—'}</td>
              <td>{recordedBackendLabel(execution.targetRuntime) ?? '—'}</td>
              <td>{execution.model || execution.resolvedModel || execution.requestedModel || '—'}</td>
            </tr>
            {execution.relatedRuns.map((run, index) => (
              <tr key={`${run.relationship}-${run.workflowId}-${run.runId || ''}-${index}`}>
                <td>{formatStatusLabel(run.relationship)}</td>
                <td><a href={run.href}><code>{run.workflowId}</code></a></td>
                <td><code>{run.runId || '—'}</code></td>
                <td>{formatStatusLabel(run.status || 'unknown')}</td>
                <td>{recordedHarnessLabel(run.targetRuntime) ?? '—'}</td>
                <td>{recordedBackendLabel(run.targetRuntime) ?? '—'}</td>
                <td>{run.model || run.resolvedModel || run.requestedModel || '—'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

/**
 * Read-only bridge-event diagnostic and compatibility fallback for the primary
 * Workflow Chat route (MoonLadderStudios/MoonMind#3640).
 *
 * The native Omnigent application owns the one interactive composer and session
 * controls; this surface only projects durable evidence — bridge events, the Raw
 * Timeline escape hatch, resource groups, compatibility/launch diagnostics,
 * terminal evidence, and legacy managed-run/merged-log fallback. It never mounts
 * the custom follow-up textarea, an optimistic message lane, approval cards, or
 * interrupt/stop/clear/cancel/harvest/remove controls: `actionsEnabled` stays
 * false and no optimistic-message setter is wired. A clearly labeled "Diagnostic
 * event history" heading distinguishes it from the native chat
 * (docs/UI/WorkflowChatPanel.md §11).
 *
 * It lives on the Execution tab: in Observation when there is no usable step
 * ledger, otherwise in the Session diagnostics disclosure, which mounts it only
 * while open so resolving a bridge-only run's session costs nothing unseen.
 */
function WorkflowChatDiagnostics({
  apiBase,
  execution,
  workflowId,
  explicitBridgeSessionId,
  idempotencyKey,
  detailPoll,
  logStreamingEnabled,
  resolvedAgentRunId,
  showAgentRunAttachNotice,
  isTerminal,
  routes,
}: {
  apiBase: string;
  execution: z.infer<typeof ExecutionDetailSchema>;
  workflowId: string;
  explicitBridgeSessionId: string;
  idempotencyKey: string;
  detailPoll: number;
  logStreamingEnabled: boolean;
  resolvedAgentRunId: string | null;
  showAgentRunAttachNotice: boolean;
  isTerminal: boolean;
  routes: AgentRunRouteTemplates;
}) {
  const bridgeResolutionQuery = useQuery({
    queryKey: ['omnigent-bridge-session-projection', workflowId, idempotencyKey],
    queryFn: () => resolveBridgeSessionProjection({ apiBase, workflowId, idempotencyKey }),
    enabled: !resolvedAgentRunId && !explicitBridgeSessionId && Boolean(workflowId),
    staleTime: isTerminal ? Infinity : detailPoll,
    retry: false,
  });
  const resolvedBridgeSessionId =
    explicitBridgeSessionId || bridgeResolutionQuery.data?.bridgeSessionId || '';
  const bridgeProjection: BridgeSessionProjection = (
    bridgeResolutionQuery.data?.bridgeSessionId === resolvedBridgeSessionId
      ? bridgeResolutionQuery.data
      : undefined
  ) ?? {
    bridgeSessionId: resolvedBridgeSessionId,
    status: execution.status ?? undefined,
    capabilities: {},
  };
  const missingAgentRunState =
    !resolvedAgentRunId && !resolvedBridgeSessionId && !bridgeResolutionQuery.isLoading
      ? inferMissingAgentRunState(execution)
      : null;
  return (
    <section
      className="stack td-chat-diagnostics"
      aria-label="Diagnostic event history"
      data-testid="workflow-chat-diagnostics"
    >
      <div>
        <h4>Diagnostic event history</h4>
        <p className="small">
          Read-only bridge events, resource evidence, terminal artifacts, and merged logs for
          this workflow. This diagnostic and compatibility surface never sends messages or controls
          the session; use the native Omnigent chat for live interaction.
        </p>
      </div>
      {logStreamingEnabled ? (
        resolvedAgentRunId ? (
          <>
            {showAgentRunAttachNotice ? (
              <p className="small">Waiting for managed runtime launch to create live logs.</p>
            ) : null}
            <LiveLogsPanel
              apiBase={apiBase}
              agentRunId={resolvedAgentRunId}
              isTerminal={isTerminal}
              autoExpand
              disclosure={false}
              routes={routes}
            />
          </>
        ) : resolvedBridgeSessionId ? (
          <BridgeSessionLogsPanel
            apiBase={apiBase}
            bridgeSessionId={resolvedBridgeSessionId}
            isTerminal={isTerminal}
            projection={bridgeProjection}
          />
        ) : bridgeResolutionQuery.isLoading ? (
          <p className="small">Checking bridge session evidence.</p>
        ) : (
          <p className="small">
            {missingAgentRunState
              ? renderMissingAgentRunCopy(missingAgentRunState)
              : 'Waiting for managed runtime launch to create live logs.'}
          </p>
        )
      ) : (
        <p className="small">Live log streaming is disabled for this dashboard.</p>
      )}
    </section>
  );
}

function WorkflowDetailPageContent({ payload }: { payload: BootPayload }) {
  const queryClient = useQueryClient();
  const toast = useDashboardToast();
  const cfg = readDashboardConfig(payload);
  const agentRunRoutes = readAgentRunRouteTemplates(cfg);
  const detailPoll = cfg?.pollIntervalsMs?.detail ?? 2000;
  const actionsOn = Boolean(cfg?.features?.temporalDashboard?.actionsEnabled);
  const taskEditingOn = Boolean(
    cfg?.features?.temporalDashboard?.temporalWorkflowEditing ??
      cfg?.features?.temporalDashboard?.temporalTaskEditing,
  );
  const debugOn = Boolean(cfg?.features?.temporalDashboard?.debugFieldsEnabled);
  const logStreamingEnabled = cfg?.features?.logStreamingEnabled !== false;
  const currentPathname = window.location.pathname;
  const currentSearch = window.location.search;
  const taskId = decodeWorkflowIdFromPath(currentPathname);
  const encodedTaskId = taskId ? encodeURIComponent(taskId) : null;
  const search = useMemo(() => new URLSearchParams(currentSearch), [currentSearch]);
  const [detailSubroute, setDetailSubroute] = useWorkflowDetailSubroute(currentPathname);
  const sourceTemporal = search.get('source') === 'temporal';

  const [actionError, setActionError] = useState<string | null>(null);
  const [activeWorkflowDialog, setActiveWorkflowDialog] = useState<WorkflowDialogKind | null>(null);
  const [actionNotice, setActionNotice] = useState<string | null>(() => {
    try {
      const message = window.sessionStorage.getItem(
        'moonmind.temporalTaskEditing.notice',
      );
      if (message) {
        window.sessionStorage.removeItem('moonmind.temporalTaskEditing.notice');
      }
      return message;
    } catch {
      return null;
    }
  });
  const [expandedSteps, setExpandedSteps] = useState<Record<string, boolean>>({});
  const [chatOptimisticMessages, setChatOptimisticMessages] = useState<OptimisticChatSessionMessage[]>([]);
  const [instructionsExpanded, setInstructionsExpanded] = useState(false);
  const [selectedRetryStepId, setSelectedRetryStepId] = useState('');
  const [selectedBranchId, setSelectedBranchId] = useState('');
  const [latestBranchCompare, setLatestBranchCompare] = useState<z.infer<typeof CheckpointBranchCompareSchema> | null>(null);

  const detailQuery = useQuery(
    workflowDetailQueryOptions({
      apiBase: payload.apiBase,
      workflowId: taskId,
      sourceTemporal,
      detailPoll,
    }),
  );

  const execution = detailQuery.data;
  const isTerminalExecution = isExecutionTerminal(execution);
  const evidenceStaleTime = workflowEvidenceStaleTime({
    isTerminal: isTerminalExecution,
    detailPoll,
  });
  const workflowId = execution?.workflowId || execution?.taskId || taskId || '';
  const runId = execution?.temporalRunId || execution?.runId || '';
  const namespace = execution?.namespace || '';
  const summaryArtifactRef = execution?.summaryArtifactRef || execution?.summary_artifact_ref || '';
  const explicitAgentRunId = execution?.agentRunId || execution?.agent_run_id || '';
  const resolvedAgentRunId = explicitAgentRunId;
  const explicitBridgeSessionId =
    execution?.bridgeSessionId ||
    execution?.bridge_session_id ||
    execution?.omnigentBridgeSessionId ||
    execution?.omnigent_bridge_session_id ||
    '';
  const executionIdempotencyKey = execution?.idempotencyKey || execution?.idempotency_key || '';
  const shouldFetchRemediationLinks = Boolean(execution && workflowId);
  const agentRunTrackingInitializedRef = useRef(false);
  const previousAgentRunIdRef = useRef(resolvedAgentRunId);
  const [showAgentRunAttachNotice, setShowAgentRunAttachNotice] = useState(false);

  useEffect(() => {
    if (!execution) {
      return undefined;
    }

    if (!agentRunTrackingInitializedRef.current) {
      agentRunTrackingInitializedRef.current = true;
      previousAgentRunIdRef.current = resolvedAgentRunId;
      setShowAgentRunAttachNotice(false);
      return undefined;
    }

    if (!resolvedAgentRunId) {
      previousAgentRunIdRef.current = '';
      setShowAgentRunAttachNotice(false);
      return;
    }

    if (previousAgentRunIdRef.current === resolvedAgentRunId) {
      return undefined;
    }

    if (!previousAgentRunIdRef.current) {
      previousAgentRunIdRef.current = resolvedAgentRunId;
      setShowAgentRunAttachNotice(true);
      const timeout = window.setTimeout(() => {
        setShowAgentRunAttachNotice(false);
      }, 250);
      return () => window.clearTimeout(timeout);
    }

    previousAgentRunIdRef.current = resolvedAgentRunId;
    setShowAgentRunAttachNotice(false);
    return undefined;
  }, [execution, resolvedAgentRunId]);

  const chatTabActive = detailSubroute === 'chat';
  const executionTabActive = detailSubroute === 'execution';
  const evidenceTabActive = detailSubroute === 'evidence';
  const stepsTabActive = executionTabActive;
  const artifactsTabActive = evidenceTabActive;
  const detailsTabActive = detailSubroute === 'details';
  const runsTabActive = executionTabActive;
  // Chat reads the ledger only to name the bound step, so it does not poll it.
  const stepLedgerPolled = stepsTabActive || artifactsTabActive;
  const shouldFetchStepLedger = (stepLedgerPolled || chatTabActive) && Boolean(execution?.stepsHref);

  const modelTierObservabilityQuery = useQuery({
    queryKey: ['agent-run-observability-events', resolvedAgentRunId],
    queryFn: () => fetchObservabilityEvents(
      payload.apiBase,
      resolvedAgentRunId,
      agentRunRoutes.observabilityEvents,
    ),
    enabled: detailsTabActive && Boolean(resolvedAgentRunId),
    staleTime: isTerminalExecution ? Infinity : detailPoll,
    retry: false,
  });

  const stepsQuery = useQuery({
    queryKey: ['workflow-detail-steps', workflowId, execution?.stepsHref],
    queryFn: () => fetchStepLedger(String(execution?.stepsHref || '')),
    enabled: shouldFetchStepLedger,
    refetchInterval: shouldFetchStepLedger && stepLedgerPolled && !isTerminalExecution ? detailPoll : false,
    staleTime: evidenceStaleTime,
  });
  // Chat asks again when its bound step was added after the ledger loaded,
  // such as a remediation attempt.
  const refetchStepLedger = () => {
    if (shouldFetchStepLedger) void stepsQuery.refetch();
  };
  const branchesQuery = useQuery({
    queryKey: ['workflow-detail-checkpoint-branches', workflowId],
    queryFn: () => fetchCheckpointBranches(payload.apiBase, workflowId),
    enabled: stepsTabActive && Boolean(execution && workflowId),
    refetchInterval: stepsTabActive && !isTerminalExecution ? detailPoll : false,
    staleTime: evidenceStaleTime,
  });
  const branches = branchesQuery.data?.items ?? [];
  const selectedBranch = branches.find((branch) => branch.branchId === selectedBranchId) || branches[0] || null;
  useEffect(() => {
    const firstBranch = branches[0];
    if (firstBranch) {
      const exists = branches.some((branch) => branch.branchId === selectedBranchId);
      if (!selectedBranchId || !exists) {
        setSelectedBranchId(firstBranch.branchId);
      }
    } else if (selectedBranchId) {
      setSelectedBranchId('');
    }
  }, [branches, selectedBranchId]);
  const selectedBranchTurnsQuery = useQuery({
    queryKey: ['workflow-detail-checkpoint-branch-turns', workflowId, selectedBranch?.branchId],
    queryFn: () => fetchCheckpointBranchTurns(payload.apiBase, workflowId, String(selectedBranch?.branchId || '')),
    enabled: stepsTabActive && Boolean(workflowId && selectedBranch?.branchId),
    refetchInterval: stepsTabActive && !isTerminalExecution ? detailPoll : false,
    staleTime: evidenceStaleTime,
  });
  const latestRunId = stepsQuery.data?.runId || runId;
  const artifactRunId = execution?.stepsHref ? stepsQuery.data?.runId : runId;
  const retryOptions = useMemo(
    () => retryStepOptions(stepsQuery.data?.steps || [], execution?.retryFromStep?.failedStepId),
    [execution?.retryFromStep?.failedStepId, stepsQuery.data?.steps],
  );

  // The newest page is polled while the run is active; older pages load on
  // request, and a poll refetches every loaded page from fresh cursors.
  const artifactsQuery = useInfiniteQuery({
    queryKey: ['workflow-detail-artifacts', namespace, workflowId, artifactRunId],
    initialPageParam: null as string | null,
    queryFn: async ({ pageParam }) => {
      const params = new URLSearchParams({ limit: String(EVIDENCE_ARTIFACT_PAGE_SIZE) });
      if (pageParam) params.set('cursor', pageParam);
      const path = `${payload.apiBase}/executions/${encodeURIComponent(namespace)}/${encodeURIComponent(workflowId)}/${encodeURIComponent(artifactRunId || '')}/artifacts?${params}`;
      const response = await fetchApiResponse(path, undefined, 'Artifacts');
      return ArtifactListSchema.parse(await response.json());
    },
    getNextPageParam: (page) => page.nextCursor || undefined,
    enabled:
      artifactsTabActive &&
      Boolean(namespace && workflowId && artifactRunId),
    refetchInterval: namespace && workflowId && artifactRunId && !isTerminalExecution
      ? detailPoll
      : false,
    staleTime: evidenceStaleTime,
  });
  const evidenceArtifacts = useMemo(
    () => uniqueArtifacts((artifactsQuery.data?.pages ?? []).flatMap((page) => page.artifacts)),
    [artifactsQuery.data],
  );

  const latestReportQuery = useQuery({
    queryKey: ['workflow-detail-latest-report', namespace, workflowId, artifactRunId],
    queryFn: async () => {
      const path = `${payload.apiBase}/executions/${encodeURIComponent(namespace)}/${encodeURIComponent(workflowId)}/${encodeURIComponent(artifactRunId || '')}/artifacts?link_type=report.primary&latest_only=true`;
      const response = await fetchApiResponse(path, undefined, 'Report');
      return ArtifactListSchema.parse(await response.json());
    },
    enabled:
      artifactsTabActive &&
      Boolean(namespace && workflowId && artifactRunId),
    refetchInterval: namespace && workflowId && artifactRunId && !isTerminalExecution
      ? detailPoll
      : false,
    staleTime: evidenceStaleTime,
  });

  const runSummaryQuery = useQuery({
    queryKey: ['workflow-detail-run-summary', summaryArtifactRef],
    queryFn: () => fetchRunSummaryArtifact(payload.apiBase, summaryArtifactRef),
    enabled: detailsTabActive && Boolean(summaryArtifactRef),
    refetchInterval: detailsTabActive && summaryArtifactRef && !isTerminalExecution ? detailPoll : false,
    staleTime: evidenceStaleTime,
  });
  const inboundRemediationsQuery = useQuery({
    queryKey: ['workflow-detail-remediations', workflowId, 'inbound'],
    queryFn: async () => {
      const response = await fetchApiResponse(
        `${payload.apiBase}/executions/${encodeURIComponent(workflowId)}/remediations?direction=inbound`,
        undefined,
        'Remediations',
      );
      return RemediationLinksSchema.parse(await response.json());
    },
    enabled: artifactsTabActive && shouldFetchRemediationLinks,
    staleTime: evidenceStaleTime,
  });
  const outboundRemediationsQuery = useQuery({
    queryKey: ['workflow-detail-remediations', workflowId, 'outbound'],
    queryFn: async () => {
      const response = await fetchApiResponse(
        `${payload.apiBase}/executions/${encodeURIComponent(workflowId)}/remediations?direction=outbound`,
        undefined,
        'Remediations',
      );
      return RemediationLinksSchema.parse(await response.json());
    },
    enabled: artifactsTabActive && shouldFetchRemediationLinks,
    staleTime: evidenceStaleTime,
  });
  const executionRunSummary = RunSummaryArtifactSchema.safeParse(
    execution?.finishSummary,
  );
  const runSummary =
    runSummaryQuery.data ||
    (executionRunSummary.success ? executionRunSummary.data : null);
  const agentResult = execution?.agentResult ?? runSummary?.agentResult;
  const displayedMergeAutomation =
    execution?.mergeAutomation || runSummary?.mergeAutomation || null;
  const workflowDisplayStatus = resolveWorkflowDisplayStatus(execution?.rawState, execution?.state, execution?.status);
  const displayedSummary = formatWorkflowSummary(
    runSummary?.operatorSummary || execution?.summary,
    workflowDisplayStatus,
    execution?.objectiveOutcome,
    execution?.completionDisposition,
  );
  const displayedOutcomeReason = runSummary?.finishOutcome?.reason
    ? formatWorkflowSummary(runSummary.finishOutcome.reason, workflowDisplayStatus, execution?.objectiveOutcome, execution?.completionDisposition)
    : null;
  const runSummaryDiagnosticsRef =
    runSummary?.failure?.diagnosticsRef || runSummary?.lastStep?.diagnosticsRef || '';
  const runSummaryDiagnosticsHref = runSummaryDiagnosticsRef
    ? canonicalArtifactRefHref(payload.apiBase, runSummaryDiagnosticsRef)
    : null;
  const displayedLastStepSummary = runSummary?.lastStep?.summary
    ? formatWorkflowSummary(runSummary.lastStep.summary, workflowDisplayStatus, execution?.objectiveOutcome, execution?.completionDisposition)
    : null;
  const prUrl =
    normalizeGitHubPullRequestUrl(execution?.prUrl) ||
    normalizeGitHubPullRequestUrl(runSummary?.publishContext?.pullRequestUrl);
  const dependencyOutcomesById = useMemo(() => {
    const entries = (execution?.dependencyOutcomes || []).map((item) => [item.workflowId, item] as const);
    return new Map(entries);
  }, [execution?.dependencyOutcomes]);
  const prerequisiteRows = useMemo(() => {
    const ids = execution?.dependsOn || [];
    if (!execution) {
      return [];
    }
    const uniqueByWorkflowId = <T extends { workflowId: string }>(items: T[]): T[] => {
      const seen = new Set<string>();
      return items.filter((item) => {
        if (seen.has(item.workflowId)) return false;
        seen.add(item.workflowId);
        return true;
      });
    };
    if (execution.prerequisites.length > 0) {
      return uniqueByWorkflowId(execution.prerequisites);
    }
    return uniqueByWorkflowId(ids.map((workflowId) => ({
      workflowId,
      title: workflowId,
      summary: null,
      state: null,
      closeStatus: null,
      workflowType: 'MoonMind.UserWorkflow',
    })));
  }, [execution]);
  const dependentRows = useMemo(() => {
    const seen = new Set<string>();
    return (execution?.dependents || []).filter((item) => {
      if (seen.has(item.workflowId)) return false;
      seen.add(item.workflowId);
      return true;
    });
  }, [execution?.dependents]);
  const hasDependencySection = Boolean(
    execution &&
      (execution.hasDependencies ||
        execution.dependsOn.length > 0 ||
        execution.prerequisites.length > 0 ||
        execution.dependents.length > 0),
  );
  const hasStepsEndpoint = Boolean(execution?.stepsHref);
  const showExecutionObservationFallback =
    !hasStepsEndpoint || (!stepsQuery.isLoading && !stepsQuery.data);
  const branchesByStep = useMemo(() => buildBranchGroups(branches), [branches]);

  const invalidate = () => {
    // Actions are the only cross-query refresh trigger; the list otherwise
    // refreshes through its own (pausable) polling.
    void queryClient.invalidateQueries({ queryKey: ['workflow-list'] });
    void queryClient.invalidateQueries({ queryKey: ['workflow-detail', encodedTaskId] });
    void queryClient.invalidateQueries({ queryKey: ['workflow-detail-steps', workflowId] });
    void queryClient.invalidateQueries({ queryKey: ['workflow-detail-artifacts', namespace, workflowId, artifactRunId] });
    void queryClient.invalidateQueries({ queryKey: ['workflow-detail-latest-report', namespace, workflowId, artifactRunId] });
    void queryClient.invalidateQueries({ queryKey: ['workflow-detail-run-summary', summaryArtifactRef] });
    void queryClient.invalidateQueries({ queryKey: ['workflow-detail-remediations', workflowId] });
    void queryClient.invalidateQueries({ queryKey: ['workflow-detail-checkpoint-branches', workflowId] });
    void queryClient.invalidateQueries({ queryKey: ['workflow-detail-checkpoint-branch-turns', workflowId] });
  };

  const updateMutation = useMutation({
    mutationFn: async (body: Record<string, unknown>) => {
      const response = await fetchApiResponse(`${payload.apiBase}/executions/${encodeURIComponent(workflowId)}/update`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify(body),
      });
      return response.json();
    },
    onSuccess: invalidate,
    onError: (error: Error) => setActionError(error.message),
  });

  const signalMutation = useMutation({
    mutationFn: async ({
      signalName,
      payload: signalPayload,
    }: {
      signalName: string;
      payload?: Record<string, unknown>;
    }) => {
      const response = await fetchApiResponse(`${payload.apiBase}/executions/${encodeURIComponent(workflowId)}/signal`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify({
          signalName,
          payload: signalPayload ?? {},
        }),
      });
      return response.json();
    },
    onSuccess: invalidate,
    onError: (error: Error) => setActionError(error.message),
  });

  const cancelMutation = useMutation({
    mutationFn: async ({
      action = 'cancel',
      graceful = true,
    }: {
      action?: 'cancel' | 'reject';
      graceful?: boolean;
    }) => {
      const response = await fetchApiResponse(`${payload.apiBase}/executions/${encodeURIComponent(workflowId)}/cancel`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify({
          action,
          graceful,
        }),
      });
      return response.json();
    },
    onSuccess: (result, { graceful = true }) => {
      setActionNotice(
        graceful
          ? 'Cancellation requested.'
          : result.closeStatus === 'terminated' || result.closeStatus === 'canceled'
            ? 'Workflow force canceled.'
            : 'Workflow was already closed; status refreshed.',
      );
      invalidate();
    },
    onError: (error: Error) => setActionError(error.message),
  });

  const retryFromStepMutation = useMutation({
    mutationFn: ({ stepId }: { stepId: string | null }) =>
      requestRetryFromStep({
        apiBase: payload.apiBase,
        workflowId,
        sourceRunId: execution?.retryFromStep?.sourceRunId || latestRunId || runId || null,
        stepId,
      }),
    onSuccess: (result) => {
      setActionNotice(result.message || 'Retry started.');
      invalidate();
    },
    onError: (error: Error) => setActionError(error.message),
  });

  const retryPublicationMutation = useMutation({
    mutationFn: async () => {
      const response = await fetchApiResponse(
        `${payload.apiBase}/executions/${encodeURIComponent(workflowId)}/retry-publication`,
        {
          method: 'POST',
          credentials: 'include',
          headers: { Accept: 'application/json' },
        },
      );
      return response.json();
    },
    onSuccess: () => {
      setActionNotice('Publication-only recovery started.');
      invalidate();
    },
    onError: (error: Error) => setActionError(error.message),
  });

  const createRemediationMutation = useMutation({
    mutationFn: async (securityFinding?: SecurityFindingSelection) => {
      if (!execution) {
        throw new Error('Workflow detail is required before remediation can be drafted.');
      }
      const draft = buildRemediationCreateDraft(execution, {
        runId: securityFinding ? artifactRunId || runId : latestRunId || runId,
        ...(securityFinding ? { securityFinding } : {}),
      });
      const draftId = storeRemediationCreateDraft(draft);
      navigateToDashboardRoute(remediationCreateDraftHref(draftId));
      return { draft };
    },
    onSuccess: () => {
      setActionNotice('Remediation draft opened in Create.');
    },
    onError: (error: Error) => setActionError(error.message),
  });

  const remediationApprovalMutation = useMutation({
    mutationFn: async ({
      remediationWorkflowId,
      requestId,
      decision,
      comment,
    }: {
      remediationWorkflowId: string;
      requestId: string;
      decision: 'approved' | 'rejected';
      comment?: string;
    }) => {
      const trimmedComment = (comment || '').trim();
      const response = await fetchApiResponse(
        `${payload.apiBase}/executions/${encodeURIComponent(remediationWorkflowId)}/remediation/approvals/${encodeURIComponent(requestId)}`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
          body: JSON.stringify(trimmedComment ? { decision, comment: trimmedComment } : { decision }),
        },
      );
      return response.json();
    },
    onSuccess: () => {
      setActionNotice('Remediation approval decision recorded.');
      invalidate();
    },
    onError: (error: Error) => setActionError(error.message),
  });

  const remediationOperatorMutation = useMutation({
    mutationFn: async ({
      remediationWorkflowId,
      action,
    }: {
      remediationWorkflowId: string;
      action: 'cancel' | 'takeover' | 'resume';
    }) => {
      const encodedWorkflowId = encodeURIComponent(remediationWorkflowId);
      const isCancel = action === 'cancel';
      const response = await fetchApiResponse(
        `${payload.apiBase}/executions/${encodedWorkflowId}/${isCancel ? 'cancel' : 'signal'}`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
          body: JSON.stringify(
            isCancel
              ? { action: 'cancel', graceful: true, reason: 'operator_remediation_control' }
              : {
                  signalName: action === 'takeover' ? 'Pause' : 'Resume',
                  payload: {
                    reason: action === 'takeover'
                      ? 'operator_takeover'
                      : 'operator_resume_after_takeover',
                  },
                },
          ),
        },
      );
      return { action, body: await response.json() };
    },
    onSuccess: ({ action }) => {
      setActionNotice(
        action === 'cancel'
          ? 'Remediation cancellation requested.'
          : action === 'takeover'
            ? 'Operator takeover requested; autonomous remediation is pausing.'
            : 'Remediation resume requested.',
      );
      invalidate();
    },
    onError: (error: Error) => setActionError(error.message),
  });

  const checkpointBranchMutation = useMutation({
    mutationFn: async (request: BranchMutationRequest) => {
      const branchBase = `${payload.apiBase}/executions/${encodeURIComponent(workflowId)}/checkpoint-branches`;
      if (request.kind === 'compare') {
        const response = await fetchApiResponse(
          `${branchBase}/${encodeURIComponent(request.branch.branchId)}/compare?against=${encodeURIComponent(request.againstBranchId)}`,
          { credentials: 'include' },
        );
        return { kind: request.kind, body: CheckpointBranchCompareSchema.parse(await response.json()) };
      }

      let url = branchBase;
      let body: Record<string, unknown>;
      if (request.kind === 'create') {
        const budget = Number.parseFloat(request.draft.maxBudgetUsd);
        body = {
          source: {
            workflowId,
            runId: latestRunId || runId || request.source.refs.childRunId || 'latest',
            logicalStepId: request.source.logicalStepId,
            executionOrdinal: request.source.executionOrdinal || null,
            checkpointBoundary: 'after_execution',
            checkpointRef: stepCheckpointRef(request.source),
            checkpointDigest: null,
          },
          label: request.draft.label.trim(),
          instructions: { text: request.draft.instructions.trim() },
          workspacePolicy: request.draft.workspacePolicy,
          runtimeContextPolicy: request.draft.runtimeContextPolicy,
          publishMode: request.draft.publishMode,
          idempotencyKey: request.idempotencyKey,
          gitWorkBranch: request.draft.gitWorkBranch.trim() || null,
          maxBudgetUsd: Number.isFinite(budget) ? budget : null,
          providerProfileRef: request.draft.providerProfileRef.trim() || null,
          agentProfile: request.draft.agentProfileId
            ? {
                profileId: request.draft.agentProfileId,
                version: request.draft.agentProfileVersion,
                providerProfileRef: request.draft.providerProfileRef.trim() || null,
              }
            : null,
          executionProfileRef: request.draft.executionProfileRef.trim() || null,
          model: request.draft.model.trim() || null,
          effort: request.draft.effort || null,
        };
      } else if (request.kind === 'continue') {
        url = `${branchBase}/${encodeURIComponent(request.branch.branchId)}/continue`;
        body = {
          label: request.branch.label,
          instructions: { text: request.instructions.trim() || 'Continue this checkpoint branch.' },
          workspacePolicy: 'continue_from_previous_execution',
          runtimeContextPolicy: 'reuse_session_new_epoch',
          idempotencyKey: request.idempotencyKey,
          maxBudgetUsd: null,
        };
      } else if (request.kind === 'fork') {
        url = `${branchBase}/${encodeURIComponent(request.branch.branchId)}/fork`;
        body = {
          label: `Fork of ${request.branch.label}`,
          instructions: { text: request.instructions.trim() || 'Fork this checkpoint branch.' },
          workspacePolicy: 'apply_previous_execution_diff_to_clean_baseline',
          runtimeContextPolicy: 'fresh_agent_run',
          idempotencyKey: request.idempotencyKey,
          maxBudgetUsd: null,
        };
      } else if (request.kind === 'promote') {
        url = `${branchBase}/${encodeURIComponent(request.branch.branchId)}/promote`;
        body = {
          expectedHeadStepExecutionId: request.branch.currentHeadStepExecutionId,
          expectedHeadCommit: request.branch.currentHeadCommit || null,
          acceptedOutputRefs: request.branch.artifactRefs || {},
          gateEvidence: {
            verdict: branchPromotionGateVerdict(request.branch),
            checkpointRef: request.branch.currentHeadCheckpointRef || request.branch.sourceCheckpointRef,
          },
          sideEffectDisposition: {
            status: branchPromotionSideEffectStatus(request.branch),
            publishStatus: request.branch.publishStatus || 'unpublished',
            pullRequestUrl: request.branch.pullRequestUrl || null,
          },
          downstreamInvalidation: {
            competingBranchIds: request.competingBranches.map((branch) => branch.branchId),
          },
          approvalEvidence: null,
          policyEvidence: { requestedFrom: 'workflow-detail', freshHeadValidated: true },
          policyRequiresApproval: false,
          idempotencyKey: request.idempotencyKey,
        };
      } else if (request.kind === 'publish') {
        url = `${branchBase}/${encodeURIComponent(request.branch.branchId)}/publish`;
        body = {
          mode: 'pull_request',
          repository: request.branch.gitRepository,
          baseBranch: request.branch.gitBaseBranch,
          headBranch: request.branch.gitWorkBranch,
          provider: 'github',
          idempotencyKey: request.idempotencyKey,
        };
      } else {
        url = `${branchBase}/${encodeURIComponent(request.branch.branchId)}/archive`;
        body = {
          reason: 'Archived from workflow detail Branch Explorer.',
          idempotencyKey: request.idempotencyKey,
        };
      }

      const response = await fetchApiResponse(url, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify(body),
      });
      return { kind: request.kind, body: await response.json() };
    },
    onSuccess: (result) => {
      if (result.kind === 'compare') {
        setLatestBranchCompare(result.body as z.infer<typeof CheckpointBranchCompareSchema>);
        setActionNotice('Branch comparison evidence refreshed.');
      } else {
        setLatestBranchCompare(null);
        setActionNotice(`Checkpoint branch ${result.kind} submitted.`);
      }
      invalidate();
    },
    onError: (error: Error) => setActionError(error.message),
  });

  const onRename = () => {
    setActionError(null);
    setActiveWorkflowDialog('rename');
  };

  const onPause = () => {
    setActionError(null);
    signalMutation.mutate({ signalName: 'Pause', payload: {} });
  };

  const onResume = () => {
    setActionError(null);
    signalMutation.mutate({ signalName: 'Resume', payload: {} });
  };

  const onRetryFromStep = (stepId: string | null = null) => {
    setActionError(null);
    retryFromStepMutation.mutate({ stepId });
  };

  const onBypassDependencies = () => {
    setActionError(null);
    setActionNotice(null);
    signalMutation.mutate(
      {
        signalName: 'BypassDependencies',
        payload: { reason: 'Dependency wait bypassed by operator from the dashboard.' },
      },
      {
        onSuccess: () => {
          setActionNotice('Dependency wait bypass was requested.');
        },
      },
    );
  };

  const onCancel = () => {
    setActionError(null);
    cancelMutation.mutate({ action: 'cancel', graceful: true });
  };

  const onForceCancel = () => {
    setActionError(null);
    cancelMutation.mutate({ action: 'cancel', graceful: false });
  };

  const onReject = () => {
    setActionError(null);
    cancelMutation.mutate({ action: 'reject', graceful: true });
  };

  const { requestConfirmation, confirmationDialog } = useActionConfirmation();
  // Promoting, publishing and archiving a branch change shared or outside
  // state the dashboard cannot undo, so they are confirmed first. The other
  // branch actions start new work or only read.
  const onBranchAction = (request: BranchMutationRequest) => {
    const submit = () => {
      setActionError(null);
      checkpointBranchMutation.mutate(request);
    };
    if (request.kind !== 'promote' && request.kind !== 'publish' && request.kind !== 'archive') {
      submit();
      return;
    }
    const { branch } = request;
    const confirmation = {
      promote: {
        title: 'Promote branch?',
        consequence:
          'Accepts this branch as the result for its step. Only one branch per step can be promoted, and the dashboard cannot undo it.',
        confirmLabel: 'Promote branch',
      },
      publish: {
        title: 'Publish branch?',
        consequence: `Publishes this branch for review as a GitHub pull request from ${branch.gitWorkBranch} into ${branch.gitBaseBranch} in ${branch.gitRepository}.`,
        confirmLabel: 'Publish branch',
      },
      archive: {
        title: 'Archive branch?',
        consequence:
          'Archived branches cannot be continued, promoted, or published, and the dashboard cannot restore them.',
        confirmLabel: 'Archive branch',
        danger: true,
      },
    }[request.kind];
    requestConfirmation({
      ...confirmation,
      subject: branch.label || branch.branchId,
      compactId: branch.branchId,
      onConfirm: submit,
    });
  };
  // Takeover and resume pause or resume the remediation and stay reversible;
  // only cancel ends it, so only cancel asks first.
  const onRemediationOperatorControl = (
    remediationWorkflowId: string,
    action: 'cancel' | 'takeover' | 'resume',
  ) => {
    const submit = () => {
      setActionError(null);
      remediationOperatorMutation.mutate({ remediationWorkflowId, action });
    };
    if (action !== 'cancel') {
      submit();
      return;
    }
    requestConfirmation({
      title: 'Cancel remediation?',
      subject: 'Remediation workflow',
      compactId: remediationWorkflowId,
      consequence:
        'The remediation workflow stops gracefully and ends as canceled. This cannot be undone.',
      confirmLabel: 'Cancel remediation',
      danger: true,
      onConfirm: submit,
    });
  };

  const actions = execution?.actions;
  const busy =
    updateMutation.isPending ||
    signalMutation.isPending ||
    cancelMutation.isPending ||
    retryFromStepMutation.isPending ||
    retryPublicationMutation.isPending ||
    createRemediationMutation.isPending ||
    remediationApprovalMutation.isPending ||
    checkpointBranchMutation.isPending;
  const editHref = workflowId ? taskEditForRerunHref(workflowId) : '';
  const compareHref =
    workflowId && actions?.canEditForRerun ? taskCompareHref(workflowId) : '';
  const detailHref =
    workflowId && typeof window !== 'undefined'
      ? `${window.location.pathname}${window.location.search}`
      : '/workflows';
  const workflowSubject = execution?.title?.trim() || taskId || workflowId || 'Workflow';
  const onRerun = () => {
    setActionError(null);
    if (busy || !workflowId) return;
    recordTemporalTaskEditingClientEvent({
      event: 'detail_rerun_click',
      mode: 'detail',
      workflowId,
    });
    updateMutation.mutate(
      { updateName: 'RequestRerun' },
      {
        onSuccess: (result) => {
          toast.success({
            title: 'Rerun requested',
            message: `${workflowSubject} has been queued.`,
            action: {
              label: 'View workflow',
              href: workflowActionResultHref(result, detailHref),
            },
          });
        },
      },
    );
  };
  const canCreateRemediation = Boolean(execution && isRemediationEligibleTarget(execution));
  const canShowEditWorkflow = Boolean(actions?.canEditForRerun);
  const editTaskUnavailableReason = canShowEditWorkflow
    ? null
    : actions?.disabledReasons?.canEditForRerun || null;
  const rerunUnavailableReason = actions?.disabledReasons?.canRerun || null;
  const taskInstructions = execution?.taskInstructions?.trim() || '';
  const hasTaskInstructions = taskInstructions.length > 0;
  const runtimeCommand = runtimeCommandFromExecution(execution);
  const hasRuntimeCommand = Object.keys(runtimeCommand).length > 0;
  const shouldShowRuntimeCommand =
    hasRuntimeCommand ||
    taskInstructions.startsWith('/') ||
    taskInstructions.startsWith('\\/');
  const hasInterventionSection = Boolean(
    actions &&
      (
        actions.canPause ||
        actions.canResume ||
        actions.canCancel ||
        actions.canForceCancel ||
        actions.canReject ||
        (execution?.interventionAudit?.length ?? 0) > 0
      ),
  );
  const actionDisabledReason = (key: string): string | null =>
    describeWorkflowActionDisabledReason(actions?.disabledReasons?.[key]);
  const workflowActionMenuItems: WorkflowActionMenuItem[] = buildWorkflowActionMenuItems({
    actionsOn,
    actions,
    busy,
    taskEditingOn,
    disabledReason: actionDisabledReason,
    editHref,
    compareHref,
    canShowEditWorkflow,
    editTaskDisabledReason: describeWorkflowActionDisabledReason(editTaskUnavailableReason),
    rerunDisabledReason: describeWorkflowActionDisabledReason(rerunUnavailableReason),
    canCreateRemediation,
    handlers: {
      onRename,
      onEditTask: () => {
        if (busy) return;
        recordTemporalTaskEditingClientEvent({
          event: 'detail_edit_click',
          mode: 'detail',
          workflowId,
        });
      },
      onCompareRun: () => {
        if (busy) return;
        recordTemporalTaskEditingClientEvent({
          event: 'detail_compare_click',
          mode: 'detail',
          workflowId,
        });
      },
      onRerun,
      onRetryFromStep: () => onRetryFromStep(null),
      onRetryPublication: () => {
        setActionError(null);
        retryPublicationMutation.mutate();
      },
      onPause,
      onResume,
      onReject,
      onCancel,
      onForceCancel,
      onBypassDependencies,
      onCreateRemediation: () => {
        setActionError(null);
        createRemediationMutation.mutate(undefined);
      },
    },
  });
  const primaryActionItems = selectPrimaryWorkflowActions(workflowActionMenuItems);
  const runPrimaryAction = (item: WorkflowActionMenuItem) => {
    if (item.disabledReason) return;
    if (item.confirmation) {
      requestConfirmation({
        ...item.confirmation,
        subject: workflowSubject,
        compactId: taskId || workflowId || '',
        danger: item.danger ?? false,
        onConfirm: () => item.onSelect?.(),
      });
      return;
    }
    item.onSelect?.();
  };
  const toggleStep = (logicalStepId: string) => {
    setExpandedSteps((prev) => ({
      ...prev,
      [logicalStepId]: !prev[logicalStepId],
    }));
  };
  const workflowDialogSubject = execution?.title?.trim() || taskId || 'Workflow';
  const workflowDialogId = taskId || workflowId || '';
  const closeWorkflowDialog = () => {
    setActiveWorkflowDialog(null);
    setActionError(null);
  };
  const confirmWorkflowDialog = (value: string) => {
    const closeOnSuccess = { onSuccess: () => setActiveWorkflowDialog(null) };
    switch (activeWorkflowDialog) {
      case 'rename':
        updateMutation.mutate(
          { updateName: 'SetTitle', title: value },
          closeOnSuccess,
        );
        break;
      default:
        break;
    }
  };
  const primaryReport = latestReportQuery.data?.artifacts[0] ?? null;
  const relatedReports = relatedReportArtifacts(evidenceArtifacts);
  const stepTabCount = stepsQuery.data?.steps.length ?? null;
  const artifactTabCount = artifactsQuery.data
    ? `${evidenceArtifacts.length}${artifactsQuery.hasNextPage ? '+' : ''}`
    : null;
  const runTabCount = execution ? (execution.relatedRuns?.length ?? 0) + 1 : null;
  const modelTierResolution = execution
    ? persistedModelTierResolution(execution, modelTierObservabilityQuery.data)
    : null;
  const modelTierFallback = modelTierResolution
    ? modelTierFallbackExplanation(modelTierResolution)
    : null;
  const historicalModel = modelTierResolution?.resolvedModel?.trim() || execution?.model;
  const historicalEffort = modelTierResolution?.resolvedEffort?.trim() || execution?.effort;
  const historicalProfileId = modelTierResolution?.providerProfileId?.trim() || execution?.profileId;
  // Execution detail records the stable profile ID only; the current profile
  // list supplies the operator-facing label, falling back to the ID.
  const providerProfileLabelsQuery = useQuery({
    queryKey: ['workflow-detail', 'provider-profile-labels'],
    enabled: detailsTabActive && Boolean(historicalProfileId?.trim()),
    staleTime: 60_000,
    queryFn: async (): Promise<Map<string, string>> => {
      const response = await fetchApiResponse(
        `${payload.apiBase}/v1/provider-profiles`,
        { credentials: 'same-origin' },
        'Provider Profiles',
      );
      const value: unknown = await response.json();
      const labels = new Map<string, string>();
      if (!Array.isArray(value)) return labels;
      for (const entry of value) {
        const record = entry && typeof entry === 'object' ? (entry as Record<string, unknown>) : null;
        const id = typeof record?.profile_id === 'string' ? record.profile_id.trim() : '';
        const label = typeof record?.account_label === 'string' ? record.account_label.trim() : '';
        if (id && label) labels.set(id, label);
      }
      return labels;
    },
  });
  // The schedule's name reads better than its id; the id stands in until the
  // definition loads or when it cannot be read.
  const recurrenceDefinitionId = execution?.recurrence?.definitionId || '';
  const recurrenceNameQuery = useQuery({
    queryKey: ['workflow-detail', 'recurrence-name', recurrenceDefinitionId],
    enabled: detailsTabActive && Boolean(recurrenceDefinitionId),
    staleTime: 5 * 60_000,
    retry: false,
    queryFn: async (): Promise<string | null> => {
      let response: Response;
      try {
        response = await fetchApiResponse(
          `${payload.apiBase}/recurring-workflows/${encodeURIComponent(recurrenceDefinitionId)}`,
          { credentials: 'same-origin' },
        );
      } catch (error) {
        if (error instanceof ApiError) return null;
        throw error;
      }
      const value: unknown = await response.json();
      const name = value && typeof value === 'object' ? (value as Record<string, unknown>).name : null;
      return typeof name === 'string' && name.trim() ? name.trim() : null;
    },
  });
  const sourceContext = resolveWorkflowSourceContext(execution);
  const sessionDiagnostics = execution ? (
    <WorkflowChatDiagnostics
      apiBase={payload.apiBase}
      execution={execution}
      workflowId={workflowId}
      explicitBridgeSessionId={explicitBridgeSessionId}
      idempotencyKey={executionIdempotencyKey}
      detailPoll={detailPoll}
      logStreamingEnabled={logStreamingEnabled}
      resolvedAgentRunId={resolvedAgentRunId}
      showAgentRunAttachNotice={showAgentRunAttachNotice}
      isTerminal={isTerminalExecution}
      routes={agentRunRoutes}
    />
  ) : null;
  const pageTitle = execution?.title?.trim() || 'Workflow';
  const skillWarning =
    execution?.skillRuntime?.diagnostics?.cause?.trim() ||
    execution?.skillRuntime?.diagnostics?.remediation?.trim() ||
    null;
  const recordedProfileLabel = historicalProfileId
    ? providerProfileLabelsQuery.data?.get(historicalProfileId.trim()) || null
    : null;
  return (
    <div className="stack workflow-detail-page">
      <PageHeader
        title={pageTitle}
        actions={
          taskId ? (
            <>
              {primaryActionItems.length > 0 ? (
                <div className="td-primary-actions" role="group" aria-label="Primary workflow actions">
                  {primaryActionItems.map((item) => (
                    <Button
                      key={item.id}
                      variant="secondary"
                      size="sm"
                      disabled={Boolean(item.disabledReason)}
                      title={item.disabledReason ?? undefined}
                      onClick={() => runPrimaryAction(item)}
                    >
                      {item.label}
                    </Button>
                  ))}
                </div>
              ) : null}
              <IconMenuButton
                items={workflowActionMenuItems}
                ariaLabel="Workflow actions"
                subject={workflowDialogSubject}
                subjectId={workflowDialogId}
              />
            </>
          ) : null
        }
      >
        <div className="toolbar-identity-row">
          {execution ? (
            <WorkflowLifecycleStatusPill
              completionDisposition={execution.completionDisposition}
              objectiveOutcome={execution.objectiveOutcome}
              status={workflowDisplayStatus}
            />
          ) : null}
          {taskId ? (
            <span className="page-meta td-workflow-id" title="Workflow ID">
              <code className="text-xs break-all">{taskId}</code>
            </span>
          ) : null}
        </div>
      </PageHeader>

      {taskId ? (
        <div className="td-subroute-nav-row">
          <WorkflowDetailSubrouteNav
            workflowId={taskId}
            current={detailSubroute}
            search={search}
            onNavigate={setDetailSubroute}
            stepCount={stepTabCount}
            artifactCount={artifactTabCount}
            runCount={runTabCount}
          />
        </div>
      ) : null}

      <DashboardActionDialog
        open={activeWorkflowDialog === 'rename'}
        title="Rename workflow"
        subject={workflowDialogSubject}
        compactId={workflowDialogId}
        consequence="Set a dashboard title for this workflow. Execution history, artifacts, and workflow identity stay unchanged."
        valueLabel="Workflow title"
        valueRequired
        initialValue={execution?.title || ''}
        confirmLabel={updateMutation.isPending ? 'Renaming' : 'Rename workflow'}
        confirmPending={updateMutation.isPending}
        disabledReason={actionDisabledReason('canSetTitle')}
        error={activeWorkflowDialog === 'rename' ? actionError : null}
        onCancel={closeWorkflowDialog}
        onConfirm={confirmWorkflowDialog}
      />
      {confirmationDialog}

      {actionError ? <div className="notice error">{actionError}</div> : null}
      {actionNotice ? (
        <div className="notice" role="status">
          {actionNotice}
          <Button variant="secondary"
            type="button"
            onClick={() => setActionNotice(null)}
          >
            Dismiss
          </Button>
        </div>
      ) : null}

      {detailQuery.isLoading ? (
        <LoadingPlaceholder
          surface="workflow-detail"
          region="summary"
          variant="detail"
          density="detail-heavy"
          preserveContext
        />
      ) : !execution && detailQuery.isError ? (
        <ApiErrorState error={detailQuery.error} subject="workflow" onRetry={() => void detailQuery.refetch()} headingLevel={2} />
      ) : execution ? (
        <>
          <QueryStaleNotice query={detailQuery} />
          {chatTabActive ? (
            execution ? (
              <WorkflowNativeChatRoute
                apiBase={payload.apiBase}
                workflowId={workflowId}
                routeWorkflowId={taskId ?? workflowId}
                search={search}
                workflowTitle={workflowSubject}
                steps={stepsQuery.data?.steps ?? null}
                onUnknownStep={refetchStepLedger}
                workflowTerminal={isTerminalExecution}
                pollIntervalMs={detailPoll}
                onNavigate={setDetailSubroute}
              />
            ) : (
              <p className="small" role="status">
                Loading workflow chat…
              </p>
            )
          ) : null}

          {runsTabActive ? (
            <>
              <ExecutionHistoryPanel execution={execution} />
              <RunComparisonPanel execution={execution} />
            </>
          ) : null}

          {detailsTabActive ? (
            <>
          <div className="td-summary-block">
            <h4>Summary</h4>
            <p className="whitespace-pre-wrap">{displayedSummary}</p>
            {displayedOutcomeReason && displayedOutcomeReason !== displayedSummary ? (
              <p className="small" style={{ marginTop: '0.4rem' }}>
                Outcome: {displayedOutcomeReason}
              </p>
            ) : null}
          </div>
          <GovernanceReportBlock
            workflowId={workflowId}
            report={
              (runSummary as { governanceReport?: unknown } | null)?.governanceReport ??
              (execution.finishSummary as { governanceReport?: unknown } | null | undefined)
                ?.governanceReport
            }
          />

          <MetricStrip
            items={[
              {
                label: 'Report',
                value: summaryArtifactRef ? 'Summary available' : 'No canonical report',
              },
              {
                label: 'Run scope',
                value: runTabCount && runTabCount > 1 ? `${runTabCount} runs` : 'Current run only',
              },
            ]}
          />
          <div className="td-inputs">
            <button
              type="button"
              className="td-instructions-toggle"
              aria-expanded={instructionsExpanded}
              aria-controls="workflow-inputs-panel"
              onClick={() => setInstructionsExpanded((current) => !current)}
            >
              {instructionsExpanded ? 'Hide Workflow Inputs' : 'Show Workflow Inputs'}
            </button>
            {instructionsExpanded ? (
              <div id="workflow-inputs-panel" className="td-instructions-panel">
                {hasTaskInstructions ? (
                  <pre>{taskInstructions}</pre>
                ) : (
                  <p className="small">Full workflow inputs are not available for this workflow.</p>
                )}
              </div>
            ) : null}
          </div>
          {shouldShowRuntimeCommand ? <RuntimeCommandDetail command={runtimeCommand} /> : null}
            </>
          ) : null}

          {detailsTabActive ? (
            <div className="td-facts-region">
              {agentResult ? (
                <FactGroup title="Agent result">
                  <Fact label="Execution result">{agentResultFactLabel(agentResult.executionState)}</Fact>
                  <Fact label="Objective result">{agentResultFactLabel(agentResult.objectiveOutcome)}</Fact>
                  <Fact label="Publication">{agentResultFactLabel(agentResult.publicationState)}</Fact>
                  <Fact label="Outputs">{agentResultFactLabel(agentResult.outputAvailability)}</Fact>
                  <Fact label="Retry">{agentResultFactLabel(agentResult.retryDisposition)}</Fact>
                  {agentResult.secondaryErrors?.length ? (
                    <Fact label="Reporting">{agentResult.secondaryErrors.length} reporting error{agentResult.secondaryErrors.length === 1 ? '' : 's'}</Fact>
                  ) : null}
                </FactGroup>
              ) : null}
              <FactGroup title="Agent">
                {execution.agentRequired === false ? (
                  <Fact label="Execution">No agent harness is used; this workflow runs native tools.</Fact>
                ) : null}
                {execution.agentRequired !== false && recordedHarnessLabel(execution.targetRuntime) ? (
                  <Fact label="Harness">{recordedHarnessLabel(execution.targetRuntime)}</Fact>
                ) : null}
                {execution.agentRequired !== false && recordedBackendLabel(execution.targetRuntime) ? (
                  <Fact label="Backend">{recordedBackendLabel(execution.targetRuntime)}</Fact>
                ) : null}
                {execution.agentRequired !== false && historicalModel ? (
                  <Fact label="Model">
                    <code className="text-xs">{historicalModel}</code>
                  </Fact>
                ) : null}
                {historicalProfileId ? (
                  <Fact label={execution.agentRequired === false ? 'Unused Provider Profile' : 'Provider Profile'}>
                    {recordedProfileLabel || (
                      <code className="text-xs break-all">{historicalProfileId}</code>
                    )}
                  </Fact>
                ) : null}
                {execution.agentRequired !== false && recordedProviderSummary(execution, historicalProfileId) ? (
                  <Fact label="Provider">
                    {recordedProviderSummary(execution, historicalProfileId)}
                  </Fact>
                ) : null}
                {execution.agentRequired !== false && historicalEffort ? <Fact label="Effort">{historicalEffort}</Fact> : null}
                {execution.agentRequired !== false && modelTierResolution ? (
                  <>
                    <Fact label="Requested Tier">
                      {modelTierResolution.requestedModelTier === null
                        ? 'Profile default'
                        : `Tier ${modelTierResolution.requestedModelTier}`}
                    </Fact>
                    <Fact label="Effective Tier">
                      Tier {modelTierResolution.effectiveModelTier}
                    </Fact>
                    <Fact label="Tier Label">{modelTierResolution.tierLabel || '—'}</Fact>
                    <Fact label="Fallback Reason">{modelTierFallback || 'No fallback.'}</Fact>
                    <Fact label="Effort Application">
                      {formatStatusLabel(modelTierResolution.effortApplicationStatus)}
                    </Fact>
                  </>
                ) : null}
                {workflowSkillSummary(execution) ? (
                  <Fact label="Skills">{workflowSkillSummary(execution)}</Fact>
                ) : null}
                {skillWarning ? <Fact label="Skill Warning">{skillWarning}</Fact> : null}
              </FactGroup>

              <FactGroup title="Git & Publish">
                {sourceContext.repository ? (
                  <Fact label="Repository">
                    <RepositoryFact repository={sourceContext.repository} />
                  </Fact>
                ) : null}
                <Fact label="Starting Branch">
                  {sourceContext.startingBranch ? (
                    <code className="text-xs break-all" title={sourceContext.startingBranch}>
                      {sourceContext.startingBranch}
                    </code>
                  ) : (
                    <span className="td-fact-empty">
                      {sourceContext.startingBranchState === 'not-recorded' ? 'Not recorded' : 'Not applicable'}
                    </span>
                  )}
                </Fact>
                {execution.publishMode ? (
                  <Fact label="Publish Mode">
                    {formatPublishModeLabel(execution.publishMode)}
                  </Fact>
                ) : null}
                {execution.targetBranch ? (
                  <Fact label="Target Branch">
                    <code className="text-xs break-all">{execution.targetBranch}</code>
                  </Fact>
                ) : null}
                {execution.outputBranch ? (
                  <Fact label={execution.outputBranch.intent === 'terminal_checkpoint' ? 'Saved Work Branch' : 'Published Branch'}>
                    {execution.outputBranch.url ? (
                      <a className="text-xs break-all" href={execution.outputBranch.url} target="_blank" rel="noreferrer">
                        <code>{execution.outputBranch.name}</code>
                      </a>
                    ) : (
                      <code className="text-xs break-all">{execution.outputBranch.name}</code>
                    )}
                  </Fact>
                ) : null}
                {prUrl ? (
                  <Fact label="PR Link">
                    <a className="text-xs break-all" href={prUrl} target="_blank" rel="noreferrer">
                      {prUrl}
                    </a>
                  </Fact>
                ) : null}
              </FactGroup>

              <FactGroup title="Lifecycle">
                <Fact label="Created">{formatWhen(execution.createdAt)}</Fact>
                <Fact label="Started">{formatWhen(execution.startedAt)}</Fact>
                <Fact label="Duration">
                  <WorkflowDurationValue
                    startedAt={execution.startedAt}
                    closedAt={execution.closedAt}
                    running={!isTerminalExecution}
                  />
                </Fact>
                <Fact label="Updated">{formatWhen(execution.updatedAt)}</Fact>
                <Fact label="Closed">{formatWhen(execution.closedAt)}</Fact>
                {execution.scheduledFor ? <Fact label="Scheduled For">{formatWhen(execution.scheduledFor)}</Fact> : null}
                {execution.waitingReason ? <Fact label="Waiting Reason">{execution.waitingReason}</Fact> : null}
                {execution.recurrence?.definitionId ? (
                  <Fact label="Created by">
                    Schedule{' '}
                    <a
                      href={
                        execution.recurrence.href ||
                        `/schedules/${encodeURIComponent(execution.recurrence.definitionId)}`
                      }
                    >
                      {recurrenceNameQuery.data || execution.recurrence.definitionId}
                    </a>
                  </Fact>
                ) : null}
              </FactGroup>

              <TechnicalDetailsDisclosure>
                <FactGroup title="Identifiers">
                  <Fact label="Workflow ID">
                    <code className="text-xs break-all">{workflowId || taskId || '—'}</code>
                  </Fact>
                  <Fact label="Current Run ID">
                    <code className="text-xs break-all">{latestRunId || '—'}</code>
                  </Fact>
                  {resolvedAgentRunId ? (
                    <Fact label="Workflow Run">
                      <code className="text-xs break-all">{resolvedAgentRunId}</code>
                    </Fact>
                  ) : null}
                  {historicalProfileId ? (
                    <Fact label="Provider Profile ID">
                      <code className="text-xs break-all">{historicalProfileId}</code>
                    </Fact>
                  ) : null}
                  {execution.providerId?.trim() ? (
                    <Fact label="Provider ID">
                      <code className="text-xs break-all">{execution.providerId.trim()}</code>
                    </Fact>
                  ) : null}
                  {execution.priority !== null && execution.priority !== undefined ? (
                    <Fact label="Priority">{execution.priority}</Fact>
                  ) : null}
                </FactGroup>
                <FactGroup title="Temporal">
                  <Fact label="Temporal Status">{formatStatusLabel(execution.temporalStatus)}</Fact>
                  <Fact label="Workflow State">{formatStatusLabel(execution.rawState || execution.state)}</Fact>
                  {execution.closeStatus ? <Fact label="Close Status">{formatStatusLabel(execution.closeStatus)}</Fact> : null}
                  <Fact label="Workflow Type">{execution.workflowType || '—'}</Fact>
                  <Fact label="Entry">{execution.entry || '—'}</Fact>
                </FactGroup>
                {execution.omnigentExecutionPlan ? (
                  <FactGroup title="Omnigent authority">
                    <Fact label="Execution Plan">
                      <code className="text-xs break-all">
                        {execution.omnigentExecutionPlan.planRef}
                      </code>
                    </Fact>
                    <Fact label="Plan Digest">
                      <code className="text-xs break-all">
                        {execution.omnigentExecutionPlan.planDigest}
                      </code>
                    </Fact>
                    {execution.omnigentRuntimeProviderTarget ? (
                      <Fact label="Selected Path">
                        <span data-runtime-provider-target>
                          {execution.omnigentRuntimeProviderTarget.targetId} ·{' '}
                          {formatStatusLabel(
                            execution.omnigentRuntimeProviderTarget.state,
                          )}{' '}
                          · rollout generation{' '}
                          {execution.omnigentRuntimeProviderTarget.ruleGeneration ??
                            '—'}
                        </span>
                      </Fact>
                    ) : null}
                    {execution.omnigentRuntimeBinding ? (
                      <>
                        <Fact label="Runtime Binding">
                          <code className="text-xs break-all">
                            {execution.omnigentRuntimeBinding.runtimeBindingRef}
                          </code>
                        </Fact>
                        <Fact label="Binding Fence">
                          revision {execution.omnigentRuntimeBinding.revision ?? '—'} · generation{' '}
                          {execution.omnigentRuntimeBinding.fencingGeneration ?? '—'} ·{' '}
                          {formatStatusLabel(execution.omnigentRuntimeBinding.state)}
                        </Fact>
                      </>
                    ) : (
                      <Fact label="Runtime Binding">
                        Not bound yet; a runtime is attached when a worker starts this run.
                      </Fact>
                    )}
                  </FactGroup>
                ) : null}
                <SkillProvenanceBadge
                  resolvedSkillsetRef={execution.resolvedSkillsetRef}
                  taskSkills={execution.taskSkills}
                  targetSkill={execution.targetSkill}
                  skillRuntime={execution.skillRuntime}
                />
                {actions ? (
                  <FactGroup title="Action Capability Map">
                    <Fact label="Raw Actions">
                      <pre className="text-xs break-all">{JSON.stringify(actions, null, 2)}</pre>
                    </Fact>
                  </FactGroup>
                ) : null}
                {debugOn && execution.debugFields ? (
                  <FactGroup title="Debug Metadata">
                    {buildDebugFieldEntries(execution).map(([key, value]) => (
                      <Fact key={key} label={key}>
                        {formatDebugValue(value)}
                      </Fact>
                    ))}
                  </FactGroup>
                ) : null}
              </TechnicalDetailsDisclosure>
            </div>
          ) : null}

          {detailsTabActive && runSummary ? (
            <section className="stack td-run-summary-region td-evidence-region">
              <h3>Run Summary</h3>
              {runSummary.controlStop?.kind === 'workflow_gate' ? (
                <div className="stack" aria-label="Quality gate outcome">
                  <h4>Quality gate stopped this workflow</h4>
                  <p>
                    Every Step Execution completed as an operation, but the semantic quality gate
                    did not accept the candidate. No failed Step Execution was fabricated.
                  </p>
                  <FlatFactGrid>
                    <Fact label="Gate verdict">{runSummary.controlStop.verdict || '—'}</Fact>
                    <Fact label="Stop reason">{runSummary.controlStop.reasonCode || '—'}</Fact>
                    <Fact label="Publication feasible">
                      {runSummary.controlStop.publicationFeasible ? 'Yes' : 'No'}
                    </Fact>
                    <Fact label="Publication outcome">
                      {runSummary.controlStop.publicationAttempted ? 'Attempted' : 'Not attempted'}
                    </Fact>
                    <Fact label="Preserved candidate">
                      <code className="text-xs break-all">{runSummary.controlStop.workspaceHeadRef || '—'}</code>
                    </Fact>
                    <Fact label="Authoritative remaining work">
                      <code className="text-xs break-all">{runSummary.controlStop.remainingWorkRef || '—'}</code>
                    </Fact>
                  </FlatFactGrid>
                  <p className="small">
                    Edit for rerun and Full retry reuse the original task input.
                    Publication retry only retries the publication handoff; it does not accept the work.
                  </p>
                </div>
              ) : null}
              {runSummary.publishContext?.issueSearch ? (
                <IssueSearchExplanation explanation={runSummary.publishContext.issueSearch} />
              ) : null}
              <FlatFactGrid>
                {runSummary.finishOutcome ? (
                  <>
                    <Fact label="Outcome Code">{runSummary.finishOutcome.code || '—'}</Fact>
                    <Fact label="Outcome Stage">{runSummary.finishOutcome.stage || '—'}</Fact>
                  </>
                ) : null}
                {runSummary.publish ? (
                  <>
                    <Fact label="Publish Status">{formatStatusLabel(runSummary.publish.status)}</Fact>
                    <Fact label="Publish Mode">{formatPublishModeLabel(runSummary.publish.mode) || '—'}</Fact>
                  </>
                ) : null}
              </FlatFactGrid>
              {runSummary.publish?.reason ? (
                <p className="whitespace-pre-wrap">{runSummary.publish.reason}</p>
              ) : null}
              {runSummary.failure?.failureCode ? (
                <FlatFactGrid>
                  <Fact label="Failure Code">{runSummary.failure.failureCode}</Fact>
                  <Fact label="Queued Children">
                    {runSummary.failure.queuedChildCount ?? runSummary.failure.queuedChildren?.length ?? 0}
                  </Fact>
                </FlatFactGrid>
              ) : null}
              {runSummary.failure?.stepTitle || runSummary.failure?.stepId || runSummary.failure?.category ? (
                <FlatFactGrid>
                  <Fact label="Failed Step">{runSummary.failure.stepTitle || runSummary.failure.stepId || '—'}</Fact>
                  <Fact label="Failure Category">{formatStatusLabel(runSummary.failure.category)}</Fact>
                </FlatFactGrid>
              ) : null}
              {runSummary.failure?.queuedChildren?.length ? (
                <FactGroup title="Queued Child Workflows">
                  {runSummary.failure.queuedChildren.map((child, index) => (
                    <Fact key={child.workflowId || child.executionId || `${child.ref || 'child'}-${index}`} label={child.ref || `Child ${index + 1}`}>
                      <code className="text-xs break-all">{child.workflowId || child.executionId || '—'}</code>
                    </Fact>
                  ))}
                </FactGroup>
              ) : null}
              {runSummary.publishContext ? (
                <FlatFactGrid>
                  {runSummary.publishContext.branch ? (
                    <Fact label="Publish Branch">
                      <code className="text-xs break-all">{runSummary.publishContext.branch}</code>
                    </Fact>
                  ) : null}
                  {runSummary.publishContext.baseRef ? (
                    <Fact label="Base Ref">
                      <code className="text-xs break-all">{runSummary.publishContext.baseRef}</code>
                    </Fact>
                  ) : null}
                  {runSummary.publishContext.commitCount !== undefined &&
                  runSummary.publishContext.commitCount !== null ? (
                    <Fact label="Commit Count">{String(runSummary.publishContext.commitCount)}</Fact>
                  ) : null}
                </FlatFactGrid>
              ) : null}
              {runSummary.publishContext?.remediationLoop ? (
                <FactGroup title="Remediation Loop">
                  <Fact label="Loop Status">{formatStatusLabel(runSummary.publishContext.remediationLoop.status)}</Fact>
                  <Fact label="Attempts Materialized">
                    {runSummary.publishContext.remediationLoop.materializedAttempts?.length ?? 0} of {runSummary.publishContext.remediationLoop.hardMaxAttempts}
                  </Fact>
                  <Fact label="Latest Verdict">{runSummary.publishContext.remediationLoop.latestVerdict || '—'}</Fact>
                  <Fact label="Decision Reason">{runSummary.publishContext.remediationLoop.continuationReason || '—'}</Fact>
                  <Fact label="Workspace Head">
                    <code className="text-xs break-all">{runSummary.publishContext.remediationLoop.workspaceHeadRef || '—'}</code>
                  </Fact>
                  <Fact label="Continue-As-New Count">{runSummary.publishContext.remediationLoop.continueAsNewCount ?? 0}</Fact>
                  {runSummary.publishContext.remediationLoop.materializedAttempts?.map((attempt) => (
                    <Fact key={attempt.attempt} label={`Attempt ${attempt.attempt}`}>
                      Attempt {attempt.attempt}: remediation {formatStatusLabel(attempt.remediationStatus || 'pending')};
                      {' '}verification {formatStatusLabel(attempt.verificationStatus || 'pending')}
                    </Fact>
                  ))}
                </FactGroup>
              ) : null}
              {runSummary.publishContext?.boundedStoryLoop?.continuationDecision ? (() => {
                const continuation = runSummary.publishContext.boundedStoryLoop.continuationDecision;
                const progress = continuation.gate?.progressVector;
                const consumed = continuation.budget?.consumed ?? {};
                const attemptsUsed = consumed.attempts ?? 0;
                const attemptsMaximum = continuation.budget?.maxAttempts;
                const unresolvedGaps = progress?.gaps?.filter((gap) => !['passed', 'resolved', 'satisfied'].includes(gap.status)).length;
                return (
                  <section className="stack" aria-label="Remediation progress and budgets">
                    <h4>Remediation progress</h4>
                    <FlatFactGrid>
                      <Fact label="Classification">{formatStatusLabel(progress?.classification) || '—'}</Fact>
                      <Fact label="Gap trend">{progress ? `${unresolvedGaps ?? '—'} unresolved · score ${progress.unresolvedGapScore}${progress.priorUnresolvedGapScore === undefined || progress.priorUnresolvedGapScore === null ? '' : ` (${progress.unresolvedGapScore - progress.priorUnresolvedGapScore >= 0 ? '+' : ''}${progress.unresolvedGapScore - progress.priorUnresolvedGapScore})`}` : '—'}</Fact>
                      <Fact label="Required checks">
                        {progress ? `Passed ${progress.requiredChecks.passed ?? 0}${progress.priorRequiredChecks ? ` (${(progress.requiredChecks.passed ?? 0) - (progress.priorRequiredChecks.passed ?? 0) >= 0 ? '+' : ''}${(progress.requiredChecks.passed ?? 0) - (progress.priorRequiredChecks.passed ?? 0)})` : ''} · Failed ${progress.requiredChecks.failed ?? 0} · Not run ${progress.requiredChecks.not_run ?? 0}` : '—'}
                      </Fact>
                      <Fact label="Semantic no-progress cycles">{consumed.consecutiveNoProgressAttempts ?? 0}</Fact>
                      <Fact label="Hard attempts used / remaining">
                        {attemptsMaximum === undefined ? `${attemptsUsed} / —` : `${attemptsUsed} / ${Math.max(0, attemptsMaximum - attemptsUsed)}`}
                      </Fact>
                      <Fact label="Repeated failure signatures">{progress?.repeatedFailureSignatures?.length ?? 0}</Fact>
                      <Fact label="Resource budgets">
                        {`Provider ${consumed.provider ?? 0}/${continuation.budget?.providerBudget ?? '∞'} · Tokens ${consumed.tokens ?? 0}/${continuation.budget?.tokenBudget ?? '∞'} · Cost ${consumed.cost ?? 0}/${continuation.budget?.costBudget ?? '∞'} · Wall clock ${consumed.elapsedSeconds ?? 0}/${continuation.budget?.maxElapsedSeconds ?? '∞'}`}
                      </Fact>
                      <Fact label="Latest meaningful progress evidence">
                        {progress?.classification === 'meaningful_progress'
                          ? progress.newAuthoritativeEvidenceDigest || progress.relevantDiffDigest || 'Structured gap/check progress'
                          : '—'}
                      </Fact>
                      <Fact label="Exact stop dimension">{continuation.continueLoop ? 'None' : formatStatusLabel(continuation.reason)}</Fact>
                    </FlatFactGrid>
                    {progress?.regressions?.length ? (
                      <p className="small">Regressions: {progress.regressions.map((regression) => formatStatusLabel(regression)).join(', ')}</p>
                    ) : null}
                  </section>
                );
              })() : null}
              {displayedLastStepSummary && displayedLastStepSummary !== displayedSummary ? (
                <div>
                  <strong>Last Step</strong>
                  <p className="whitespace-pre-wrap">{displayedLastStepSummary}</p>
                </div>
              ) : null}
              {runSummaryDiagnosticsHref ? (
                <div className="button-group">
                  <a className="mm-button mm-button--secondary mm-button--sm" href={runSummaryDiagnosticsHref} target="_blank" rel="noreferrer">
                    {runSummary.failure ? 'Open failure diagnostics' : 'Open last step diagnostics'}
                  </a>
                </div>
              ) : runSummaryDiagnosticsRef ? (
                <p className="small">
                  {runSummary.failure ? 'Failure diagnostics:' : 'Last step diagnostics:'}{' '}
                  <code className="text-xs break-all">{runSummaryDiagnosticsRef}</code>
                </p>
              ) : null}
              {runSummary.nextAction ? <p className="small">Next action: {runSummary.nextAction}</p> : null}
            </section>
          ) : null}

          {detailsTabActive ? (() => {
            const review = copyAssessmentReview(execution.inputParameters.assessmentReview);
            return review ? <AssessmentEngagementReview review={review} historical /> : null;
          })() : null}

          {detailsTabActive ? <AssessmentOccurrenceEvidence value={execution.inputParameters.assessmentOccurrence} /> : null}

          {detailsTabActive && displayedMergeAutomation ? (
            <MergeAutomationPanel mergeAutomation={displayedMergeAutomation} />
          ) : null}

          {detailsTabActive ? (
            <IssueLifecyclePanel apiBase={payload.apiBase} evidence={issueLifecycleEvidenceFromExecution(execution)} />
          ) : null}

          {stepsTabActive ? (
            hasStepsEndpoint ? (
            <section className="stack td-steps-region td-evidence-region">
              <div className="step-tl-section-header">
                <h3>Workflow Steps</h3>
                <span className="step-tl-header-meta">
                  <code className="text-xs">{latestRunId || '—'}</code>
                  {stepsQuery.data ? (
                    <span className="step-tl-count">
                      {stepsQuery.data.steps.length} step{stepsQuery.data.steps.length === 1 ? '' : 's'}
                    </span>
                  ) : null}
                </span>
              </div>
              <QueryStaleNotice query={stepsQuery} />
              {stepsQuery.isLoading ? (
                <LoadingPlaceholder
                  surface="workflow-detail"
                  region="steps"
                  variant="list"
                  density="compact"
                  preserveContext
                />
              ) : stepsQuery.isLoadingError ? (
                <div className="notice error">{(stepsQuery.error as Error).message}</div>
              ) : stepsQuery.data ? (
                <>
                  <StepTimingOverview rows={stepsQuery.data.steps} />
                  <div className="step-tl-list">
                    {stepsQuery.data.steps.map((row, idx) => (
                      <StepLedgerRowCard
                        key={row.logicalStepId}
                        apiBase={payload.apiBase}
                        logStreamingEnabled={logStreamingEnabled}
                        row={row}
                        workflowId={workflowId}
                        runId={latestRunId}
                        sourceTemporal={sourceTemporal}
                        historyPollInterval={!isTerminalExecution ? detailPoll : false}
                        evidenceStaleTime={evidenceStaleTime}
                        expanded={Boolean(expandedSteps[row.logicalStepId])}
                        onToggle={() => toggleStep(row.logicalStepId)}
                        isLast={idx === stepsQuery.data.steps.length - 1}
                        routes={agentRunRoutes}
                        branches={branchesByStep.get(stepBranchKey(row)) ?? []}
                      />
                    ))}
                  </div>
                  <BranchExplorerPanel
                    apiBase={payload.apiBase}
                    workflowId={workflowId}
                    runId={latestRunId || runId}
                    rows={stepsQuery.data.steps}
                    branches={branches}
                    selectedBranch={selectedBranch}
                    turns={selectedBranchTurnsQuery.data?.items ?? []}
                    isLoading={branchesQuery.isLoading}
                    error={branchesQuery.isLoadingError ? (branchesQuery.error as Error) : null}
                    turnsError={selectedBranchTurnsQuery.isLoadingError ? (selectedBranchTurnsQuery.error as Error) : null}
                    staleNotice={
                      <>
                        <QueryStaleNotice query={branchesQuery} />
                        <QueryStaleNotice query={selectedBranchTurnsQuery} />
                      </>
                    }
                    actionsEnabled={actionsOn}
                    busy={busy}
                    latestCompare={latestBranchCompare}
                    onSelectBranch={setSelectedBranchId}
                    onBranchAction={onBranchAction}
                  />
                </>
              ) : (
                <p className="small">No step ledger available for this execution.</p>
              )}
            </section>
            ) : (
            <section className="stack td-steps-region td-evidence-region">
              <div className="step-tl-section-header">
                <h3>Workflow Steps</h3>
                <span className="step-tl-header-meta">
                  <code className="text-xs">{latestRunId || '—'}</code>
                </span>
              </div>
              <p className="small">No step ledger endpoint is available for this execution.</p>
            </section>
            )
          ) : null}

          {stepsTabActive ? <InterventionMonitorPanel execution={execution} /> : null}

          {stepsTabActive && execution.attentionRequired ? (
            <section className="notice">
              <strong>Attention required.</strong> This workflow is waiting for external input before it can continue.
            </section>
          ) : null}

          {detailsTabActive && hasDependencySection ? (
            <section className="stack">
              <div>
                <h3>Dependencies</h3>
                <p className="small">
                  Direct prerequisite runs gate this execution before planning or execution begins.
                </p>
              </div>
              <MetricStrip
                items={[
                  { label: 'Declared Prerequisites', value: String(prerequisiteRows.length) },
                  { label: 'Blocked On Dependencies', value: execution.blockedOnDependencies ? 'Yes' : 'No' },
                  { label: 'Dependency Resolution', value: formatDependencyResolution(execution.dependencyResolution) },
                  {
                    label: 'Dependency Wait Duration',
                    value: formatDurationMs(execution.dependencyWaitDurationMs ?? null),
                  },
                ]}
              />
              <FlatFactGrid>
                {execution.failedDependencyId ? (
                  <Fact label="Failed Dependency">
                    <code className="text-xs break-all">{execution.failedDependencyId}</code>
                  </Fact>
                ) : null}
              </FlatFactGrid>
              {execution.blockedOnDependencies ? (
                <div className="notice">
                  <strong>Blocked on prerequisites.</strong> This run keeps waiting until every prerequisite reaches <code>completed</code>. Failed, canceled, terminated, or timed-out prerequisites do not fail this run automatically — rerun the prerequisite, cancel this run, or bypass the dependency.
                </div>
              ) : null}
              <div className="stack">
                <h4>Prerequisites</h4>
                {prerequisiteRows.length === 0 ? (
                  <p className="small">No prerequisites declared.</p>
                ) : (
                  <ul className="stack" style={{ listStyle: 'none', padding: 0, margin: 0 }}>
                    {prerequisiteRows.map((item) => {
                      const outcome = dependencyOutcomesById.get(item.workflowId);
                      const isWaitingForRerun =
                        outcome?.resolution === 'waiting_for_successful_rerun';
                      const stateLabel = isWaitingForRerun
                        ? 'waiting_for_successful_rerun'
                        : outcome?.terminalState || item.state || 'unknown';
                      const failureCount = outcome?.failureCount ?? null;
                      const lastFailedAt = outcome?.lastFailedAt ?? null;
                      return (
                        <li key={item.workflowId} className="card">
                          <div className="stack gap-1">
                            <a href={dependencyHref(item.workflowId)}>
                              <strong>{item.title || item.workflowId}</strong>
                            </a>
                            <code className="text-xs break-all">{item.workflowId}</code>
                            <DependencyStatusPill status={stateLabel} />
                            {isWaitingForRerun ? (
                              <p className="small">
                                <strong>Prerequisite failed; waiting for successful rerun.</strong>{' '}
                                {failureCount && failureCount > 0
                                  ? `Failure count: ${failureCount}.`
                                  : null}
                                {lastFailedAt ? ` Last failed at ${lastFailedAt}.` : null}
                              </p>
                            ) : null}
                            {item.summary ? <p className="small">{item.summary}</p> : null}
                            {outcome?.message ? <p className="small">{outcome.message}</p> : null}
                            {outcome?.failureCategory ? (
                              <p className="small">Failure category: <code>{outcome.failureCategory}</code></p>
                            ) : null}
                            {(outcome?.closeStatus || item.closeStatus) ? (
                              <p className="small">Close status: {formatStatusLabel(outcome?.closeStatus || item.closeStatus)}</p>
                            ) : null}
                          </div>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </div>
              <div className="stack">
                <h4>Dependents</h4>
                {dependentRows.length === 0 ? (
                  <p className="small">No downstream dependents reference this run.</p>
                ) : (
                  <ul className="stack" style={{ listStyle: 'none', padding: 0, margin: 0 }}>
                    {dependentRows.map((item) => (
                      <li key={item.workflowId} className="card">
                        <div className="stack gap-1">
                          <a href={dependencyHref(item.workflowId)}>
                            <strong>{item.title || item.workflowId}</strong>
                          </a>
                          <code className="text-xs break-all">{item.workflowId}</code>
                          <DependencyStatusPill status={item.state} />
                          {item.summary ? <p className="small">{item.summary}</p> : null}
                          {item.closeStatus ? <p className="small">Close status: {formatStatusLabel(item.closeStatus)}</p> : null}
                        </div>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </section>
          ) : null}

          {artifactsTabActive ? (
            <>
              <QueryStaleNotice query={artifactsQuery} />
              <ReportPresentationSection
                primaryReport={primaryReport}
                relatedArtifacts={relatedReports}
                apiBase={payload.apiBase}
              />

              <SavedResultsSection
                workflowId={workflowId}
                runId={artifactRunId || ''}
                apiBase={payload.apiBase}
                execution={execution}
                artifacts={evidenceArtifacts}
                isLoading={artifactsQuery.isLoading}
                error={artifactsQuery.isLoadingError ? (artifactsQuery.error as Error) : null}
                stale={artifactsQuery.isRefetchError}
                onRefresh={invalidate}
                actionsEnabled={actionsOn}
              />

              <InputImagesSection
                artifacts={evidenceArtifacts}
                apiBase={payload.apiBase}
              />

              <SecurityFindingsPanel
                key={`${workflowId}/${artifactRunId}`}
                workflowId={workflowId}
                runId={artifactRunId || ''}
                apiBase={payload.apiBase}
                artifacts={evidenceArtifacts}
                onSelect={actionsOn && actions ? (selection) => createRemediationMutation.mutate(selection) : undefined}
              />

              <RemediationEvidencePanel
                artifacts={evidenceArtifacts}
                apiBase={payload.apiBase}
              />

              {/* Keyed by run so paging and expansion start fresh per collection. */}
              <ArtifactBrowserPanel
                key={`${namespace}/${workflowId}/${artifactRunId ?? ''}`}
                artifacts={evidenceArtifacts}
                apiBase={payload.apiBase}
                isLoading={artifactsQuery.isLoading}
                error={artifactsQuery.isLoadingError ? (artifactsQuery.error as Error) : null}
                older={{
                  available: Boolean(artifactsQuery.hasNextPage),
                  loading: artifactsQuery.isFetchingNextPage,
                  error: artifactsQuery.isFetchNextPageError ? (artifactsQuery.error as Error) : null,
                  load: () => void artifactsQuery.fetchNextPage(),
                }}
              />
            </>
          ) : null}

          {artifactsTabActive ? (
            <RemediationRelationshipsPanel
              apiBase={payload.apiBase}
              inbound={inboundRemediationsQuery.data}
              outbound={outboundRemediationsQuery.data}
              inboundError={inboundRemediationsQuery.isError ? (inboundRemediationsQuery.error as Error) : null}
              outboundError={outboundRemediationsQuery.isError ? (outboundRemediationsQuery.error as Error) : null}
              approvalBusy={remediationApprovalMutation.isPending}
              operatorBusy={remediationOperatorMutation.isPending}
              showEmpty={shouldFetchRemediationLinks && (inboundRemediationsQuery.isSuccess || outboundRemediationsQuery.isSuccess)}
              onApprovalDecision={(remediationWorkflowId, requestId, decision, comment) => {
                setActionError(null);
                remediationApprovalMutation.mutate({
                  remediationWorkflowId,
                  requestId,
                  decision,
                  ...(comment ? { comment } : {}),
                });
              }}
              onOperatorControl={onRemediationOperatorControl}
            />
          ) : null}

          {actionsOn && actions && canCreateRemediation && artifactsTabActive ? (
            <section className="stack td-actions-region">
              <div className="stack td-remediation-create-preview">
                <h4>Remediation create preview</h4>
                <div className="grid-2">
                  <Card label="Pinned Run"><code className="text-xs break-all">{latestRunId || runId || '—'}</code></Card>
                </div>
                <p className="small">
                  Remediate opens Create for an observe-only diagnosis: the
                  remediation reads this run's evidence in its workspace and works
                  in its own repository. Retrying, canceling, or editing this
                  workflow stays with you.
                </p>
                <p className="small">
                  Evidence preview: step ledger, diagnostics, and 2000 log lines.
                </p>
              </div>
            </section>
          ) : null}

          {stepsTabActive && actionsOn && actions && hasInterventionSection ? (
            <InterventionPanel
              audit={execution.interventionAudit || []}
            />
          ) : null}

          {stepsTabActive ? (
            <>
              <TargetDiagnosticsPanel diagnostics={execution.targetDiagnostics} />
              {actionsOn ? (
                <RetryFromStepPanel
                  retry={execution.retryFromStep}
                  options={retryOptions}
                  selectedStepId={selectedRetryStepId}
                  onSelectStep={setSelectedRetryStepId}
                  onRetry={onRetryFromStep}
                  onRerun={onRerun}
                  canRerun={Boolean(actions?.canRerun)}
                  busy={busy}
                  taskEditingOn={taskEditingOn}
                />
              ) : null}
            </>
          ) : null}

          {stepsTabActive && actionsOn && resolvedAgentRunId ? (
            <SessionContinuityPanel
              apiBase={payload.apiBase}
              agentRunId={resolvedAgentRunId}
              targetRuntime={execution.targetRuntime}
              isTerminal={isTerminalExecution}
              invalidateWorkflowDetail={invalidate}
              routes={agentRunRoutes}
              optimisticMessages={chatOptimisticMessages}
              setOptimisticMessages={setChatOptimisticMessages}
            />
          ) : null}

          {stepsTabActive ? (
            <AuditTrailPanel execution={execution} steps={stepsQuery.data} />
          ) : null}

          {stepsTabActive && showExecutionObservationFallback ? (
            <section className="stack td-observation-region td-evidence-region">
              <div>
                <h3>Observation</h3>
                <p className="small">
                  Live logs are passive observation only. Use the Intervention panel for control actions.
                </p>
              </div>
              {logStreamingEnabled ? (
                resolvedAgentRunId ? (
                  <>
                    {showAgentRunAttachNotice ? (
                      <p className="small">Waiting for managed runtime launch to create live logs.</p>
                    ) : null}
                    <LiveLogsPanel
                      apiBase={payload.apiBase}
                      agentRunId={resolvedAgentRunId}
                      isTerminal={isTerminalExecution}
                      autoExpand={showAgentRunAttachNotice}
                      routes={agentRunRoutes}
                    />
                    <StaticLogPanel
                      apiBase={payload.apiBase}
                      agentRunId={resolvedAgentRunId}
                      stream="stdout"
                      routes={agentRunRoutes}
                    />
                    <StaticLogPanel
                      apiBase={payload.apiBase}
                      agentRunId={resolvedAgentRunId}
                      stream="stderr"
                      routes={agentRunRoutes}
                    />
                    <DiagnosticsPanel
                      apiBase={payload.apiBase}
                      agentRunId={resolvedAgentRunId}
                      routes={agentRunRoutes}
                    />
                  </>
                ) : (
                  sessionDiagnostics
                )
              ) : (
                <>
                  <h3>Live Logs</h3>
                  <p className="small">Live log streaming is disabled in the server dashboard config.</p>
                </>
              )}
            </section>
          ) : null}

          {/* Without a usable step ledger, Observation above is the tab's main
              content and already carries the session evidence. */}
          {executionTabActive && !showExecutionObservationFallback ? (
            <TechnicalDetailsDisclosure
              summary="Session diagnostics"
              anchorId={SESSION_DIAGNOSTICS_ANCHOR}
            >
              {sessionDiagnostics}
            </TechnicalDetailsDisclosure>
          ) : null}
        </>
      ) : (
        <p>No workflow details.</p>
      )}
    </div>
  );
}

export function WorkflowDetailPage({ payload }: { payload: BootPayload }) {
  return (
    <DashboardToastProvider>
      <EntityDetailFrame entity="workflow" main={<WorkflowDetailPageContent payload={payload} />} />
    </DashboardToastProvider>
  );
}

export default WorkflowDetailPage;
