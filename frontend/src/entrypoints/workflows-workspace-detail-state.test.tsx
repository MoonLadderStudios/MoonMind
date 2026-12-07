import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { BrowserRouter } from 'react-router-dom';

import type { BootPayload } from '../boot/parseBootPayload';
import { act, fireEvent, renderWithClient, screen, within } from '../utils/test-utils';
import { WorkflowsWorkspacePage } from './workflows-workspace';

// Drives the real workspace shell, sidebar and Workflow Detail page: state
// created while viewing one workflow must not appear on, or act on, the next
// workflow the operator opens from the sidebar.

vi.mock('react-virtuoso', () => ({
  Virtuoso: (props: {
    data?: Array<{ id: string }>;
    itemContent: (index: number, row: { id: string }) => ReactNode;
  }) => (
    <div data-testid="mock-virtuoso">
      {(props.data ?? []).map((row, index) => (
        <div key={row.id ?? index}>{props.itemContent(index, row)}</div>
      ))}
    </div>
  ),
}));

const payload: BootPayload = {
  page: 'workflows',
  apiBase: '/api',
  initialData: {
    workflowListDisplayMode: 'sidebar',
    dashboardConfig: { features: { temporalDashboard: { actionsEnabled: true } } },
  },
};

type WorkflowFixture = { id: string; title: string; agentRunId: string; sessionId: string };

const workflowA: WorkflowFixture = {
  id: 'wf-a',
  title: 'Workflow A',
  agentRunId: 'run-a',
  sessionId: 'sess:run-a:codex_cli',
};
const workflowB: WorkflowFixture = {
  id: 'wf-b',
  title: 'Workflow B',
  agentRunId: 'run-b',
  sessionId: 'sess:run-b:codex_cli',
};

function execution(workflow: WorkflowFixture) {
  return {
    taskId: workflow.id,
    workflowId: workflow.id,
    namespace: 'default',
    temporalRunId: `${workflow.id}-run`,
    runId: `${workflow.id}-run`,
    source: 'temporal',
    workflowType: 'MoonMind.UserWorkflow',
    title: workflow.title,
    summary: 'Execution summary',
    status: 'running',
    state: 'executing',
    rawState: 'executing',
    temporalStatus: 'running',
    targetRuntime: 'codex_cli',
    agentRunId: workflow.agentRunId,
    stepsHref: `/api/executions/${workflow.id}/steps`,
    createdAt: '2026-03-28T00:00:00Z',
    updatedAt: '2026-03-28T00:00:02Z',
    actions: { canSetTitle: true, canPause: true, canCancel: true, canForceCancel: true },
    relatedRuns: [],
  };
}

// Both workflows have a step with the same logical id, so a carried-over
// expansion would show on the second workflow's step.
function stepLedger(workflow: WorkflowFixture) {
  return {
    workflowId: workflow.id,
    runId: `${workflow.id}-run`,
    runScope: 'latest',
    steps: [
      {
        logicalStepId: 'apply',
        order: 1,
        title: 'Apply patch',
        tool: { type: 'agent_runtime', name: 'codex_cli', version: '1' },
        dependsOn: [],
        status: 'executing',
        waitingReason: null,
        attentionRequired: false,
        executionOrdinal: 1,
        startedAt: '2026-03-28T00:00:03Z',
        updatedAt: '2026-03-28T00:00:04Z',
        summary: `Applying changes for ${workflow.title}`,
        checks: [],
        refs: { childWorkflowId: null, childRunId: null, agentRunId: workflow.agentRunId },
        artifacts: {
          outputSummary: null,
          outputPrimary: null,
          runtimeStdout: null,
          runtimeStderr: null,
          runtimeMergedLogs: null,
          runtimeDiagnostics: null,
          providerSnapshot: null,
        },
        lastError: null,
      },
    ],
  };
}

function sessionProjection(workflow: WorkflowFixture) {
  return {
    agent_run_id: workflow.agentRunId,
    session_id: workflow.sessionId,
    session_epoch: 1,
    grouped_artifacts: [],
    latest_summary_ref: { artifact_id: `${workflow.id}-summary` },
    latest_checkpoint_ref: null,
    latest_control_event_ref: null,
    latest_reset_boundary_ref: null,
  };
}

function json(body: unknown, status = 200): Promise<Response> {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { 'Content-Type': 'application/json' },
    }),
  );
}

const workflows = [workflowA, workflowB];

function routeFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = String(input);
  const method = init?.method ?? 'GET';
  const pathname = new URL(url, 'http://localhost').pathname;

  if (pathname === '/api/executions' && method === 'GET') {
    return json({
      items: workflows.map((workflow) => ({
        taskId: workflow.id,
        workflowId: workflow.id,
        title: workflow.title,
        status: 'running',
        state: 'executing',
        rawState: 'executing',
      })),
    });
  }
  for (const workflow of workflows) {
    const executionPath = `/api/executions/${workflow.id}`;
    const agentRunPath = `/api/agent-runs/${workflow.agentRunId}`;
    const sessionPath = `${agentRunPath}/artifact-sessions/${encodeURIComponent(workflow.sessionId)}`;
    if (pathname === executionPath && method === 'GET') {
      return json(execution(workflow));
    }
    if (pathname === `${executionPath}/steps`) {
      return json(stepLedger(workflow));
    }
    if (pathname === `${executionPath}/cancel` && method === 'POST') {
      return json({ accepted: true });
    }
    if (pathname === `${executionPath}/update` && method === 'POST') {
      return json({ detail: `Rename rejected for ${workflow.title}.` }, 409);
    }
    if (pathname === `${agentRunPath}/observability-summary`) {
      return json({
        summary: {
          status: 'running',
          supportsLiveStreaming: false,
          liveStreamStatus: 'unavailable',
          sessionSnapshot: {
            sessionId: workflow.sessionId,
            sessionEpoch: 1,
            containerId: `${workflow.id}-container`,
            threadId: `${workflow.id}-thread`,
            activeTurnId: null,
          },
          interventionCapabilities: {
            sendFollowUp: true,
            clearSession: false,
            interruptTurn: false,
            cancelSession: false,
          },
        },
      });
    }
    if (pathname === `${sessionPath}/control` && method === 'POST') {
      // The follow-up stays in flight, so its optimistic message stays shown.
      return new Promise<Response>(() => {});
    }
    if (pathname === sessionPath) {
      return json(sessionProjection(workflow));
    }
  }
  if (pathname.endsWith('/artifacts')) {
    return json({ artifacts: [] });
  }
  return json({ items: [] });
}

function mockDesktopViewport() {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: vi.fn().mockImplementation((query: string) => ({
      matches: query === '(min-width: 768px)',
      media: query,
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  });
}

function detailRegion() {
  return screen.getByRole('main', { name: 'Workflow detail' });
}

async function openDetailTab(label: string) {
  const tabs = await within(detailRegion()).findByRole('navigation', {
    name: 'Workflow detail sections',
  });
  fireEvent.click(within(tabs).getByRole('link', { name: new RegExp(`^${label}`) }));
}

describe('Workflows workspace detail state across workflows', () => {

  beforeEach(() => {
    vi.restoreAllMocks();
    window.sessionStorage.clear();
    window.localStorage.clear();
    mockDesktopViewport();
    window.history.pushState({}, 'Workspace', `/workflows/${workflowA.id}/execution?source=temporal`);
    vi.spyOn(window, 'fetch').mockImplementation(routeFetch);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("does not carry one workflow's notice, error, dialog, expanded step or pending message to the next", async () => {
    renderWithClient(
      <BrowserRouter>
        <WorkflowsWorkspacePage payload={payload} />
      </BrowserRouter>,
    );

    // On A: expand a step.
    const stepToggle = await within(detailRegion()).findByRole('button', {
      name: /Show details for Apply patch/,
    });
    fireEvent.click(stepToggle);
    expect(stepToggle.getAttribute('aria-expanded')).toBe('true');

    // Moving between A's own routes keeps A's state.
    const sidebar = screen.getByRole('complementary', { name: 'Workflow navigation' });
    fireEvent.click(await within(sidebar).findByRole('link', { name: /Workflow A/ }));
    await openDetailTab('Execution');
    expect(
      (
        await within(detailRegion()).findByRole('button', { name: /details for Apply patch/ })
      ).getAttribute('aria-expanded'),
    ).toBe('true');

    // On A: send a session follow-up that is still pending.
    fireEvent.change(await screen.findByLabelText('Follow-up message'), {
      target: { value: 'Follow-up meant for workflow A.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Continue session' }));
    expect(
      within(await screen.findByLabelText('Pending session messages')).getByText(
        'Follow-up meant for workflow A.',
      ),
    ).toBeTruthy();

    // On A: cancel, which leaves a notice.
    const primaryActions = await screen.findByRole('group', { name: 'Primary workflow actions' });
    fireEvent.click(within(primaryActions).getByRole('button', { name: 'Cancel' }));
    fireEvent.click(
      within(screen.getByRole('dialog', { name: 'Cancel workflow?' })).getByRole('button', {
        name: 'Cancel workflow',
      }),
    );
    expect((await screen.findByRole('status')).textContent).toContain('Cancellation requested.');

    // On A: a rename that fails leaves an error and its dialog open.
    fireEvent.click(screen.getByRole('button', { name: 'Workflow actions' }));
    fireEvent.click(
      await within(screen.getByRole('menu', { name: 'Workflow actions' })).findByRole('menuitem', {
        name: 'Rename',
      }),
    );
    const renameDialog = screen.getByRole('dialog', { name: 'Rename workflow' });
    fireEvent.change(within(renameDialog).getByLabelText('Workflow title'), {
      target: { value: 'Renamed A' },
    });
    fireEvent.click(within(renameDialog).getByRole('button', { name: 'Rename workflow' }));
    expect((await screen.findAllByText(/Rename rejected for Workflow A\./)).length).toBeGreaterThan(0);
    expect(screen.getByRole('dialog', { name: 'Rename workflow' })).toBeTruthy();

    // Open B from the sidebar.
    fireEvent.click(await within(sidebar).findByRole('link', { name: /Workflow B/ }));
    await within(detailRegion()).findByRole('heading', { name: 'Workflow B' });

    expect(screen.queryByText('Cancellation requested.')).toBeNull();
    expect(screen.queryAllByText(/Rename rejected for Workflow A\./)).toHaveLength(0);
    // With A's dialog gone there is nothing left to submit to B.
    expect(screen.queryByRole('dialog')).toBeNull();

    await openDetailTab('Execution');
    const stepToggleOnB = await within(detailRegion()).findByRole('button', {
      name: /details for Apply patch/,
    });
    await screen.findByLabelText('Follow-up message');
    expect(stepToggleOnB.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByLabelText('Pending session messages')).toBeNull();
    expect(screen.queryByText('Follow-up meant for workflow A.')).toBeNull();
  });

  it('closes a dialog opened on one workflow when Back returns to another', async () => {
    window.history.pushState({}, 'Workspace', `/workflows/${workflowB.id}?source=temporal`);
    renderWithClient(
      <BrowserRouter>
        <WorkflowsWorkspacePage payload={payload} />
      </BrowserRouter>,
    );
    await within(detailRegion()).findByRole('heading', { name: 'Workflow B' });

    const sidebar = screen.getByRole('complementary', { name: 'Workflow navigation' });
    fireEvent.click(await within(sidebar).findByRole('link', { name: /Workflow A/ }));
    await within(detailRegion()).findByRole('heading', { name: 'Workflow A' });
    fireEvent.click(await screen.findByRole('button', { name: 'Workflow actions' }));
    fireEvent.click(
      await within(screen.getByRole('menu', { name: 'Workflow actions' })).findByRole('menuitem', {
        name: 'Rename',
      }),
    );
    expect(screen.getByRole('dialog', { name: 'Rename workflow' })).toBeTruthy();

    await act(async () => {
      window.history.back();
      await new Promise((resolve) => window.addEventListener('popstate', resolve, { once: true }));
    });
    await within(detailRegion()).findByRole('heading', { name: 'Workflow B' });

    expect(screen.queryByRole('dialog')).toBeNull();
  });
});
